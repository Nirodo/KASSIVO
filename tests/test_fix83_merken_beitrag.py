"""Fixrunde #83 (C1, I1): Beitragslogik hat Vorrang vor Gemerktem und Regeln; als Beitrag
zählt nur der Anteil auf dem Beitragskonto. Nur erfundene Daten."""
from datetime import date

import pytest

from kassivo import categories, dues, ledger, matching, remember, verbuchen
from kassivo.ingest import import_and_assign
from kassivo.ledger import LedgerError, Part
from kassivo.members import create_member
from tests.helpers import IBAN, make_camt, make_zip

PAYER = "XX00FAKEPAYER00000000001"
STRANGER = "XX00FAKESTRANGER0000002"


def acc(c, number):
    return c.execute("select id from ledger_account where number=?", (number,)).fetchone()[0]


def tx(c, amount=1700, day="2026-03-02", iban=PAYER, name="Anna Muster", member=None):
    c.execute("insert or ignore into account(id, iban) values(1, ?)", (IBAN,))
    n = c.execute('select count(*) from "transaction"').fetchone()[0]
    return c.execute(
        'insert into "transaction"(account_id, booking_date, amount_cents, cp_iban, cp_name,'
        " purpose, member_id, dedupe_key) values(1,?,?,?,?,?,?,?)",
        (day, amount, iban, name, "Zweck", member, f"k{n}")).lastrowid


def counters(c, t):
    return ledger.counter_accounts(c, [t]).get(t)


def allocs(c, t):
    return [(r[0], r[1], r[2]) for r in c.execute(
        "select month, cents, status from allocation where tx_id=? order by month", (t,))]


@pytest.fixture
def anna(ledger_conn):
    c = ledger_conn
    dues.set_check_start(c, "2026-01")
    m = create_member(c, "Anna Muster", "Aktiv", date(2026, 1, 1), iban=PAYER)
    c.commit()
    return m


def remembered(c):
    return [(r["direction"], r["key"], r["account_id"]) for r in
            c.execute("select * from remembered_booking order by id")]


# --- C1: Merken -----------------------------------------------------------------------

def test_spende_of_member_is_not_remembered(ledger_conn, anna):
    c = ledger_conn
    t = tx(c, 5000, member=anna)
    _pid, more, blocked = verbuchen.save(c, t, [Part(acc(c, 3100), 5000)], remember=True,
                                         member_id=anna)
    assert blocked == verbuchen.NOT_REMEMBERED_MEMBER and more == 0
    assert remembered(c) == []


def test_remembered_spende_never_applied_to_member_income(ledger_conn, anna):
    c = ledger_conn
    c.execute("insert into remembered_booking(direction, key_kind, key, account_id)"
              " values('in', 'iban', ?, ?)", (PAYER, acc(c, 3100)))
    t = tx(c, 1700)
    assert remember.apply(c, [t], source="import") == 0
    assert counters(c, t) is None


@pytest.mark.parametrize("multi", [True, False])
def test_known_iban_without_member_blocks_too(ledger_conn, multi):
    c = ledger_conn
    if multi:  # "zahlt für mehrere"
        c.execute("insert into member_iban(iban, member_id) values(?, null)", (PAYER,))
    else:      # zwei Mitglieder mit derselben IBAN in den Stammdaten
        for name in ("A", "B"):
            create_member(c, name, "Aktiv", date(2026, 1, 1), iban=PAYER)
    c.execute("insert into remembered_booking(direction, key_kind, key, account_id)"
              " values('in', 'iban', ?, ?)", (PAYER, acc(c, 3100)))
    t = tx(c, 1700)
    assert remember.apply(c, [t], source="import") == 0


def test_member_name_without_iban_blocks(ledger_conn, anna):
    c = ledger_conn
    c.execute("insert into remembered_booking(direction, key_kind, key, account_id)"
              " values('in', 'name', 'anna muster', ?)", (acc(c, 3900),))
    t = tx(c, 1700, iban=None, name="ANNA  Muster")
    assert remember.apply(c, [t], source="import") == 0


def test_stranger_and_outgoing_still_apply(ledger_conn, anna):
    c = ledger_conn
    c.execute("insert into remembered_booking(direction, key_kind, key, account_id)"
              " values('in', 'iban', ?, ?)", (STRANGER, acc(c, 3100)))
    c.execute("insert into remembered_booking(direction, key_kind, key, account_id)"
              " values('out', 'iban', ?, ?)", (PAYER, acc(c, 4900)))
    t1, t2 = tx(c, 900, iban=STRANGER, name="Fremd"), tx(c, -500)
    assert remember.apply(c, [t1, t2], source="import") == 2


def test_remembered_fees_account_may_apply(ledger_conn, anna):
    c = ledger_conn
    c.execute("insert into remembered_booking(direction, key_kind, key, account_id)"
              " values('in', 'iban', ?, ?)", (PAYER, acc(c, 3000)))
    t = tx(c, 1700)
    assert remember.apply(c, [t], source="import") == 1


def test_rule_does_not_book_member_income_elsewhere(ledger_conn, anna):
    c = ledger_conn
    categories.add_rule(c, acc(c, 3100), "cp_name", "Anna")
    t = tx(c, 1700)
    assert categories.apply_rules(c, [t]) == 0
    other = tx(c, 900, iban=STRANGER, name="Anna Fremd")
    assert categories.apply_rules(c, [other]) == 1


def test_unchanged_save_keeps_remembered_and_books_nothing_else(ledger_conn):
    c = ledger_conn
    t = tx(c, 900, iban=STRANGER, name="Fremd")
    verbuchen.save(c, t, [Part(acc(c, 3100), 900)], remember=False)
    c.execute("insert into remembered_booking(direction, key_kind, key, account_id)"
              " values('in', 'iban', ?, ?)", (STRANGER, acc(c, 3900)))
    other = tx(c, 400, iban=STRANGER, name="Fremd")
    _pid, more, _b = verbuchen.save(c, t, [Part(acc(c, 3100), 900)], remember=True)
    assert more == 0 and remembered(c) == [("in", STRANGER, acc(c, 3900))]
    assert counters(c, other) is None


def test_repro_april_fee_after_donation(ledger_conn, anna, tmp_path):
    """Repro der Review: Spende gemerkt, danach Aprilbeitrag per Import."""
    c = ledger_conn

    def imp(name, entries, day):
        p = tmp_path / name
        p.write_bytes(make_zip({"a.xml": make_camt(IBAN, 10000, entries, day)}))
        return import_and_assign(c, p)

    imp("1.zip", [{"amount": 5000, "name": "Anna Muster", "cp_iban": PAYER,
                   "purpose": "Spende Fest", "ref": "R2"}], "2026-03-02")
    t = c.execute('select id from "transaction" where purpose=?', ("Spende Fest",)).fetchone()[0]
    verbuchen.save(c, t, [Part(acc(c, 3100), 5000)], remember=True, member_id=anna)
    c.commit()
    imp("2.zip", [{"amount": 1700, "name": "Anna Muster", "cp_iban": PAYER,
                   "purpose": "Beitrag April", "ref": "R3"}], "2026-04-02")
    april = c.execute('select id, member_id from "transaction" where purpose=?',
                      ("Beitrag April",)).fetchone()
    assert april["member_id"] == anna
    assert counters(c, april["id"]) == [acc(c, 3000)]
    assert sum(a[1] for a in allocs(c, april["id"])) == 1700


# --- I1: Beitragsanteil ---------------------------------------------------------------

def test_fee_share_values(ledger_conn, anna):
    c = ledger_conn
    t = tx(c, 5000, member=anna)
    assert ledger.fee_cents(c, t) == 5000  # ohne Buchung: ganzer Betrag
    ledger.book_tx(c, t, [Part(acc(c, 3000), 1700), Part(acc(c, 3100), 3300)], source="manual")
    assert ledger.fee_cents(c, t) == 1700
    ledger.book_tx(c, t, [Part(acc(c, 3100), 5000)], source="manual")
    assert ledger.fee_cents(c, t) == 0


def test_split_allocates_only_fee_share(ledger_conn, anna):
    c = ledger_conn
    t = tx(c, 5000)
    ledger.book_tx(c, t, [Part(acc(c, 3000), 1700), Part(acc(c, 3100), 3300)], source="manual")
    matching.assign_member(c, t, anna, learn=False)
    assert allocs(c, t) == [("2026-03", 1700, "confirmed")]


def test_pure_donation_with_member_pays_nothing(ledger_conn, anna):
    c = ledger_conn
    t = tx(c, 1700)
    ledger.book_tx(c, t, [Part(acc(c, 3100), 1700)], source="manual")
    matching.assign_member(c, t, anna, learn=False)
    assert allocs(c, t) == []
    assert dues.month_status(c, anna, "2026-03", date(2026, 3, 5)).paid == 0


def test_confirm_allocations_checks_fee_share(ledger_conn, anna):
    c = ledger_conn
    t = tx(c, 5000)
    ledger.book_tx(c, t, [Part(acc(c, 3000), 1700), Part(acc(c, 3100), 3300)], source="manual")
    matching.assign_member(c, t, anna, learn=False)
    with pytest.raises(ValueError, match="Beitrag"):
        dues.confirm_allocations(c, t, [("2026-03", 5000)])
    dues.confirm_allocations(c, t, [("2026-04", 1700)])
    assert allocs(c, t) == [("2026-04", 1700, "confirmed")]


def test_rebooking_recomputes_auto_allocations(ledger_conn, anna):
    c = ledger_conn
    t = tx(c, 1700)
    matching.assign_member(c, t, anna, learn=False)  # Beiträge, automatisch verteilt
    assert allocs(c, t) == [("2026-03", 1700, "confirmed")]
    ledger.book_tx(c, t, [Part(acc(c, 3100), 1700)], source="manual")
    assert allocs(c, t) == []
    ledger.unbook_tx(c, t, source="manual")  # ohne Buchung zählt wieder alles
    assert allocs(c, t) == [("2026-03", 1700, "confirmed")]


def test_rebooking_refused_when_user_confirmed(ledger_conn, anna):
    c = ledger_conn
    t = tx(c, 1700)
    matching.assign_member(c, t, anna, learn=False)
    dues.confirm_allocations(c, t, [("2026-03", 1700)])
    with pytest.raises(LedgerError, match="Verteilung aufheben"):
        ledger.book_tx(c, t, [Part(acc(c, 3100), 1700)], source="manual")
    assert counters(c, t) == [acc(c, 3000)]
    assert allocs(c, t) == [("2026-03", 1700, "confirmed")]


def test_balances_unchanged_by_fee_rule(ledger_conn, anna):
    c = ledger_conn
    t = tx(c, 5000)
    ledger.book_tx(c, t, [Part(acc(c, 3000), 1700), Part(acc(c, 3100), 3300)], source="manual")
    assert ledger.balance(c, acc(c, 1200)) == 5000


def test_donation_after_partial_month_stores_no_zero_row(ledger_conn, anna):
    """Re-Review N1: Beitragsanteil 0 darf keine 0,00-€-Verteilung erzeugen."""
    c = ledger_conn
    first = tx(c, 1000, day="2026-02-02", member=anna)
    dues.confirm_allocations(c, first, [("2026-02", 1000)])
    gift = tx(c, 5000, day="2026-03-02", member=anna)
    verbuchen.save(c, gift, [Part(acc(c, 3100), 5000)], remember=False, member_id=anna)
    dues.propose_allocations(c, gift)
    assert allocs(c, gift) == []
