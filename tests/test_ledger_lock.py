"""Sperrgrund für das Verbuchen (#83, Plan E2): abgeschlossene Periode, vor dem Neustart.
Nur erfundene Daten."""
import pytest

from kassivo import categories, ledger
from kassivo.ledger import LedgerError, Part
from tests.test_ledger_booking import acc, bank_tx, valid_count


def _restart(c, month):
    c.execute("insert into settings(key, value) values('restart_month', ?)"
              " on conflict(key) do update set value = excluded.value", (month,))


def test_open_period_has_no_reason(ledger_conn):
    assert ledger.lock_reason(ledger_conn, "2026-03-01") is None


def test_closed_period_reason_names_period(ledger_conn):
    c = ledger_conn
    c.execute("update period set status='closed', closed_at='2027-01-02T00:00:00'")
    text = ledger.lock_reason(c, "2026-03-01")
    assert "abgeschlossen" in text and "Jahr 2026" in text


def test_before_restart_reason_even_in_open_period(ledger_conn):
    c = ledger_conn
    _restart(c, "2026-07")
    text = ledger.lock_reason(c, "2026-06-30")
    assert "Neustart" in text and "Eröffnungsbestand" in text
    assert ledger.lock_reason(c, "2026-07-01") is None


def test_book_tx_refuses_locked_with_reason(ledger_conn):
    c = ledger_conn
    _restart(c, "2026-07")
    tx = bank_tx(c, 1700, day="2026-03-01")
    with pytest.raises(LedgerError, match="Neustart"):
        ledger.book_tx(c, tx, [Part(acc(c, 3100), 1700)], source="manual")
    assert valid_count(c, tx) == 0


def test_book_fees_skips_before_restart(ledger_conn):
    c = ledger_conn
    _restart(c, "2026-07")
    tx = bank_tx(c, 1700, day="2026-03-01")
    assert ledger.book_fees_if_unbooked(c, tx) is False
    assert valid_count(c, tx) == 0


def test_rules_skip_before_restart(ledger_conn):
    c = ledger_conn
    _restart(c, "2026-07")
    old = bank_tx(c, 1700, day="2026-03-01")
    new = bank_tx(c, 1700, day="2026-08-01")
    categories.add_rule(c, acc(c, 3100), "cp_name", "Erika")
    assert categories.apply_rules(c, [old, new]) == 1
    assert valid_count(c, old) == 0 and valid_count(c, new) == 1


def test_unbook_old_booking_in_open_period_still_possible(ledger_conn):
    """Vor dem Neustart schon verbucht (ältere Version): Aufheben bleibt möglich."""
    c = ledger_conn
    tx = bank_tx(c, 1700, day="2026-03-01")
    ledger.book_tx(c, tx, [Part(acc(c, 3100), 1700)], source="manual")
    _restart(c, "2026-07")
    assert ledger.unbook_tx(c, tx, source="manual") is True
    assert valid_count(c, tx) == 0


def test_restart_key_matches_dues():
    from kassivo import dues
    assert ledger.RESTART_KEY == dues.RESTART_KEY
