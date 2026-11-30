"""Gemerkte Zuordnungen: Abschnitt Konto und Kostenstelle (#83). Nur erfundene Daten."""
import re

import pytest

from kassivo import ledger, remember
from kassivo.db import connect
from tests.helpers import make_client

FULL = "XX00FAKEPAYER00000000001"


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


def entry(db, direction, kind, key, account, label=None):
    db.execute("insert into remembered_booking(direction, key_kind, key, label, account_id)"
               " values(?,?,?,?,?)", (direction, kind, key, label, account))
    db.commit()
    return remember.entries(db)


def stored(db):
    return [(r["account_id"], r["cost_center_id"]) for r in
            db.execute("select * from remembered_booking order by id")]


def test_lists_masked_with_direction_and_account(client, db):
    entry(db, "in", "iban", FULL, acc(db, 3100))
    entry(db, "out", "name", "kiosk am platz", acc(db, 4900), "Kiosk am Platz")
    r = client.get("/zuordnungen")
    assert r.status_code == 200 and FULL not in r.text
    t = _text(r.text)
    assert "Konto und Kostenstelle" in t and "Eingang" in t and "Ausgang" in t
    assert "Kiosk am Platz" in t and FULL[-4:] in t
    assert "Kategorie" not in r.text


def test_change_account_and_cost_center(client, db):
    e = entry(db, "in", "iban", FULL, acc(db, 3100))[0]
    cc = ledger.create_cost_center(db, "Jugend")
    db.commit()
    r = client.post(f"/zuordnungen/konto/{e['id']}",
                    data={"check": e["check"], "account_id": str(acc(db, 3900)), "cc_id": str(cc)})
    assert r.status_code == 303
    assert stored(db) == [(acc(db, 3900), cc)]


def test_change_rejects_bank_account(client, db):
    e = entry(db, "in", "iban", FULL, acc(db, 3100))[0]
    r = client.post(f"/zuordnungen/konto/{e['id']}",
                    data={"check": e["check"], "account_id": str(acc(db, 1200)), "cc_id": ""})
    assert r.status_code == 422 and stored(db) == [(acc(db, 3100), None)]


def test_forget(client, db):
    e = entry(db, "in", "iban", FULL, acc(db, 3100))[0]
    r = client.post(f"/zuordnungen/konto/{e['id']}/forget", data={"check": e["check"]})
    assert r.status_code == 303 and stored(db) == []
    r = client.post(f"/zuordnungen/konto/{e['id']}/forget", data={"check": e["check"]})
    assert r.status_code == 404 and "gibt es nicht mehr" in _text(r.text)


def test_wrong_check_404(client, db):
    e = entry(db, "in", "iban", FULL, acc(db, 3100))[0]
    r = client.post(f"/zuordnungen/konto/{e['id']}",
                    data={"check": "0" * 64, "account_id": str(acc(db, 3900))})
    assert r.status_code == 404 and stored(db) == [(acc(db, 3100), None)]


def test_foreign_origin_403(client, db):
    e = entry(db, "in", "iban", FULL, acc(db, 3100))[0]
    r = client.post(f"/zuordnungen/konto/{e['id']}/forget", data={"check": e["check"]},
                    headers={"origin": "https://evil.example"})
    assert r.status_code == 403 and len(stored(db)) == 1
