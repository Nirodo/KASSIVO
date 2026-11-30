"""Gemerktes Gegenkonto und Kostenstelle je Absender und Richtung (#83, Schema 6).

Schlüssel ist die IBAN der Gegenseite, ohne IBAN der Name, getrennt nach Eingang und
Ausgang. Die letzte Entscheidung gilt. Mitglieder merkt matching.py (member_iban).
Kein commit hier: Aufrufer (Route, Import) committen oder rollen zurück. IBANs und Namen
erscheinen nie in Fehlermeldungen. Einträge werden über id UND Prüfwert angesprochen.
"""
import hashlib
import hmac
import sqlite3

from kassivo import ledger, matching
from kassivo.iban import mask_iban, normalize_iban

MAX_KEY = 200
DIRECTION_TEXT = {"in": "Eingang", "out": "Ausgang"}


def direction(amount_cents: int) -> str | None:
    if amount_cents > 0:
        return "in"
    if amount_cents < 0:
        return "out"
    return None


def key_of(cp_iban: str | None, cp_name: str | None) -> tuple[str, str, str | None] | None:
    """(Art, Schlüssel, Anzeige): IBAN normalisiert; ohne IBAN der Name mit
    zusammengefasstem Leerraum, Schlüssel casefold. Nichts davon: None."""
    iban = normalize_iban(cp_iban)
    if iban:
        return "iban", iban[:MAX_KEY], None
    label = " ".join((cp_name or "").split())[:MAX_KEY]
    if not label:
        return None
    return "name", label.casefold()[:MAX_KEY], label


def entry_check(direction_: str, key_kind: str, key: str) -> str:
    """Prüfwert eines Eintrags (SHA-256 aus Richtung, Art und Schlüssel); die id allein
    ist nach Vergessen und Neuanlegen nicht eindeutig."""
    return hashlib.sha256(f"{direction_}\x1f{key_kind}\x1f{key}".encode("utf-8")).hexdigest()


def _tx(conn, tx_id: int) -> sqlite3.Row:
    row = conn.execute('select id, amount_cents, cp_iban, cp_name from "transaction"'
                       " where id = ?", (tx_id,)).fetchone()
    if row is None:
        raise ledger.LedgerError("Den Umsatz gibt es nicht.")
    return row


def learn(conn, tx_id: int, account_id: int, cost_center_id: int | None) -> bool:
    """Merkt Konto und Kostenstelle für Absender und Richtung des Umsatzes (letzte gilt).
    False, wenn es keinen Schlüssel gibt (ohne IBAN und Namen) oder der Betrag 0 ist."""
    tx = _tx(conn, tx_id)
    side = direction(tx["amount_cents"])
    key = key_of(tx["cp_iban"], tx["cp_name"])
    if side is None or key is None:
        return False
    kind, value, label = key
    conn.execute(
        "insert into remembered_booking(direction, key_kind, key, label, account_id,"
        " cost_center_id) values(?,?,?,?,?,?)"
        " on conflict(direction, key_kind, key) do update set label = excluded.label,"
        " account_id = excluded.account_id, cost_center_id = excluded.cost_center_id",
        (side, kind, value, label, account_id, cost_center_id))
    return True


_LOOKUP = ("select r.*, a.hidden as account_hidden, c.hidden as cc_hidden"
           " from remembered_booking r join ledger_account a on a.id = r.account_id"
           " left join cost_center c on c.id = r.cost_center_id"
           " where r.direction = ? and r.key_kind = ? and r.key = ?")


def lookup(conn, tx) -> sqlite3.Row | None:
    """Gemerkter Eintrag für einen Umsatz (Zeile mit amount_cents, cp_iban, cp_name)."""
    side = direction(tx["amount_cents"])
    key = key_of(tx["cp_iban"], tx["cp_name"])
    if side is None or key is None:
        return None
    return conn.execute(_LOOKUP, (side, key[0], key[1])).fetchone()


def apply(conn, tx_ids, *, source: str) -> int:
    """Verbucht ungebuchte, nicht gesperrte Umsätze nach dem Gemerkten. Gemerktes auf einem
    ausgeblendeten Konto ruht; eine ausgeblendete Kostenstelle entfällt. Eingänge von
    Mitgliedern (auch bekannte oder mehrdeutige IBAN) bucht es nur auf "Beiträge". Rückgabe: Zahl
    neuer Buchungen. Ohne commit."""
    ids = sorted(set(tx_ids))
    booked = 0
    known = matching.known_payers(conn)
    fees = ledger.fees_account_id(conn)
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        marks = ",".join("?" * len(chunk))
        rows = conn.execute(
            "select t.id, t.booking_date, t.amount_cents, t.cp_iban, t.cp_name, t.member_id,"
            f' {ledger.BOOKED} as booked from "transaction" t where t.id in ({marks})'
            " order by t.booking_date, t.id", chunk).fetchall()
        for tx in rows:
            if tx["booked"] or tx["amount_cents"] == 0:
                continue
            if ledger.lock_reason(conn, tx["booking_date"]) is not None:
                continue
            entry = lookup(conn, tx)
            if entry is None or entry["account_hidden"]:
                continue
            if entry["account_id"] != fees and matching.is_member_payer(tx, known):
                continue  # Beitragslogik hat Vorrang (#83, C1)
            cc = entry["cost_center_id"] if not entry["cc_hidden"] else None
            try:
                ledger.book_tx(conn, tx["id"], [ledger.Part(entry["account_id"],
                                                            tx["amount_cents"], cc)],
                               source=source)
            except ledger.LedgerError:
                continue  # Savepoint in book_tx: nichts geschrieben
            booked += 1
    return booked


def entries(conn) -> list[dict]:
    """Alle Einträge für die Seite "Gemerkte Zuordnungen" (IBAN nur maskiert)."""
    out = []
    for r in conn.execute(
            "select r.id, r.direction, r.key_kind, r.key, r.label, r.account_id,"
            " r.cost_center_id, a.number, a.name as account_name, a.hidden as account_hidden,"
            " c.name as cc_name, c.hidden as cc_hidden"
            " from remembered_booking r join ledger_account a on a.id = r.account_id"
            " left join cost_center c on c.id = r.cost_center_id"
            " order by r.direction, r.key_kind, r.key"):
        out.append({
            "id": r["id"], "direction": r["direction"],
            "direction_text": DIRECTION_TEXT[r["direction"]],
            "key_kind": r["key_kind"],
            "who": mask_iban(r["key"]) if r["key_kind"] == "iban" else (r["label"] or r["key"]),
            "account_id": r["account_id"], "account_hidden": bool(r["account_hidden"]),
            "account_label": ledger.account_label({"number": r["number"],
                                                   "name": r["account_name"]}),
            "cost_center_id": r["cost_center_id"], "cc_name": r["cc_name"],
            "cc_hidden": bool(r["cc_hidden"]) if r["cc_name"] is not None else False,
            "check": entry_check(r["direction"], r["key_kind"], r["key"]),
        })
    return out


def _require(conn, entry_id: int, check: str) -> sqlite3.Row:
    row = conn.execute("select id, direction, key_kind, key from remembered_booking"
                       " where id = ?", (entry_id,)).fetchone()
    if row is None or not hmac.compare_digest(
            entry_check(row["direction"], row["key_kind"], row["key"]).encode(),
            str(check or "").encode()):
        raise ValueError("Diesen gemerkten Eintrag gibt es nicht mehr.")
    return row


def update(conn, entry_id: int, check: str, account_id: int,
           cost_center_id: int | None) -> None:
    """Ändert Konto und Kostenstelle eines Eintrags. Bucht nichts um."""
    _require(conn, entry_id, check)
    acc = conn.execute("select kind, hidden from ledger_account where id = ?",
                       (account_id,)).fetchone()
    if acc is None or acc["hidden"] or acc["kind"] not in ("income", "expense"):
        raise ValueError("Bitte ein sichtbares Ertrags- oder Aufwandskonto wählen.")
    if cost_center_id is not None:
        cc = conn.execute("select hidden from cost_center where id = ?",
                          (cost_center_id,)).fetchone()
        if cc is None or cc["hidden"]:
            raise ValueError("Die Kostenstelle gibt es nicht oder sie ist ausgeblendet.")
    conn.execute("update remembered_booking set account_id = ?, cost_center_id = ?"
                 " where id = ?", (account_id, cost_center_id, entry_id))


def forget(conn, entry_id: int, check: str) -> None:
    """Löscht einen Eintrag. Bereits verbuchte Umsätze bleiben, wie sie sind."""
    row = _require(conn, entry_id, check)
    conn.execute("delete from remembered_booking where id = ? and key = ?",
                 (entry_id, row["key"]))
