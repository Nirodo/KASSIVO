"""Seite Buchungsperioden /periods und Filter period= auf /transactions (Task 7, E10, E15).
Nur erfundene Daten, frische Datenbank je Test."""
import re
from datetime import date

import pytest

from kassivo import db as kdb
from kassivo import ledger, periods
from kassivo.db import connect
from tests.helpers import make_client

YEAR = date.today().year  # Seed legt "Jahr <heute>" an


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


def _pid(db, name):
    return next(r["id"] for r in periods.list_periods(db) if r["name"] == name)


def _create(client, name, start, end):
    return client.post("/periods", data={"name": name, "start": start, "end": end})


def _row(html, pid):
    m = re.search(rf'<li id="periode-{pid}".*?</li>', html, re.S)
    assert m, pid
    return m[0]


# --- Anzeige -------------------------------------------------------------------------

def test_start_lists_calendar_year_active_and_hint(client, db):
    r = client.get("/periods")
    assert r.status_code == 200
    row = _text(_row(r.text, _pid(db, f"Jahr {YEAR}")))
    assert f"Jahr {YEAR}" in row and f"01.01.{YEAR}" in row and f"31.12.{YEAR}" in row
    assert "offen" in row and "aktiv" in row and "0 Buchungen" in row
    assert "Abschließen kommt mit einer späteren Version." in row
    # Vorschlag: nächstes Kalenderjahr
    assert f'value="Jahr {YEAR + 1}"' in r.text
    assert f'value="{YEAR + 1}-01-01"' in r.text and f'value="{YEAR + 1}-12-31"' in r.text


def test_suggestion_for_club_year(client, db):
    assert _create(client, f"{YEAR + 1}/{(YEAR + 2) % 100:02d}", f"01.07.{YEAR + 1}",
                   f"30.06.{YEAR + 2}").status_code == 303
    t = client.get("/periods").text
    assert f'value="{YEAR + 2}/{(YEAR + 3) % 100:02d}"' in t
    assert f'value="{YEAR + 2}-07-01"' in t and f'value="{YEAR + 3}-06-30"' in t


def test_header_shows_active_period_in_accounting_area(client):
    t = client.get("/transactions").text
    assert re.search(rf'Periode: <a href="/periods">Jahr {YEAR}</a>', t)
    assert "Periode:" not in client.get("/members").text


# --- Anlegen, ändern, löschen --------------------------------------------------------

def test_create_overlap_and_order_errors(client, db):
    r = _create(client, "Vereinsjahr", f"01.07.{YEAR}", f"30.06.{YEAR + 1}")
    assert r.status_code == 422 and "überschneiden" in r.text
    assert 'value="Vereinsjahr"' in r.text  # Eingaben bleiben stehen
    r = _create(client, "Rückwärts", f"{YEAR + 2}-12-31", f"{YEAR + 2}-01-01")
    assert r.status_code == 422 and "Das Ende liegt vor dem Start." in r.text
    r = _create(client, "Kaputt", "31.02.2030", "2030-12-31")
    assert r.status_code == 422 and "Datum" in r.text
    assert len(periods.list_periods(db)) == 1


def test_create_german_and_iso_dates(client, db):
    r = _create(client, f"Jahr {YEAR + 1}", f"01.01.{YEAR + 1}", f"{YEAR + 1}-12-31")
    assert r.status_code == 303 and r.headers["location"] == "/periods?ok=created"
    p = next(p for p in periods.list_periods(db) if p["name"] == f"Jahr {YEAR + 1}")
    assert (p["start_date"], p["end_date"]) == (f"{YEAR + 1}-01-01", f"{YEAR + 1}-12-31")
    assert "Periode angelegt." in client.get("/periods?ok=created").text


def test_update_bounds_with_postings_outside_422(client, db):
    pid = _pid(db, f"Jahr {YEAR}")
    ledger.set_opening(db, ledger.list_accounts(db)[0]["id"], 100, f"{YEAR}-03-01")
    db.commit()
    r = client.post(f"/periods/{pid}", data={"name": f"Jahr {YEAR}", "start": f"{YEAR}-06-01",
                                             "end": f"{YEAR}-12-31"})
    assert r.status_code == 422 and "außerhalb der neuen Grenzen" in r.text
    r = client.post(f"/periods/{pid}", data={"name": "Geschäftsjahr", "start": f"{YEAR}-01-01",
                                             "end": f"{YEAR}-12-31"})
    assert r.status_code == 303
    assert _pid(db, "Geschäftsjahr") == pid


def test_delete_rules(client, db):
    pid = _pid(db, f"Jahr {YEAR}")
    ledger.set_opening(db, ledger.list_accounts(db)[0]["id"], 100, f"{YEAR}-03-01")
    db.commit()
    assert client.post(f"/periods/{pid}/delete", data={"confirm": "yes"}).status_code == 422
    assert _create(client, "Leer", f"{YEAR + 5}-01-01", f"{YEAR + 5}-12-31").status_code == 303
    empty = _pid(db, "Leer")
    r = client.post(f"/periods/{empty}/delete")
    assert r.status_code == 422 and "bestätigen" in r.text
    assert client.post(f"/periods/{empty}/delete", data={"confirm": "yes"}).status_code == 303
    assert [p["name"] for p in periods.list_periods(db)] == [f"Jahr {YEAR}"]


def test_stale_id_404(client):
    for url, data in ((f"/periods/999", {"name": "X", "start": "2030-01-01", "end": "2030-12-31"}),
                      ("/periods/999/delete", {"confirm": "yes"}),
                      ("/periods/active", {"period_id": "999"})):
        r = client.post(url, data=data)
        assert r.status_code == 404 and "Die Periode gibt es nicht (mehr)." in r.text


def test_foreign_origin_403(client):
    r = client.post("/periods", data={"name": "X", "start": "2030-01-01", "end": "2030-12-31"},
                    headers={"Origin": "http://evil.example"})
    assert r.status_code == 403


# --- Aktive Periode ------------------------------------------------------------------

def test_set_active_saved_and_shown(client, db):
    _create(client, f"Jahr {YEAR + 1}", f"{YEAR + 1}-01-01", f"{YEAR + 1}-12-31")
    nxt = _pid(db, f"Jahr {YEAR + 1}")
    r = client.post("/periods/active", data={"period_id": str(nxt), "next": "/accounts"})
    assert r.status_code == 303 and r.headers["location"] == "/accounts"
    assert kdb.get_setting(db, periods.ACTIVE_KEY) == str(nxt)
    assert f'Periode: <a href="/periods">Jahr {YEAR + 1}</a>' in client.get("/accounts").text
    assert "aktiv" in _text(_row(client.get("/periods").text, nxt))
    r = client.post("/periods/active", data={"period_id": str(nxt), "next": "https://evil.example/"})
    assert r.headers["location"] == "/periods"
    r = client.post("/periods/active", data={"period_id": "abc"})
    assert r.status_code == 422


def test_deleted_active_falls_back_to_today(client, db):
    _create(client, f"Jahr {YEAR + 1}", f"{YEAR + 1}-01-01", f"{YEAR + 1}-12-31")
    nxt = _pid(db, f"Jahr {YEAR + 1}")
    client.post("/periods/active", data={"period_id": str(nxt)})
    assert client.post(f"/periods/{nxt}/delete", data={"confirm": "yes"}).status_code == 303
    assert kdb.get_setting(db, periods.ACTIVE_KEY) is None
    assert f'Periode: <a href="/periods">Jahr {YEAR}</a>' in client.get("/transactions").text


# --- Filter auf /transactions --------------------------------------------------------

def _tx(db, day, purpose):
    db.execute("insert or ignore into account(id, iban) values(1, 'XX00FAKE0000000001')")
    db.execute('insert into "transaction"(account_id, booking_date, amount_cents, purpose,'
               " dedupe_key) values(1,?,?,?,?)", (day, 1000, purpose, purpose))
    db.commit()


def test_transactions_period_filter(client, db):
    _create(client, "Vereinsjahr", f"{YEAR + 1}-01-01", f"{YEAR + 1}-06-30")
    for day, purpose in ((f"{YEAR - 1}-12-31", "ZweckVorher"), (f"{YEAR + 1}-01-01", "ZweckErster"),
                         (f"{YEAR + 1}-06-30", "ZweckLetzter"), (f"{YEAR + 1}-07-01", "ZweckDanach")):
        _tx(db, day, purpose)
    pid = _pid(db, "Vereinsjahr")
    t = client.get(f"/transactions?period={pid}").text
    assert "ZweckErster" in t and "ZweckLetzter" in t
    assert "ZweckVorher" not in t and "ZweckDanach" not in t
    assert "Vereinsjahr" in _text(t)
    assert f'<option value="{pid}" selected>' in t  # bleibt beim nächsten Filtern erhalten
    # ohne Filter: aktive Periode (hier das laufende Jahr, #83)
    t = client.get("/transactions").text
    assert "ZweckErster" not in t and "ZweckVorher" not in t
    for bad in ("abc", "999", "0"):
        assert client.get(f"/transactions?period={bad}").status_code == 422
