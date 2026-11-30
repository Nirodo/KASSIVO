"""Oberfläche Verbuchen (#83): Umsatzliste mit Status, Verbuchen-Seite, Aufheben.
Nur erfundene Daten."""
import re
from datetime import date
from urllib.parse import quote

import pytest

from kassivo import ledger
from kassivo.db import connect
from kassivo.members import create_member
from tests.helpers import make_client

PAYER = "XX00FAKEPAYER00000000001"
YEAR = date.today().year
DAY = f"{YEAR}-03-01"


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


def acc(db, number):
    return db.execute("select id from ledger_account where number=?", (number,)).fetchone()[0]


def tx(db, amount=1700, day=DAY, iban=PAYER, name="Erika Muster", purpose="Zweck"):
    db.execute("insert or ignore into account(id, iban) values(1, 'XX00FAKEOWN0000000001')")
    n = db.execute('select count(*) from "transaction"').fetchone()[0]
    cur = db.execute(
        'insert into "transaction"(account_id, booking_date, amount_cents, cp_iban, cp_name,'
        " purpose, dedupe_key) values(1,?,?,?,?,?,?)", (day, amount, iban, name, purpose, f"k{n}"))
    db.commit()
    return cur.lastrowid


def valid(db, t):
    return ledger.valid_posting_id(db, t)


def counters(db, t):
    return ledger.counter_accounts(db, [t]).get(t)


def state(db, t):
    """Stand wie beim Laden der Seite (#83, I2)."""
    r = db.execute('select member_id, no_member from "transaction" where id=?', (t,)).fetchone()
    pid = ledger.valid_posting_id(db, t)
    return f"{pid or 0}:{r[0] or 0}:{1 if r[1] else 0}" if r else ""


def book(client, t, data, nxt="/transactions?year=all"):
    db = connect(client.app.state.db_path)
    try:
        seen = state(db, t)
    finally:
        db.close()
    return client.post(f"/transactions/{t}/book", data={"next": nxt, "state": seen, **data})


# --- Liste --------------------------------------------------------------------------------

def test_list_shows_status_words_and_action(client, db):
    t1, t2 = tx(db, 1700), tx(db, 900, purpose="Spende")
    ledger.book_tx(db, t2, [ledger.Part(acc(db, 3100), 900)], source="manual")
    db.commit()
    r = client.get("/transactions?year=all")
    assert r.status_code == 200
    t = _text(r.text)
    assert "Neu" in t and "Verbucht" in t and "Status" in t
    assert f'href="/transactions/{t1}/book?next=' in r.text
    assert "Verbuchen" in t and "Ändern" in t
    assert "Kategorie" not in r.text


def test_list_default_is_active_period(client, db):
    tx(db, 1700, day=f"{YEAR}-02-01", purpose="Diesjährig")
    tx(db, 1700, day=f"{YEAR - 3}-02-01", purpose="Uralt")
    t = _text(client.get("/transactions").text)
    assert "Diesjährig" in t and "Uralt" not in t
    assert f"Jahr {YEAR}" in t
    assert "Uralt" in _text(client.get("/transactions?year=all").text)


def test_list_status_filter_and_counts(client, db):
    tx(db, 1700, purpose="Zweckneu")
    t2 = tx(db, 900, purpose="Zweckfertig")
    ledger.book_tx(db, t2, [ledger.Part(acc(db, 3100), 900)], source="manual")
    db.commit()
    t = _text(client.get("/transactions?year=all&status=neu").text)
    assert "Zweckneu" in t and "Zweckfertig" not in t
    t = _text(client.get("/transactions?year=all&status=verbucht").text)
    assert "Zweckfertig" in t and "Zweckneu" not in t
    assert client.get("/transactions?year=all&status=bogus").status_code == 422


def test_list_check_status_names_reason(client, db):
    tx(db, 0, purpose="Nullsumme")
    t = _text(client.get("/transactions?year=all").text)
    assert "Prüfen" in t and "0,00 €" in t


# --- Verbuchen-Seite ----------------------------------------------------------------------

def test_book_page_shows_tx_masked_and_choices(client, db):
    t = tx(db, 1700)
    ledger.create_cost_center(db, "Sommerfest")
    db.commit()
    r = client.get(f"/transactions/{t}/book?next=%2Ftransactions")
    assert r.status_code == 200
    assert PAYER not in r.text and PAYER[-4:] in r.text
    txt = _text(r.text)
    assert "Wofür?" in txt and "Kostenstelle" in txt and "Sommerfest" in txt
    assert "Spenden" in txt and "merken" in txt
    assert re.search(r'name="remember" value="on" checked', r.text)
    assert "<script" not in r.text and "Kategorie" not in r.text


def test_book_simple_and_back_to_list(client, db):
    t = tx(db, 1700)
    r = book(client, t, {"account_0": str(acc(db, 3100)), "amount_0": "", "remember": "on",
                         "action": "save"})
    assert r.status_code == 303
    assert r.headers["location"].startswith("/transactions?year=all")
    assert counters(db, t) == [acc(db, 3100)]
    assert db.execute("select count(*) from remembered_booking").fetchone()[0] == 1


def test_book_split_with_cost_center(client, db):
    t = tx(db, 10000)
    cc = ledger.create_cost_center(db, "Jugend")
    db.commit()
    r = book(client, t, {"account_0": str(acc(db, 3000)), "amount_0": "60,00",
                         "account_1": str(acc(db, 3100)), "amount_1": "40,00", "cc_1": str(cc),
                         "remember": "on", "action": "save"})
    assert r.status_code == 303
    assert counters(db, t) == sorted([acc(db, 3000), acc(db, 3100)])
    assert db.execute("select count(*) from remembered_booking").fetchone()[0] == 0


def test_book_wrong_sum_shows_error_and_keeps_input(client, db):
    t = tx(db, 10000)
    r = book(client, t, {"account_0": str(acc(db, 3000)), "amount_0": "60,00",
                         "account_1": str(acc(db, 3100)), "amount_1": "30,00", "action": "save"})
    assert r.status_code == 422
    assert "10,00 €" in _text(r.text) and 'value="60,00"' in r.text
    assert valid(db, t) is None


def test_book_more_rows_saves_nothing(client, db):
    t = tx(db, 10000)
    r = book(client, t, {"account_0": str(acc(db, 3000)), "amount_0": "60,00",
                         "account_1": "", "amount_1": "", "account_2": "", "amount_2": "",
                         "action": "more"})
    assert r.status_code == 200 and 'name="account_5"' in r.text
    assert valid(db, t) is None


def test_double_submit_one_posting(client, db):
    t = tx(db, 1700)
    data = {"account_0": str(acc(db, 3100)), "action": "save"}
    assert book(client, t, data).status_code == 303
    assert book(client, t, data).status_code == 303
    assert db.execute("select count(*) from posting").fetchone()[0] == 1


def test_change_is_storno_and_new(client, db):
    t = tx(db, 1700)
    book(client, t, {"account_0": str(acc(db, 3100)), "action": "save"})
    book(client, t, {"account_0": str(acc(db, 3900)), "action": "save"})
    assert db.execute("select count(*) from posting").fetchone()[0] == 3
    assert counters(db, t) == [acc(db, 3900)]
    page = _text(client.get(f"/transactions/{t}/book").text)
    assert "storniert" in page.lower()


def test_unbook(client, db):
    t = tx(db, 1700)
    book(client, t, {"account_0": str(acc(db, 3100)), "action": "save"})
    r = client.post(f"/transactions/{t}/unbook", data={"next": "/transactions?year=all",
                                                   "state": state(db, t)})
    assert r.status_code == 303 and valid(db, t) is None


def test_save_and_next_goes_to_next_new_in_filter(client, db):
    newest = tx(db, 1700, day=f"{YEAR}-03-03", purpose="A")
    middle = tx(db, 1700, day=f"{YEAR}-03-02", purpose="B", iban="XX00FAKEOTHER0000000002")
    oldest = tx(db, -500, day=f"{YEAR}-03-01", purpose="C", iban="XX00FAKEOTHER0000000003")
    lst = "/transactions?year=all&status=neu&kind=in"
    r = book(client, newest, {"account_0": str(acc(db, 3100)), "action": "next"}, nxt=lst)
    assert r.status_code == 303
    loc = r.headers["location"]
    assert loc.startswith(f"/transactions/{middle}/book?next=") and quote(lst, safe="") in loc
    r = book(client, middle, {"account_0": str(acc(db, 3100)), "action": "next"}, nxt=lst)
    assert r.headers["location"].startswith("/transactions?year=all&status=neu&kind=in")
    assert "note=" in r.headers["location"]
    assert valid(db, oldest) is None


def test_save_remembers_and_books_other_new_of_same_payer(client, db):
    t1, t2 = tx(db, 1700), tx(db, 2500)
    r = book(client, t1, {"account_0": str(acc(db, 3100)), "remember": "on", "action": "save"})
    assert "note=booked_more" in r.headers["location"]
    assert counters(db, t2) == [acc(db, 3100)]


def test_member_assigned_with_booking(client, db):
    m = create_member(db, "Anna Muster", "Aktiv", date(YEAR - 1, 1, 1))
    t = tx(db, 1700)
    r = book(client, t, {"account_0": str(acc(db, 3000)), "member_shown": "1",
                         "member_id": str(m), "remember": "on", "action": "save"})
    assert r.status_code == 303
    row = db.execute('select member_id from "transaction" where id=?', (t,)).fetchone()
    assert row[0] == m
    assert db.execute("select member_id from member_iban where iban=?",
                      (PAYER,)).fetchone()[0] == m


def test_locked_tx_shows_reason_without_form(client, db):
    t = tx(db, 1700)
    db.execute("update period set status='closed', closed_at='2027-01-02T00:00:00'")
    db.commit()
    r = client.get(f"/transactions/{t}/book")
    assert r.status_code == 200
    assert "abgeschlossen" in _text(r.text) and 'name="account_0"' not in r.text
    r = book(client, t, {"account_0": str(acc(db, 3100)), "action": "save"})
    assert r.status_code == 422 and "abgeschlossen" in _text(r.text)
    assert valid(db, t) is None


def test_unknown_tx_404(client):
    assert client.get("/transactions/999/book").status_code == 404
    assert client.post("/transactions/999/book", data={"action": "save"}).status_code == 404


def test_foreign_origin_403(client, db):
    t = tx(db, 1700)
    r = client.post(f"/transactions/{t}/book", data={"account_0": "1", "action": "save"},
                    headers={"origin": "https://evil.example"})
    assert r.status_code == 403 and valid(db, t) is None


def test_unsafe_next_falls_back(client, db):
    t = tx(db, 1700)
    r = book(client, t, {"account_0": str(acc(db, 3100)), "action": "save"},
             nxt="https://evil.example/")
    assert r.headers["location"].startswith("/transactions")


def test_unmatched_links_to_booking_without_category_word(client, db):
    t = tx(db, 1700)
    r = client.get("/unmatched")
    assert f"/transactions/{t}/book?next=" in r.text and "Kategorie" not in r.text


@pytest.mark.parametrize("path", ["/", "/transactions?year=all", "/unmatched", "/accounts",
                                  "/balances", "/categories", "/reports", "/zuordnungen",
                                  "/cost-centers", "/import", "/periods"])
def test_no_category_word_outside_wiki(client, db, path):
    """Das Wort Kategorie verschwindet aus der Oberfläche (#83); das Wiki zählt nicht."""
    t = tx(db, 1700)
    ledger.book_tx(db, t, [ledger.Part(acc(db, 3100), 1700)], source="manual")
    db.commit()
    r = client.get(path)
    assert r.status_code == 200
    text = re.sub(r'href="/wiki/[^"]*"', "", r.text)
    assert "Kategorie" not in text and "kategorisiert" not in text
