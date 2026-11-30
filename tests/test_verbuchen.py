"""Verbuchen (#83): Status, Aufteilen, Speichern mit Merken, Ändern per Storno.
Nur erfundene Daten."""
import pytest

from kassivo import ledger, verbuchen
from kassivo.ledger import LedgerError, Part
from tests.test_ledger_booking import acc, count, valid_count
from tests.test_remember import PAYER, tx


def status(c, t):
    return c.execute(f'select {verbuchen.STATUS} from "transaction" t where t.id=?',
                     (t,)).fetchone()[0]


def row(c, t):
    return c.execute('select * from "transaction" where id=?', (t,)).fetchone()


def bank_sum(c):
    return ledger.balance(c, acc(c, 1200))


# --- Status ----------------------------------------------------------------------------

def test_status_new_and_booked(ledger_conn):
    c = ledger_conn
    t = tx(c, 1700)
    assert status(c, t) == "neu" and verbuchen.reason(c, row(c, t)) is None
    ledger.book_tx(c, t, [Part(acc(c, 3100), 1700)], source="manual")
    assert status(c, t) == "verbucht" and verbuchen.reason(c, row(c, t)) is None


def test_status_check_for_zero(ledger_conn):
    c = ledger_conn
    t = tx(c, 0)
    assert status(c, t) == "gesperrt" and "0,00" in verbuchen.reason(c, row(c, t))


def test_status_check_for_closed_period(ledger_conn):
    c = ledger_conn
    t = tx(c, 1700)
    c.execute("update period set status='closed', closed_at='2027-01-02T00:00:00'")
    assert status(c, t) == "gesperrt"
    assert "abgeschlossen" in verbuchen.reason(c, row(c, t))


def test_status_check_before_restart_in_open_period(ledger_conn):
    c = ledger_conn
    t = tx(c, 1700, day="2026-03-01")
    c.execute("insert into settings(key, value) values('restart_month', '2026-07')")
    assert status(c, t) == "gesperrt" and "Neustart" in verbuchen.reason(c, row(c, t))
    assert status(c, tx(c, 1700, day="2026-07-01")) == "neu"


def test_status_check_for_fees_without_member(ledger_conn):
    c = ledger_conn
    t = tx(c, 1700)
    ledger.book_tx(c, t, [Part(acc(c, 3000), 1700)], source="manual")
    assert status(c, t) == "pruefen" and "Mitglied" in verbuchen.reason(c, row(c, t))
    c.execute('update "transaction" set no_member=1 where id=?', (t,))
    assert status(c, t) == "verbucht"


# --- Aufteilen (Formular) -------------------------------------------------------------

def parse(amount, rows, allowed=(10, 11, 12), ccs=(7,)):
    return verbuchen.parse_rows(amount, [dict(zip(("account", "amount", "cc"), r))
                                         for r in rows], set(allowed), set(ccs))


def test_parse_single_row_empty_amount_is_full():
    parts, errors = parse(-500, [("10", "", "")])
    assert errors == [] and parts == [Part(10, -500, None)]


def test_parse_split_income():
    parts, errors = parse(10000, [("10", "60,00", "7"), ("11", "40", ""), ("", "", "")])
    assert errors == [] and parts == [Part(10, 6000, 7), Part(11, 4000, None)]


def test_parse_split_expense_signs_follow_direction():
    parts, errors = parse(-10000, [("10", "60,00", ""), ("11", "40,00", "")])
    assert errors == [] and parts == [Part(10, -6000, None), Part(11, -4000, None)]


def test_parse_minus_row_is_opposite_direction():
    """Eingang 98,50 = Beiträge 100,00 minus Gebühr 1,50."""
    parts, errors = parse(9850, [("10", "100,00", ""), ("11", "-1,50", "")])
    assert errors == [] and parts == [Part(10, 10000, None), Part(11, -150, None)]


def test_parse_sum_mismatch_names_rest():
    _, errors = parse(10000, [("10", "60,00", ""), ("11", "30,00", "")])
    assert len(errors) == 1 and "10,00 €" in errors[0]


@pytest.mark.parametrize("amount", ["0", "0,00", "10,005", "1,2,3", "abc", "1e3"])
def test_parse_bad_amounts(amount):
    _, errors = parse(10000, [("10", amount, ""), ("11", "1,00", "")])
    assert errors


def test_parse_two_rows_need_amounts():
    _, errors = parse(10000, [("10", "", ""), ("11", "", "")])
    assert errors


def test_parse_amount_without_account():
    _, errors = parse(10000, [("", "100,00", "")])
    assert errors


def test_parse_unknown_account_and_cost_center():
    assert parse(10000, [("99", "", "")])[1]
    assert parse(10000, [("10", "", "99")])[1]
    assert parse(10000, [("x", "", "")])[1]


def test_parse_duplicate_account():
    _, errors = parse(10000, [("10", "50,00", ""), ("10", "50,00", "")])
    assert errors


def test_parse_nothing_chosen():
    _, errors = parse(10000, [("", "", "")])
    assert errors


# --- Speichern ---------------------------------------------------------------------------

def test_save_books_and_remembers(ledger_conn):
    c = ledger_conn
    t = tx(c, 1700)
    other = tx(c, 2500)
    pid, more, _why = verbuchen.save(c, t, [Part(acc(c, 3100), 1700)], remember=True)
    assert valid_count(c, t) == 1 and more == 1 and valid_count(c, other) == 1
    assert c.execute("select account_id from remembered_booking").fetchone()[0] == acc(c, 3100)


def test_save_without_remember_learns_nothing(ledger_conn):
    c = ledger_conn
    t, other = tx(c, 1700), tx(c, 2500)
    verbuchen.save(c, t, [Part(acc(c, 3100), 1700)], remember=False)
    assert count(c, "remembered_booking") == 0 and valid_count(c, other) == 0


def test_save_split_does_not_change_remembered(ledger_conn):
    c = ledger_conn
    t = tx(c, 1700)
    verbuchen.save(c, t, [Part(acc(c, 3100), 1700)], remember=True)
    t2 = tx(c, 1000)
    c.execute("delete from remembered_booking")  # nur Gemerktes, keine Buchung
    verbuchen.save(c, t2, [Part(acc(c, 3100), 600), Part(acc(c, 3900), 400)], remember=True)
    assert count(c, "remembered_booking") == 0


def test_save_twice_same_is_one_posting(ledger_conn):
    c = ledger_conn
    t = tx(c, 1700)
    p1, _, _ = verbuchen.save(c, t, [Part(acc(c, 3100), 1700)], remember=True)
    p2, _, _ = verbuchen.save(c, t, [Part(acc(c, 3100), 1700)], remember=True)
    assert p1 == p2 and count(c, "posting") == 1


def test_change_reverses_and_rebooks_bank_unchanged(ledger_conn):
    c = ledger_conn
    t = tx(c, 1700)
    verbuchen.save(c, t, [Part(acc(c, 3100), 1700)], remember=False)
    assert bank_sum(c) == 1700
    verbuchen.save(c, t, [Part(acc(c, 3100), 1000), Part(acc(c, 3900), 700)], remember=False)
    assert count(c, "posting") == 3 and valid_count(c, t) == 1 and bank_sum(c) == 1700
    assert ledger.balance(c, acc(c, 3100)) == -1000


def test_save_locked_raises_reason(ledger_conn):
    c = ledger_conn
    t = tx(c, 1700)
    c.execute("update period set status='closed', closed_at='2027-01-02T00:00:00'")
    with pytest.raises(LedgerError, match="abgeschlossen"):
        verbuchen.save(c, t, [Part(acc(c, 3100), 1700)], remember=True)
    assert count(c, "posting") == 0 and count(c, "remembered_booking") == 0


def test_save_rejects_wrong_sum_in_domain(ledger_conn):
    c = ledger_conn
    t = tx(c, 1700)
    with pytest.raises(LedgerError):
        verbuchen.save(c, t, [Part(acc(c, 3100), 1600)], remember=True)
    assert count(c, "posting") == 0


def test_unbook_makes_new(ledger_conn):
    c = ledger_conn
    t = tx(c, 1700)
    verbuchen.save(c, t, [Part(acc(c, 3100), 1700)], remember=False)
    assert verbuchen.unbook(c, t) is True
    assert status(c, t) == "neu" and bank_sum(c) == 0
    assert verbuchen.unbook(c, t) is False


# --- Anzeige ---------------------------------------------------------------------------

def test_current_parts_in_direction(ledger_conn):
    c = ledger_conn
    cc = ledger.create_cost_center(c, "Jugend")
    t = tx(c, -1000)
    verbuchen.save(c, t, [Part(acc(c, 4100), -300, cc), Part(acc(c, 4900), -700)],
                   remember=False)
    assert verbuchen.current_parts(c, t) == [
        {"account_id": acc(c, 4100), "cents": 300, "cost_center_id": cc},
        {"account_id": acc(c, 4900), "cents": 700, "cost_center_id": None}]
    assert verbuchen.current_parts(c, tx(c, 5)) == []


def test_history_lists_reversed(ledger_conn):
    c = ledger_conn
    t = tx(c, 1700)
    verbuchen.save(c, t, [Part(acc(c, 3100), 1700)], remember=False)
    verbuchen.save(c, t, [Part(acc(c, 3900), 1700)], remember=False)
    h = verbuchen.history(c, t)
    assert [(p["kind"]) for p in h] == ["storniert", "storno", "gültig"]
    assert "Spenden" in h[0]["rows"][0]["text"]

