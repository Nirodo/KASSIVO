"""Fixrunde #83 (I2, C1 Oberfläche): veraltetes Fenster speichert nichts, Doppelklick bleibt
harmlos, Merken bei Mitgliedern nicht vorausgewählt. Nur erfundene Daten."""
import re
from datetime import date

import pytest

from kassivo import ledger
from kassivo.db import connect
from kassivo.members import create_member
from tests.helpers import make_client
from tests.test_web_verbuchen import acc, state, tx

PAYER = "XX00FAKEPAYER00000000001"
YEAR = date.today().year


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


def post(client, t, seen, account, **extra):
    return client.post(f"/transactions/{t}/book", data={
        "next": "/transactions?year=all", "state": seen, "account_0": str(account),
        "action": "save", **extra})


def test_page_carries_state(client, db):
    t = tx(db, 1700)
    assert f'name="state" value="{state(db, t)}"' in client.get(f"/transactions/{t}/book").text


def test_stale_tab_does_not_overwrite(client, db):
    t = tx(db, 1700)
    old = state(db, t)
    assert post(client, t, old, acc(db, 3100)).status_code == 303   # Tab B
    r = post(client, t, old, acc(db, 3900))                          # Tab A, veraltet
    assert r.status_code == 409
    assert "inzwischen geändert" in _text(r.text) and "nichts gespeichert" in _text(r.text)
    assert ledger.counter_accounts(db, [t])[t] == [acc(db, 3100)]


def test_double_click_is_harmless(client, db):
    t = tx(db, 1700)
    old = state(db, t)
    assert post(client, t, old, acc(db, 3100)).status_code == 303
    assert post(client, t, old, acc(db, 3100)).status_code == 303
    assert db.execute("select count(*) from posting").fetchone()[0] == 1


def test_member_changed_meanwhile_is_stale(client, db):
    m = create_member(db, "Anna Muster", "Aktiv", date(YEAR - 1, 1, 1))
    t = tx(db, 1700)
    old = state(db, t)
    db.execute('update "transaction" set member_id=? where id=?', (m, t))
    db.commit()
    r = post(client, t, old, acc(db, 3000), member_shown="1", member_id="")
    assert r.status_code == 409
    assert db.execute('select member_id from "transaction" where id=?', (t,)).fetchone()[0] == m


def test_missing_state_is_stale(client, db):
    t = tx(db, 1700)
    r = client.post(f"/transactions/{t}/book",
                    data={"account_0": str(acc(db, 3100)), "action": "save"})
    assert r.status_code == 409 and ledger.valid_posting_id(db, t) is None


def test_unbook_stale_and_double_click(client, db):
    t = tx(db, 1700)
    post(client, t, state(db, t), acc(db, 3100))
    old = state(db, t)
    post(client, t, old, acc(db, 3900))  # anderes Fenster ändert die Buchung
    r = client.post(f"/transactions/{t}/unbook", data={"state": old})
    assert r.status_code == 409 and ledger.valid_posting_id(db, t) is not None
    now = state(db, t)
    assert client.post(f"/transactions/{t}/unbook", data={"state": now}).status_code == 303
    assert client.post(f"/transactions/{t}/unbook", data={"state": now}).status_code == 303
    assert ledger.valid_posting_id(db, t) is None


def test_remember_not_preselected_for_member_payer(client, db):
    create_member(db, "Anna Muster", "Aktiv", date(YEAR - 1, 1, 1), iban=PAYER)
    db.commit()
    t = tx(db, 5000, iban=PAYER)
    page = client.get(f"/transactions/{t}/book").text
    assert re.search(r'name="remember" value="on">', page)
    assert "gehört zu einem Mitglied" in _text(page)
    other = tx(db, 900, iban="XX00FAKESTRANGER0000002", name="Fremd")
    assert 'name="remember" value="on" checked' in client.get(f"/transactions/{other}/book").text


def test_server_refuses_to_remember_donation_of_member(client, db):
    m = create_member(db, "Anna Muster", "Aktiv", date(YEAR - 1, 1, 1), iban=PAYER)
    db.commit()
    t = tx(db, 5000, iban=PAYER)
    r = post(client, t, state(db, t), acc(db, 3100), remember="on", member_shown="1",
             member_id=str(m))
    assert r.status_code == 303 and "note=booked_member" in r.headers["location"]
    assert db.execute("select count(*) from remembered_booking").fetchone()[0] == 0
    assert "Nicht gemerkt" in _text(client.get(r.headers["location"]).text)


def test_early_error_keeps_stale_state(client, db):
    """Re-Review N2: Nach einem frühen 422 darf das Formular keinen frischen Stand bekommen."""
    t = tx(db, 1700)
    old = state(db, t)
    assert post(client, t, old, acc(db, 3100)).status_code == 303
    r = post(client, t, old, acc(db, 3900), member_shown="1", member_id="abc")
    assert r.status_code == 422
    assert f'name="state" value="{old}"' in r.text
