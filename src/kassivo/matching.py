"""Zuordnung von Zahlungseingängen zu Mitgliedern, mit Lernen der Absender-IBAN.

Ein Bankumsatz wird nie geändert, nur member_id und no_member; die
Beitragsbuchung legt ledger an (nur, wenn der Umsatz noch keine gültige Buchung
hat). Alle Prüfungen laufen vor dem ersten Schreiben: bei ValueError bleibt die
DB unverändert.
IBANs erscheinen nie in Fehlermeldungen.

Nach jeder neuen Zuordnung berechnet dues die abgeleiteten Verteilungen
(source='auto') des betroffenen Mitglieds ab dieser Zahlung neu, im selben
Commit wie die Zuordnung (alles oder nichts). Entscheidungen des Nutzers
(source='manual') bleiben unangetastet.
"""
import hashlib
import hmac
from datetime import date

from kassivo import dues, ledger
from kassivo.iban import normalize_iban


def assign_member(conn, tx_id: int, member_id: int | None,
                  learn: bool = True) -> str | None:
    """Ordnet zu. Rückgabe: Ergebnis des Merkens ("new", "same", "changed",
    "multiple") oder None, wenn nichts gelernt wurde (siehe _learn)."""
    result = None
    tx = conn.execute(
        'select amount_cents, cp_iban, member_id, booking_date from "transaction" where id=?',
        (tx_id,),
    ).fetchone()
    if tx is None:
        raise ValueError(f"unbekannte Buchung {tx_id}")
    if tx["amount_cents"] <= 0:
        raise ValueError(f"Buchung {tx_id} ist kein Zahlungseingang")
    if member_id is not None and not conn.execute(
        "select 1 from member where id=?", (member_id,)
    ).fetchone():
        raise ValueError(f"unbekanntes Mitglied {member_id}")
    # Gesperrt ist nur, was der Nutzer bestätigt hat. Eine automatische Verteilung
    # (source='auto') hängt am alten Mitglied und wird beim Wechsel neu berechnet
    # (#27, sonst blockiert die Vorauszahlung des Geschwisterkinds die Korrektur).
    if member_id != tx["member_id"] and conn.execute(
        "select 1 from allocation where tx_id=? and status='confirmed'"
        " and source='manual'", (tx_id,)
    ).fetchone():
        raise ValueError(
            f"Buchung {tx_id} hat bestätigte Verteilung: Verteilung zuerst aufheben"
        )

    try:
        # "— keins —" des Nutzers ist eine Entscheidung (#6): no_member=1, die
        # automatische Zuordnung lässt die Buchung aus. Ein Mitglied hebt das auf.
        conn.execute(
            'update "transaction" set member_id=?, no_member=? where id=?',
            (member_id, 1 if member_id is None else 0, tx_id),
        )
        changed = member_id != tx["member_id"]
        had_manual = False
        if changed:
            # Vorschläge und automatische Verteilungen gehören zum alten Mitglied
            # und wären jetzt falsch (Bestätigungen des Nutzers sperren oben).
            # Ein Vorschlag des Nutzers (Rückgängig, aufgehoben) bleibt einer.
            had_manual = conn.execute(
                "select 1 from allocation where tx_id=? and source='manual'", (tx_id,)
            ).fetchone() is not None
            conn.execute("delete from allocation where tx_id=?", (tx_id,))
            if tx["member_id"] is not None:
                # die anderen Zahlungen des alten Mitglieds sahen diese Zahlung
                dues.rebuild_member(conn, tx["member_id"])
        if member_id is not None:
            ledger.book_fees_if_unbooked(conn, tx_id)  # vorhandene Buchung bleibt
            iban = normalize_iban(tx["cp_iban"])
            if learn and iban and not _left_before(conn, member_id, tx["booking_date"]):
                result = _learn(conn, iban, member_id)
            if changed:
                if had_manual:
                    dues.rebuild_member(conn, member_id, exclude=tx_id)
                    dues.propose_allocations(conn, tx_id, commit=False, auto=False)
                else:
                    # diese und die anderen abgeleiteten Zahlungen des neuen Mitglieds
                    dues.rebuild_member(conn, member_id)
    except Exception:
        conn.rollback()
        raise
    conn.commit()
    return result


def _left_before(conn, member_id: int, booking_date: str) -> bool:
    """True, wenn das Mitglied vor dem Buchungstag oder vor heute ausgetreten ist.

    Dann wird nichts gemerkt: auto_assign nähme den Eintrag für spätere
    Zahlungen ohnehin nicht, er würde nur das Gemerkte eines aktiven
    Mitglieds überschreiben. Austritt heute zählt noch als aktiv
    (wie in auto_assign: Zahlungen bis einschließlich Austrittstag).
    """
    row = conn.execute("select austritt from member where id=?", (member_id,)).fetchone()
    left = row["austritt"] if row else None
    return bool(left) and (left < booking_date or left < date.today().isoformat())


def _learn(conn, iban: str, member_id: int) -> str:
    """Merkt die Entscheidung des Nutzers für die IBAN (#55).

    Die letzte Entscheidung gilt. Ausnahmen: "zahlt für mehrere" (NULL) ist
    eine bewusste Auswahl und bleibt; tragen ohne Eintrag zwei Mitglieder die
    IBAN in den Stammdaten, wird nichts gespeichert. Die Rückgabe sagt der
    Oberfläche, ob weitere Zahlungen derselben IBAN zugeordnet werden dürfen:
    nach "changed" nicht (Eltern-IBAN für zwei Kinder: sonst würden Zahlungen
    still auf das zuletzt gewählte Kind umgebucht).
    Verworfen: Wechsel macht die IBAN mehrdeutig (alte Regel bis 1.2.0); eine
    Fehlkorrektur ließ sich dann nie mehr beheben.
    """
    entry = conn.execute(
        "select member_id from member_iban where iban=?", (iban,)
    ).fetchone()
    if entry is not None and entry["member_id"] is None:
        return "multiple"
    before = _iban_lookup(conn)
    if entry is None and iban in before and before[iban] is None:
        return "multiple"  # Stammdaten mehrdeutig
    conn.execute(
        "insert into member_iban(iban, member_id) values(?,?)"
        " on conflict(iban) do update set member_id=excluded.member_id",
        (iban, member_id),
    )
    prev = before.get(iban)
    if prev is None:
        return "new"
    return "same" if prev == member_id else "changed"


def effective_member(conn, iban: str | None) -> int | None:
    """Mitglied, dem auto_assign die IBAN heute zuordnen würde (None: keins/mehrere)."""
    iban = normalize_iban(iban)
    return _iban_lookup(conn).get(iban) if iban else None


def remembered(conn) -> list:
    """Gemerkte Zuordnungen; member_id NULL heißt "zahlt für mehrere"."""
    return conn.execute(
        "select mi.rowid as id, mi.iban, mi.member_id, m.name as member_name"
        " from member_iban mi left join member m on m.id = mi.member_id"
        " order by mi.member_id is not null, m.name, mi.iban"
    ).fetchall()


def entry_check(iban: str) -> str:
    """Prüfkennung eines Eintrags: SHA-256 der gespeicherten IBAN (hex).

    Formulare schicken sie mit, weil die rowid allein nicht stabil ist
    (Wiederverwendung nach Vergessen, Einspielen, _relax_member_iban).
    Verworfen: IBAN selbst im Formular (Klartext) und eine eigene Spalte
    mit fester ID (Schema-Wechsel, in diesem Schritt ausgeschlossen).
    """
    return hashlib.sha256(iban.encode("utf-8")).hexdigest()


def _require_entry(conn, entry_id: int, check: str) -> str:
    """IBAN des Eintrags, wenn rowid UND Prüfkennung passen, sonst ValueError."""
    row = conn.execute(
        "select iban from member_iban where rowid=?", (entry_id,)
    ).fetchone()
    if row is None or not hmac.compare_digest(
        entry_check(row["iban"]).encode(), str(check or "").encode()
    ):
        raise ValueError(f"unbekannte gemerkte Zuordnung {entry_id}")
    return row["iban"]


def set_remembered(conn, entry_id: int, member_id: int | None, check: str) -> None:
    """Ändert eine gemerkte Zuordnung; None = zahlt für mehrere.

    Ordnet keine Zahlungen um, auch keine schon zugeordneten.
    """
    iban = _require_entry(conn, entry_id, check)
    if member_id is not None and not conn.execute(
        "select 1 from member where id=?", (member_id,)
    ).fetchone():
        raise ValueError(f"unbekanntes Mitglied {member_id}")
    # rowid und IBAN in derselben Anweisung: dazwischen kann nichts umziehen
    cur = conn.execute("update member_iban set member_id=? where rowid=? and iban=?",
                       (member_id, entry_id, iban))
    if cur.rowcount != 1:
        conn.rollback()
        raise ValueError(f"unbekannte gemerkte Zuordnung {entry_id}")
    conn.commit()


def forget(conn, entry_id: int, check: str) -> None:
    """Löscht eine gemerkte Zuordnung; danach gelten wieder die Stammdaten."""
    iban = _require_entry(conn, entry_id, check)
    cur = conn.execute("delete from member_iban where rowid=? and iban=?",
                       (entry_id, iban))
    if cur.rowcount != 1:
        conn.rollback()
        raise ValueError(f"unbekannte gemerkte Zuordnung {entry_id}")
    conn.commit()


def _iban_lookup(conn) -> dict[str, int | None]:
    """IBAN -> Mitglied; None heißt mehrdeutig. member_iban hat Vorrang.

    Ein mehrdeutiger Eintrag in member_iban (member_id NULL) überdeckt
    member.iban: kein Rückgriff auf die Stammdaten.
    """
    by_member: dict[str, set[int]] = {}
    for r in conn.execute("select id, iban from member where iban is not null"):
        iban = normalize_iban(r["iban"])
        if iban:
            by_member.setdefault(iban, set()).add(r["id"])
    lookup: dict[str, int | None] = {
        iban: (next(iter(ids)) if len(ids) == 1 else None)
        for iban, ids in by_member.items()
    }
    for r in conn.execute("select iban, member_id from member_iban"):
        iban = normalize_iban(r["iban"])
        if iban:
            lookup[iban] = r["member_id"]
    return lookup


# Ein Eingang ohne Mitglied ist erledigt, sobald er auf ein anderes Konto als
# "Beiträge" (Rolle fees) gebucht ist (zum Beispiel Zinsen): er braucht dann kein
# Mitglied. Alias t für "transaction".
_NEEDS_MEMBER = "(not " + ledger.BOOKED + " or " + ledger.ON_FEES + ")"


def known_payers(conn) -> tuple[set[str], set[str]]:
    """(IBANs, Namen) von Absendern, die die Mitgliederzuordnung kennt (#83, C1): jede IBAN
    aus Gemerktem und Stammdaten, auch mehrdeutige ("zahlt für mehrere"), und die Namen
    der Mitglieder (Leerraum zusammengefasst, casefold) für Absender ohne IBAN."""
    names = {" ".join(r["name"].split()).casefold()
             for r in conn.execute("select name from member") if r["name"]}
    return set(_iban_lookup(conn)), names


def is_member_payer(tx, known: tuple[set[str], set[str]]) -> bool:
    """Eingang, der einem Mitglied gehört oder gehören könnte (#83, C1). Dann hat die
    Beitragslogik Vorrang: kein Gemerktes und keine Regel bucht ihn auf ein anderes Konto
    als "Beiträge". tx: Zeile mit amount_cents, member_id, cp_iban, cp_name."""
    if tx["amount_cents"] <= 0:
        return False
    if tx["member_id"] is not None:
        return True
    iban = normalize_iban(tx["cp_iban"])
    if iban:
        return iban in known[0]
    return " ".join((tx["cp_name"] or "").split()).casefold() in known[1]


def iban_is_ambiguous(conn, iban: str | None) -> bool:
    """True, wenn auto_assign die IBAN als mehrdeutig überspringt."""
    iban = normalize_iban(iban)
    lookup = _iban_lookup(conn)
    return bool(iban) and iban in lookup and lookup[iban] is None


def auto_assign(conn, tx_ids: list[int], *, commit: bool = True) -> int:
    """Ordnet Eingänge über gelernte und Stamm-IBANs zu.

    commit=False: läuft in der Transaktion des Aufrufers (Import, #7), ohne
    commit und ohne rollback; den Fehlerfall behandelt der Aufrufer.
    """
    if not commit:
        return _auto_assign(conn, tx_ids)
    try:
        assigned = _auto_assign(conn, tx_ids)
    except Exception:
        conn.rollback()
        raise
    conn.commit()
    return assigned


def _auto_assign(conn, tx_ids: list[int]) -> int:
    wanted = set(tx_ids)
    if not wanted:
        return 0
    lookup = _iban_lookup(conn)
    austritt = {
        r["id"]: r["austritt"]
        for r in conn.execute("select id, austritt from member where austritt is not null")
    }
    assigned = 0
    touched: set[int] = set()  # Mitglieder mit neuen Zahlungen
    rows = conn.execute(
        'select t.id, t.cp_iban, t.booking_date from "transaction" t'
        " where t.amount_cents > 0 and t.member_id is null and t.cp_iban is not null"
        " and t.no_member = 0 and "+_NEEDS_MEMBER+
        " order by t.booking_date, t.id"
    ).fetchall()
    for tx in rows:
        if tx["id"] not in wanted:
            continue
        member_id = lookup.get(normalize_iban(tx["cp_iban"]))
        if member_id is None:  # unbekannt oder mehrdeutig
            continue
        left = austritt.get(member_id)
        if left and tx["booking_date"] > left:
            # ausgetreten: bleibt in "Unklar", kein Rückgriff auf member.iban
            continue
        conn.execute(
            'update "transaction" set member_id=? where id=?',
            (member_id, tx["id"]),
        )
        ledger.book_fees_if_unbooked(conn, tx["id"])
        touched.add(member_id)
        assigned += 1
    # danach je Mitglied einmal chronologisch verteilen
    for member_id in sorted(touched):
        dues.rebuild_member(conn, member_id)
    return assigned


def unmatched(conn) -> list:
    return conn.execute(
        'select t.* from "transaction" t where t.amount_cents > 0 and t.member_id is null'
        " and "+_NEEDS_MEMBER+
        " order by t.booking_date desc, t.id desc"
    ).fetchall()
