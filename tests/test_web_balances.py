"""Kontostände /balances, Eröffnungsbestand und Kachel auf der Startseite (Task 8, E11).
Nur erfundene Daten, frische Datenbank je Test."""
import re
from datetime import date

import pytest

from kassivo import ledger, periods
from kassivo.db import connect
from tests.helpers import book_on, make_client

YEAR = date.today().year
DAY = f"{YEAR}-01-01"
FULL = "XX00FAKEOWN0000009876"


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


def _id(db, name):
    return next(a["id"] for a in ledger.list_accounts(db) if a["name"] == name)


def _text(html):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


def _card(html, account_id):
    m = re.search(rf'<section[^>]*id="konto-{account_id}".*?</section>', html, re.S)
    assert m, account_id
    return _text(m[0])


def _open(client, account_id, amount, day=DAY):
    return client.post(f"/balances/{account_id}/opening", data={"amount": amount, "day": day})


def _rows(db, account_id):
    return [tuple(r) for r in db.execute(
        "select r.debit_account_id, r.credit_account_id, r.cents from posting_row r"
        " join posting p on p.id = r.posting_id where p.opening_account_id = ? order by r.id",
        (account_id,))]


def _bank(db, n=0, day=None):
    """Bankkonto verknüpfen und n unverbuchte Eingänge zu 10,00 € und 20,00 € anlegen."""
    db.execute("insert or ignore into account(id, iban) values(1, ?)", (FULL,))
    ledger.bank_ledger_account(db, 1)
    ids = []
    for i in range(n):
        ids.append(db.execute(
            'insert into "transaction"(account_id, booking_date, amount_cents, purpose,'
            " dedupe_key) values(1,?,?,?,?)",
            (day or f"{YEAR}-02-0{i + 1}", 1000 * (i + 1), f"Zweck{i}", f"k{i}")).lastrowid)
    db.commit()
    return ids


# --- Anzeige -------------------------------------------------------------------------

def test_empty_shows_zero_and_hint(client, db):
    r = client.get("/balances")
    assert r.status_code == 200
    card = _card(r.text, _id(db, "Bank"))
    assert "0,00 €" in card and "Eröffnungsbestand eintragen" in card
    assert f"Periode: Jahr {YEAR}" in _text(r.text)


def test_cash_without_transactions_only_booked(client, db):
    card = _card(client.get("/balances").text, _id(db, "Barkasse"))
    assert "Gebuchter Stand" in card and "laut Umsätzen" not in card


# --- Eröffnungsbestand ---------------------------------------------------------------

def test_opening_positive_books_against_equity(client, db):
    bank, equity = _id(db, "Bank"), ledger.equity_account_id(db)
    r = _open(client, bank, "1.234,56")
    assert r.status_code == 303 and r.headers["location"] == "/balances?ok=opening"
    assert _rows(db, bank) == [(bank, equity, 123456)]
    card = _card(client.get("/balances").text, bank)
    assert "1.234,56 €" in card and f"01.01.{YEAR}" in card


def test_opening_negative_is_credit_and_overdrawn(client, db):
    bank, equity = _id(db, "Bank"), ledger.equity_account_id(db)
    assert _open(client, bank, "-50,00").status_code == 303
    assert _rows(db, bank) == [(equity, bank, 5000)]
    card = _card(client.get("/balances").text, bank)
    assert "-50,00 €" in card and "überzogen" in card


def test_same_twice_no_second_posting_change_reverses(client, db):
    bank = _id(db, "Bank")
    _open(client, bank, "100,00")
    _open(client, bank, "100,00")
    assert db.execute("select count(*) from posting").fetchone()[0] == 1
    _open(client, bank, "250,00")
    assert db.execute("select count(*) from posting").fetchone()[0] == 3  # Storno + neu
    assert ledger.balance(db, bank) == 25000
    assert ledger.get_opening(db, bank) == (25000, DAY)


def test_empty_amount_removes(client, db):
    bank = _id(db, "Bank")
    _open(client, bank, "100,00")
    assert _open(client, bank, "").status_code == 303
    assert ledger.get_opening(db, bank) is None and ledger.balance(db, bank) == 0
    assert _open(client, bank, "0,00").status_code == 303  # nichts mehr da: kein Fehler


@pytest.mark.parametrize("amount", ["12.5x", "1,234", "abc", "100000000,01", "-100000000,01"])
def test_bad_amount_422(client, db, amount):
    r = _open(client, _id(db, "Bank"), amount)
    assert r.status_code == 422 and "Betrag" in r.text
    assert db.execute("select count(*) from posting").fetchone()[0] == 0


def test_limit_amount_ok(client, db):
    assert _open(client, _id(db, "Bank"), "100.000.000,00").status_code == 303


def test_day_outside_periods_422_no_new_period(client, db):
    before = len(periods.list_periods(db))
    r = _open(client, _id(db, "Bank"), "10,00", f"{YEAR + 4}-01-01")
    assert r.status_code == 422 and "keine offene Buchungsperiode" in r.text
    assert len(periods.list_periods(db)) == before
    r = _open(client, _id(db, "Bank"), "10,00", "kein Datum")
    assert r.status_code == 422 and "Datum" in r.text


def test_wrong_account_422_and_unknown_404(client, db):
    r = _open(client, _id(db, "Beiträge"), "10,00")
    assert r.status_code == 422 and "Aktivkonten" in r.text
    assert _open(client, 9999, "10,00").status_code == 404


def test_foreign_origin_403(client, db):
    r = client.post(f"/balances/{_id(db, 'Bank')}/opening", data={"amount": "1", "day": DAY},
                    headers={"Origin": "http://evil.example"})
    assert r.status_code == 403


# --- Vergleich mit dem Kontoauszug ---------------------------------------------------

def test_bank_unbooked_difference_then_matches(client, db):
    bank = _id(db, "Bank")
    t1, t2 = _bank(db, 2)
    _open(client, bank, "100,00")
    card = _card(client.get("/balances").text, bank)
    assert "laut Umsätzen" in card and "130,00 €" in card and "100,00 €" in card
    assert "2 Umsätze noch nicht verbucht (Unterschied 30,00 €)" in card
    assert 'href="/transactions?year=all&amp;category=none"' in client.get("/balances").text
    book_on(db, t1, "Spenden")
    db.commit()
    card = _card(client.get("/balances").text, bank)
    assert "1 Umsatz noch nicht verbucht (Unterschied 20,00 €)" in card
    book_on(db, t2, "Spenden")
    db.commit()
    card = _card(client.get("/balances").text, bank)
    assert "stimmt" in card and "noch nicht verbucht" not in card
    assert "FAKEOWN0000009876" not in client.get("/balances").text  # nur maskiert


def test_one_cash_account_kasse_and_transactions_before_opening(client, db):
    """Nutzerfall: "Bank" heißt "Kasse", Barkasse ausgeblendet, Start mit Startkapital."""
    bank, cash = _id(db, "Bank"), _id(db, "Barkasse")
    _bank(db, 1, day=f"{YEAR}-01-05")
    ledger.update_account(db, bank, name="Kasse", number=1200,
                          group_id=next(a for a in ledger.list_accounts(db) if a["id"] == bank)["group_id"])
    ledger.set_account_hidden(db, cash, True)
    db.commit()
    _open(client, bank, "500,00", f"{YEAR}-02-01")
    t = client.get("/balances").text
    assert f'id="konto-{cash}"' not in t
    card = _card(t, bank)
    assert "1200 Kasse" in card
    assert "1 Umsatz liegt vor dem Datum des Eröffnungsbestands" in card


# --- Startseite ----------------------------------------------------------------------

def _money(html, key):
    m = re.search(rf'data-money="{key}"[^>]*>([^<]+)<', html)
    assert m, key
    return m[1].strip()


def test_overview_tile_same_sum_as_balances(client, db):
    _bank(db, 1)
    _open(client, _id(db, "Bank"), "1.000,00")
    _open(client, _id(db, "Barkasse"), "50,00")
    start, page = client.get("/").text, client.get("/balances").text
    assert _money(start, "booked") == _money(page, "booked") == "1.050,00 €"
    assert _money(start, "statement") == _money(page, "statement") == "1.060,00 €"
    assert 'href="/balances"' in start and "1 Umsatz noch nicht verbucht" in _text(start)
