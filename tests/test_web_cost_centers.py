"""Kleinste Kostenstellen-Verwaltung (#83, Plan E9). Nur erfundene Daten."""
import pytest

from kassivo import ledger
from kassivo.db import connect
from tests.helpers import make_client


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


def names(db):
    return [(r["name"], r["hidden"]) for r in db.execute(
        "select name, hidden from cost_center order by id")]


def test_empty_page(client):
    r = client.get("/cost-centers")
    assert r.status_code == 200 and "Noch keine Kostenstellen" in r.text


def test_create_rename_hide_show_delete(client, db):
    r = client.post("/cost-centers", data={"name": "  Sommerfest "})
    assert r.status_code == 303
    assert names(db) == [("Sommerfest", 0)]
    cc = db.execute("select id from cost_center").fetchone()[0]
    assert client.post(f"/cost-centers/{cc}", data={"name": "Jugend"}).status_code == 303
    assert client.post(f"/cost-centers/{cc}/hide").status_code == 303
    assert names(db) == [("Jugend", 1)]
    assert client.post(f"/cost-centers/{cc}/show").status_code == 303
    assert client.post(f"/cost-centers/{cc}/delete").status_code == 303
    assert names(db) == []


def test_duplicate_and_empty_name_rejected(client, db):
    client.post("/cost-centers", data={"name": "Jugend"})
    r = client.post("/cost-centers", data={"name": "jugend"})
    assert r.status_code == 422 and "gibt es schon" in r.text
    assert client.post("/cost-centers", data={"name": "  "}).status_code == 422
    assert names(db) == [("Jugend", 0)]


def test_used_cost_center_not_deletable(client, db):
    cc = ledger.create_cost_center(db, "Jugend")
    db.execute("insert or ignore into account(id, iban) values(1, 'XX00FAKEOWN0000000001')")
    t = db.execute('insert into "transaction"(account_id, booking_date, amount_cents,'
                   " dedupe_key) values(1, date('now'), 500, 'k1')").lastrowid
    spenden = db.execute("select id from ledger_account where number=3100").fetchone()[0]
    ledger.book_tx(db, t, [ledger.Part(spenden, 500, cc)], source="manual")
    db.commit()
    r = client.post(f"/cost-centers/{cc}/delete")
    assert r.status_code == 422 and "ausblenden" in r.text
    assert names(db) == [("Jugend", 0)]


def test_unknown_id_404(client):
    assert client.post("/cost-centers/999/hide").status_code == 404


def test_foreign_origin_403(client, db):
    r = client.post("/cost-centers", data={"name": "X"}, headers={"origin": "https://evil.example"})
    assert r.status_code == 403 and names(db) == []


def test_nav_has_cost_centers(client):
    assert 'href="/cost-centers"' in client.get("/accounts").text
