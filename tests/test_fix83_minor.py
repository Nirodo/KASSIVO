"""Fixrunde #83, kleinere Punkte: Gesperrt, Betrag mit Punkt, Hinweis außerhalb der aktiven
Periode, reservierter Name im Report, "Es wurde nichts gespeichert". Nur erfundene Daten."""
import re
from datetime import date

import pytest

from kassivo import ledger, reports, verbuchen
from kassivo.db import connect
from kassivo.ledger import Part
from tests.helpers import make_client
from tests.test_remember import tx as rtx
from tests.test_web_verbuchen import acc, tx

YEAR = date.today().year


def status(c, t):
    return c.execute(f'select {verbuchen.STATUS} from "transaction" t where t.id=?',
                     (t,)).fetchone()[0]


# --- Gesperrt ---------------------------------------------------------------------------

def test_locked_has_own_status(ledger_conn):
    c = ledger_conn
    t = rtx(c, 1700)
    c.execute("update period set status='closed', closed_at='2027-01-02T00:00:00'")
    assert status(c, t) == "gesperrt" and verbuchen.STATUS_TEXT["gesperrt"] == "Gesperrt"
    assert "abgeschlossen" in verbuchen.reason(c, c.execute(
        'select * from "transaction" where id=?', (t,)).fetchone())


def test_zero_and_before_restart_are_locked(ledger_conn):
    c = ledger_conn
    assert status(c, rtx(c, 0)) == "gesperrt"
    c.execute("insert into settings(key, value) values('restart_month', '2026-07')")
    assert status(c, rtx(c, 1700, day="2026-03-01")) == "gesperrt"


def test_booked_in_closed_period_stays_booked(ledger_conn):
    c = ledger_conn
    t = rtx(c, 1700)
    ledger.book_tx(c, t, [Part(acc(c, 3100), 1700)], source="manual")
    c.execute("update period set status='closed', closed_at='2027-01-02T00:00:00'")
    assert status(c, t) == "verbucht"


# --- Betrag mit Punkt ---------------------------------------------------------------------

@pytest.mark.parametrize("text,cents", [("12.50", 1250), ("1.250", 125000),
                                        ("1.250,00", 125000), ("12,5", 1250)])
def test_amount_formats(text, cents):
    parts, errors = verbuchen.parse_rows(cents, [{"account": "10", "amount": text, "cc": ""}],
                                         {10}, set())
    assert errors == [] and parts[0].cents == cents


def test_minus_with_dot():
    parts, errors = verbuchen.parse_rows(9850, [{"account": "10", "amount": "100.00", "cc": ""},
                                                {"account": "11", "amount": "-1.50", "cc": ""}],
                                         {10, 11}, set())
    assert errors == [] and [p.cents for p in parts] == [10000, -150]


@pytest.mark.parametrize("text", ["12.5", "1.2.3", "12.50.1", "12.500,5.0"])
def test_ambiguous_dot_amounts_rejected(text):
    _parts, errors = verbuchen.parse_rows(10000, [{"account": "10", "amount": text, "cc": ""},
                                                  {"account": "11", "amount": "1,00", "cc": ""}],
                                          {10, 11}, set())
    assert errors and "Format" in errors[0]


# --- Report: Konto mit dem reservierten Namen ----------------------------------------------

def test_account_named_like_unbooked_row_is_distinguishable(ledger_conn):
    c = ledger_conn
    c.execute("insert into ledger_account(number, name, kind) values(3950, 'Nicht verbucht',"
              " 'income')")  # vor der Umbenennung angelegt
    own = c.execute("select id from ledger_account where number=3950").fetchone()[0]
    ledger.book_tx(c, rtx(c, 1700), [Part(own, 1700)], source="manual")
    rtx(c, 500)  # nicht verbucht
    names = [g["name"] for g in reports.year_summary(c, 2026)["by_category"]]
    assert len(names) == len(set(names)) and "Nicht verbucht" in names
    assert "3950 Nicht verbucht" in names


# --- Web ------------------------------------------------------------------------------------

@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "t.db"


@pytest.fixture
def client(db_path):
    return make_client(db_path)


@pytest.fixture
def db(db_path, client):
    c = connect(db_path)
    yield c
    c.close()


def _text(html):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


def test_hint_for_open_work_outside_active_period(client, db):
    tx(db, 1700, day=f"{YEAR}-02-01", purpose="Heuer")
    t = _text(client.get("/transactions").text)
    assert "außerhalb" not in t
    tx(db, 1700, day=f"{YEAR - 2}-02-01", purpose="Alt")
    r = client.get("/transactions")
    assert "außerhalb der aktiven Periode" in _text(r.text) and "1 neue" in _text(r.text)
    assert 'href="/transactions?year=all"' in r.text
    assert "außerhalb" not in _text(client.get("/transactions?year=all").text)


def test_locked_badge_in_list(client, db):
    tx(db, 0, purpose="Null")
    t = _text(client.get("/transactions?year=all").text)
    assert "Gesperrt" in t


def test_zuordnungen_error_says_nothing_saved(client, db):
    db.execute("insert into remembered_booking(direction, key_kind, key, account_id)"
               " values('in','iban','XX00FAKE1',?)", (acc(db, 3100),))
    db.commit()
    from kassivo import remember
    e = remember.entries(db)[0]
    r = client.post(f"/zuordnungen/konto/{e['id']}",
                    data={"check": e["check"], "account_id": str(acc(db, 1200))})
    assert r.status_code == 422 and "Es wurde nichts gespeichert" in _text(r.text)
