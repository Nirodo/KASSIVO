"""Verbuchen von Bankumsätzen (#83): Status, Aufteilen, Speichern mit Merken, Aufheben.

Der Status wird aus Journal, Perioden und Neustart abgeleitet, nie gespeichert (Plan E1).
Alle Regeln liegen in der Fachschicht (ledger.book_tx, ledger.lock_reason); die Oberfläche
liest nur Eingaben. Kein commit hier: die Route committet oder rollt zurück.
"""
import re

from kassivo import ledger, matching
from kassivo import remember as memory
from kassivo.ledger import LedgerError, Part
from kassivo.money import format_eur, parse_cents

NEW, CHECK, BOOKED, LOCKED = "neu", "pruefen", "verbucht", "gesperrt"
STATUS_TEXT = {NEW: "Neu", CHECK: "Prüfen", BOOKED: "Verbucht", LOCKED: "Gesperrt"}
MAX_ROW_CENTS = 10_000_000_000  # 100 Mio. €; Umsätze sind kleiner, schützt vor Unsinn

# Feste SQL-Bausteine mit Alias t für "transaction" (nie aus Eingaben gebaut).
_CLOSED = ("exists (select 1 from period pe_ where pe_.status = 'closed'"
           " and t.booking_date between pe_.start_date and pe_.end_date)")
_BEFORE_RESTART = ("substr(t.booking_date, 1, 7) < ifnull((select value from settings"
                   f" where key = '{ledger.RESTART_KEY}'), '')")
_FEES_NO_MEMBER = ("(t.amount_cents > 0 and t.member_id is null and t.no_member = 0"
                   f" and {ledger.ON_FEES})")
# Gesperrt (nicht verbuchbar, nichts zu tun): 0,00 €, vor dem Neustart, abgeschlossene Periode
STATUS = (f"(case when t.amount_cents = 0 then '{LOCKED}'"
          f" when {ledger.BOOKED} then"
          f" (case when {_FEES_NO_MEMBER} then '{CHECK}' else '{BOOKED}' end)"
          f" when {_BEFORE_RESTART} or {_CLOSED} then '{LOCKED}'"
          f" else '{NEW}' end)")


def reason(conn, tx) -> str | None:
    """Warum ein Umsatz "Prüfen" oder "Gesperrt" ist, in Worten; sonst None.
    tx: Zeile aus "transaction"."""
    if tx["amount_cents"] == 0:
        return "Betrag 0,00 €: Es gibt nichts zu verbuchen."
    if ledger.valid_posting_id(conn, tx["id"]) is not None:
        if (tx["amount_cents"] > 0 and tx["member_id"] is None and not tx["no_member"]
                and ledger.fees_account_id(conn) in _counter_ids(conn, tx["id"])):
            return ("Als Beitrag verbucht, aber keinem Mitglied zugeordnet. Bitte ein Mitglied "
                    "wählen oder ein anderes Konto.")
        return None
    return ledger.lock_reason(conn, tx["booking_date"])


def _counter_ids(conn, tx_id: int) -> list[int]:
    return ledger.counter_accounts(conn, [tx_id]).get(tx_id, [])


def _id(text) -> int | None:
    text = (text or "").strip()
    return int(text) if text.isascii() and text.isdigit() and len(text) <= 18 else None


_DOT_DECIMAL = re.compile(r"-?[0-9]+\.[0-9]{2}", re.ASCII)


def _comma(text: str) -> str:
    """"12.50" (genau zwei Nachkommastellen nach einem Punkt) als 12,50 lesen. "1.250" bleibt
    1.250,00 (Tausenderpunkt), "12.5" bleibt ungültig: nur Eindeutiges, nie über Float."""
    return text.replace(".", ",") if _DOT_DECIMAL.fullmatch(text) else text


def parse_rows(amount_cents: int, rows: list[dict], accounts: set[int],
               cost_centers: set[int]) -> tuple[list[Part], list[str]]:
    """Formularzeilen (account, amount, cc als Text) in Teile mit Vorzeichen der Bank.

    Beträge gelten in Richtung des Umsatzes, ein Minus heißt Gegenrichtung. Genau eine
    benutzte Zeile mit leerem Betrag bekommt den ganzen Betrag. Die Summe muss exakt
    stimmen. accounts/cost_centers: erlaubte IDs (Auswahl der Seite)."""
    sign = 1 if amount_cents > 0 else -1
    used = [(n, r) for n, r in enumerate(rows, start=1)
            if any((r.get(k) or "").strip() for k in ("account", "amount", "cc"))]
    if not used:
        return [], ["Bitte wählen, wofür der Umsatz ist."]
    errors: list[str] = []
    parsed: list[tuple[int, int | None, int | None]] = []  # Konto, Betrag, Kostenstelle
    seen: set[int] = set()
    for n, r in used:
        account = _id(r.get("account"))
        if account is None or account not in accounts:
            errors.append(f"Zeile {n}: Bitte ein Konto aus der Liste wählen.")
        elif account in seen:
            errors.append(f"Zeile {n}: Das Konto kommt in der Aufteilung doppelt vor.")
        else:
            seen.add(account)
        cc_text = (r.get("cc") or "").strip()
        cc = None
        if cc_text:
            cc = _id(cc_text)
            if cc is None or cc not in cost_centers:
                errors.append(f"Zeile {n}: Bitte eine Kostenstelle aus der Liste wählen.")
        amount_text = (r.get("amount") or "").strip()
        cents = None
        if amount_text:
            try:
                cents = parse_cents(_comma(amount_text))
            except ValueError:
                errors.append(f"Zeile {n}: Betrag bitte im Format 12,50 angeben.")
            else:
                if cents == 0 or abs(cents) > MAX_ROW_CENTS:
                    errors.append(f"Zeile {n}: Der Betrag darf nicht 0 sein.")
                    cents = None
        elif len(used) > 1:
            errors.append(f"Zeile {n}: Beim Aufteilen braucht jede Zeile einen Betrag.")
        parsed.append((account, cents, cc))
    if errors:
        return [], errors
    total = abs(amount_cents)
    if len(parsed) == 1 and parsed[0][1] is None:
        parsed = [(parsed[0][0], total, parsed[0][2])]
    entered = sum(c for _a, c, _cc in parsed)
    if entered != total:
        diff = total - entered
        what = "Es fehlen" if diff > 0 else "Es sind zu viel"
        return [], [f"Die Teile ergeben {format_eur(entered)}, der Umsatz hat "
                    f"{format_eur(total)}. {what} {format_eur(abs(diff))}."]
    return [Part(a, sign * c, cc) for a, c, cc in parsed], []


def _same_key_new(conn, tx) -> list[int]:
    """Ungebuchte Umsätze mit demselben Schlüssel und derselben Richtung (ohne tx)."""
    side = memory.direction(tx["amount_cents"])
    key = memory.key_of(tx["cp_iban"], tx["cp_name"])
    if side is None or key is None:
        return []
    op = ">" if side == "in" else "<"
    return [r["id"] for r in conn.execute(
        f'select t.id, t.cp_iban, t.cp_name from "transaction" t where t.amount_cents {op} 0'
        f" and t.id <> ? and not {ledger.BOOKED}", (tx["id"],))
        if memory.key_of(r["cp_iban"], r["cp_name"]) == key]


NOT_REMEMBERED_MEMBER = "member"  # Eingang eines Mitglieds, Konto nicht "Beiträge"
NOT_REMEMBERED_SPLIT = "split"    # Aufteilung: kein Konto zu merken
NOT_REMEMBERED_SAME = "same"      # unverändert gespeichert: Gemerktes bleibt


def member_payer(conn, tx, member_id: int | None = None) -> bool:
    """Eingang eines (möglichen) Mitglieds: Mitglied gewählt oder zugeordnet, IBAN in der
    Mitgliederzuordnung bekannt (auch mehrdeutig) oder Name eines Mitglieds ohne IBAN."""
    if tx["amount_cents"] <= 0:
        return False
    if member_id is not None:
        return True
    return matching.is_member_payer(tx, matching.known_payers(conn))


def save(conn, tx_id: int, parts: list[Part], *, remember: bool,
         member_id: int | None = None) -> tuple[int, int, str | None]:
    """Verbucht (gleiche Buchung: nichts schreiben; andere: Storno und neu). Merkt bei einer
    Zeile Konto und Kostenstelle und verbucht weitere neue Umsätze desselben Absenders.

    Nicht gemerkt wird (#83, C1): bei Aufteilung, bei unveränderter Buchung (dann auch keine
    weiteren Umsätze) und bei Eingängen von Mitgliedern auf ein anderes Konto als
    "Beiträge" (sonst landeten spätere Beiträge z. B. auf "Spenden"). member_id: das
    Mitglied, das der Umsatz nach dem Speichern hat.
    Rückgabe: (gültige Buchung, Zahl weiterer verbuchter Umsätze, Grund für "nicht
    gemerkt" oder None). Ohne commit."""
    tx = conn.execute('select id, booking_date, amount_cents, cp_iban, cp_name, member_id'
                      ' from "transaction" where id = ?', (tx_id,)).fetchone()
    if tx is None:
        raise LedgerError("Den Umsatz gibt es nicht.")
    lock = ledger.lock_reason(conn, tx["booking_date"])
    if lock is not None:
        raise LedgerError(lock)
    before = ledger.valid_posting_id(conn, tx_id)
    pid = ledger.book_tx(conn, tx_id, parts, source="manual")
    if not remember:
        return pid, 0, None
    if pid == before:
        return pid, 0, NOT_REMEMBERED_SAME
    if len(parts) != 1:
        return pid, 0, NOT_REMEMBERED_SPLIT
    if parts[0].account_id != ledger.fees_account_id(conn) and member_payer(
            conn, tx, member_id if member_id is not None else tx["member_id"]):
        return pid, 0, NOT_REMEMBERED_MEMBER
    more = 0
    if _learn(conn, tx_id, parts[0]):
        more = _apply(conn, _same_key_new(conn, tx))
    return pid, more, None


def _learn(conn, tx_id: int, part: Part) -> bool:
    return memory.learn(conn, tx_id, part.account_id, part.cost_center_id)


def _apply(conn, ids: list[int]) -> int:
    return memory.apply(conn, ids, source="manual")


def unbook(conn, tx_id: int) -> bool:
    """Hebt die gültige Buchung auf (Storno). False, wenn keine bestand. Ohne commit."""
    return ledger.unbook_tx(conn, tx_id, source="manual")


def current_parts(conn, tx_id: int) -> list[dict]:
    """Zeilen der gültigen Buchung als Formularwerte: Betrag in Richtung des Umsatzes."""
    pid = ledger.valid_posting_id(conn, tx_id)
    if pid is None:
        return []
    tx = conn.execute('select account_id, amount_cents from "transaction" where id = ?',
                      (tx_id,)).fetchone()
    bank = conn.execute("select id from ledger_account where bank_account_id = ?",
                        (tx["account_id"],)).fetchone()[0]
    sign = 1 if tx["amount_cents"] > 0 else -1
    out = []
    for debit, credit, cents, cc in ledger._rows(conn, pid):
        signed, other = (cents, credit) if debit == bank else (-cents, debit)
        out.append({"account_id": other, "cents": sign * signed, "cost_center_id": cc})
    return out


def same_as_current(conn, tx_id: int, parts: list[Part]) -> bool:
    """True, wenn die gültige Buchung genau diese Teile hat (Doppelklick erkennen)."""
    amount = conn.execute('select amount_cents from "transaction" where id = ?',
                          (tx_id,)).fetchone()
    if amount is None:
        return False
    sign = 1 if amount[0] > 0 else -1
    now = sorted((p["account_id"], sign * p["cents"], p["cost_center_id"] or 0)
                 for p in current_parts(conn, tx_id))
    want = sorted((p.account_id, p.cents, p.cost_center_id or 0) for p in parts)
    return bool(now) and now == want


def history(conn, tx_id: int) -> list[dict]:
    """Alle Buchungen des Umsatzes (auch Stornos), älteste zuerst, für die Anzeige."""
    tx = conn.execute('select account_id from "transaction" where id = ?', (tx_id,)).fetchone()
    if tx is None:
        return []
    bank_row = conn.execute("select id from ledger_account where bank_account_id = ?",
                            (tx["account_id"],)).fetchone()
    bank = bank_row[0] if bank_row else None
    names = {r["id"]: ledger.account_label(r)
             for r in conn.execute("select id, number, name from ledger_account")}
    ccs = dict(conn.execute("select id, name from cost_center").fetchall())
    reversed_ids = {r[0] for r in conn.execute(
        "select reversal_of from posting where tx_id = ? and reversal_of is not null",
        (tx_id,))}
    out = []
    for p in conn.execute("select id, booking_date, source, created_at, reversal_of"
                          " from posting where tx_id = ? order by id", (tx_id,)):
        kind = ("storno" if p["reversal_of"] is not None
                else "storniert" if p["id"] in reversed_ids else "gültig")
        rows = []
        for debit, credit, cents, cc in ledger._rows(conn, p["id"]):
            other = credit if debit == bank else debit
            signed = cents if debit == bank else -cents
            text = f"{names.get(other, '?')} {format_eur(signed)}"
            if cc is not None:
                text += f" (Kostenstelle {ccs.get(cc, '?')})"
            rows.append({"text": text})
        out.append({"id": p["id"], "kind": kind, "created_at": p["created_at"],
                    "rows": rows})
    return out
