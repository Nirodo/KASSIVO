"""Gemerktes Gegenkonto und Kostenstelle je Absender und Richtung (#83, Plan E3).
Nur erfundene Daten."""
import sqlite3

import pytest

from kassivo import db, ledger, remember
from kassivo.db import connect, schema_version
from tests.test_ledger_booking import acc, valid_count

IBAN_BANK = "DE00000000000000000000"
PAYER = "XX00FAKEPAYER00000000001"


def tx(c, amount=1700, day="2026-03-01", iban=PAYER, name="Erika Muster"):
    c.execute("insert or ignore into account(iban) values(?)", (IBAN_BANK,))
    aid = c.execute("select id from account where iban=?", (IBAN_BANK,)).fetchone()[0]
    n = c.execute('select count(*) from "transaction"').fetchone()[0]
    return c.execute(
        'insert into "transaction"(account_id, booking_date, amount_cents, dedupe_key, cp_name,'
        " cp_iban, purpose) values(?,?,?,?,?,?,?)",
        (aid, day, amount, f"k{n}", name, iban, "Zweck")).lastrowid


def entries(c):
    return [(r["direction"], r["key_kind"], r["key"], r["account_id"], r["cost_center_id"])
            for r in c.execute("select * from remembered_booking order by id")]


# --- Schema 6 ----------------------------------------------------------------------

def test_fresh_db_has_table(ledger_conn):
    assert schema_version(ledger_conn) == db.SCHEMA_VERSION == 6
    assert entries(ledger_conn) == []


def test_migration_6_keeps_member_iban(tmp_path):
    p = tmp_path / "k.db"
    c = connect(p, migrations={k: v for k, v in db.MIGRATIONS.items() if k <= 5})
    c.execute("insert into member(name) values('M')")
    c.execute("insert into member_iban(iban, member_id) values(?, 1)", (PAYER,))
    c.execute("insert into member_iban(iban, member_id) values('XX00FAKE2', null)")
    c.commit()
    before = c.execute("select rowid, iban, member_id from member_iban order by rowid").fetchall()
    c.close()
    c = connect(p)
    assert schema_version(c) == 6
    after = c.execute("select rowid, iban, member_id from member_iban order by rowid").fetchall()
    assert [tuple(r) for r in after] == [tuple(r) for r in before]
    assert entries(c) == []
    c.close()


def test_db_checks(ledger_conn):
    c = ledger_conn
    spenden = acc(c, 3100)
    for bad in [("x", "iban", "K", spenden), ("in", "bic", "K", spenden),
                ("in", "iban", "", spenden), ("in", "iban", "K", 99999)]:
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("insert into remembered_booking(direction, key_kind, key, account_id)"
                      " values(?,?,?,?)", bad)
    c.execute("insert into remembered_booking(direction, key_kind, key, account_id)"
              " values('in','iban','K',?)", (spenden,))
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("insert into remembered_booking(direction, key_kind, key, account_id)"
                  " values('in','iban','K',?)", (spenden,))


def test_delete_account_cascades_and_cost_center_set_null(ledger_conn):
    c = ledger_conn
    other = ledger.create_account(c, "Feste", "income")
    cc = ledger.create_cost_center(c, "Sommerfest")
    remember.learn(c, tx(c), other, cc)
    ledger.delete_cost_center(c, cc)
    assert entries(c)[0][4] is None
    ledger.delete_account(c, other)
    assert entries(c) == []


# --- Schlüssel -----------------------------------------------------------------------

def test_key_prefers_iban():
    assert remember.key_of(" xx00 fakepayer 00000000001 ", "Egal") == ("iban", PAYER, None)


def test_key_name_without_iban_normalized():
    assert remember.key_of(None, "  Erika   MUSTER ") == ("name", "erika muster", "Erika MUSTER")
    assert remember.key_of("", "") is None and remember.key_of(None, None) is None


def test_key_name_too_long_is_cut():
    kind, key, label = remember.key_of(None, "A" * 300)
    assert kind == "name" and len(key) == 200 and len(label) == 200


# --- Lernen --------------------------------------------------------------------------

def test_learn_last_decision_wins(ledger_conn):
    c = ledger_conn
    t = tx(c)
    remember.learn(c, t, acc(c, 3100), None)
    remember.learn(c, t, acc(c, 3900), None)
    assert entries(c) == [("in", "iban", PAYER, acc(c, 3900), None)]


def test_learn_separates_direction(ledger_conn):
    c = ledger_conn
    remember.learn(c, tx(c, 1700), acc(c, 3100), None)
    remember.learn(c, tx(c, -500), acc(c, 4900), None)
    assert {e[0] for e in entries(c)} == {"in", "out"}


def test_learn_by_name_without_iban(ledger_conn):
    c = ledger_conn
    remember.learn(c, tx(c, iban=None, name="Kiosk Am Platz"), acc(c, 3900), None)
    assert entries(c) == [("in", "name", "kiosk am platz", acc(c, 3900), None)]


def test_learn_without_key_or_zero_does_nothing(ledger_conn):
    c = ledger_conn
    remember.learn(c, tx(c, iban=None, name=None), acc(c, 3900), None)
    remember.learn(c, tx(c, 0), acc(c, 3900), None)
    assert entries(c) == []


# --- Anwenden ------------------------------------------------------------------------

def test_lookup_matches_name_case_insensitive(ledger_conn):
    c = ledger_conn
    remember.learn(c, tx(c, iban=None, name="Kiosk am Platz"), acc(c, 3900), None)
    t2 = tx(c, iban=None, name="KIOSK  AM PLATZ")
    row = c.execute('select * from "transaction" where id=?', (t2,)).fetchone()
    assert remember.lookup(c, row)["account_id"] == acc(c, 3900)


def test_apply_books_unbooked_only_same_direction(ledger_conn):
    c = ledger_conn
    cc = ledger.create_cost_center(c, "Jugend")
    remember.learn(c, tx(c, 1700), acc(c, 3100), cc)
    new_in, new_out = tx(c, 2000), tx(c, -300)
    booked = tx(c, 900)
    ledger.book_tx(c, booked, [ledger.Part(acc(c, 3900), 900)], source="manual")
    assert remember.apply(c, [new_in, new_out, booked], source="import") == 1
    assert valid_count(c, new_in) == 1 and valid_count(c, new_out) == 0
    assert ledger.counter_accounts(c, [booked])[booked] == [acc(c, 3900)]
    row = c.execute("select cost_center_id from posting_row r join posting p"
                    " on p.id = r.posting_id where p.tx_id=?", (new_in,)).fetchone()
    assert row[0] == cc


def test_apply_skips_hidden_account_and_drops_hidden_cost_center(ledger_conn):
    c = ledger_conn
    cc = ledger.create_cost_center(c, "Jugend")
    other = ledger.create_account(c, "Feste", "income")
    remember.learn(c, tx(c, 1700), other, cc)
    ledger.set_cost_center_hidden(c, cc, True)
    t2 = tx(c, 1700)
    assert remember.apply(c, [t2], source="import") == 1
    row = c.execute("select cost_center_id from posting_row r join posting p"
                    " on p.id = r.posting_id where p.tx_id=?", (t2,)).fetchone()
    assert row[0] is None
    ledger.set_account_hidden(c, other, True)
    t3 = tx(c, 1700)
    assert remember.apply(c, [t3], source="import") == 0


def test_apply_skips_locked(ledger_conn):
    c = ledger_conn
    remember.learn(c, tx(c, 1700, day="2026-08-01"), acc(c, 3100), None)
    c.execute("insert into settings(key, value) values('restart_month', '2026-07')")
    old = tx(c, 1700, day="2026-03-01")
    assert remember.apply(c, [old], source="import") == 0
    assert valid_count(c, old) == 0


# --- Seite: Einträge ändern und vergessen ---------------------------------------------

def test_entries_and_check(ledger_conn):
    c = ledger_conn
    remember.learn(c, tx(c, iban=None, name="Kiosk"), acc(c, 3900), None)
    remember.learn(c, tx(c, -100), acc(c, 4900), None)
    rows = remember.entries(c)
    assert len(rows) == 2
    assert all(len(r["check"]) == 64 for r in rows)
    assert {r["direction"] for r in rows} == {"in", "out"}


def test_update_and_forget_need_check(ledger_conn):
    c = ledger_conn
    remember.learn(c, tx(c), acc(c, 3100), None)
    e = remember.entries(c)[0]
    with pytest.raises(ValueError):
        remember.update(c, e["id"], "0" * 64, acc(c, 3900), None)
    remember.update(c, e["id"], e["check"], acc(c, 3900), None)
    assert entries(c)[0][3] == acc(c, 3900)
    with pytest.raises(ValueError):
        remember.forget(c, e["id"] + 1, e["check"])
    remember.forget(c, e["id"], e["check"])
    assert entries(c) == []
    with pytest.raises(ValueError):
        remember.forget(c, e["id"], e["check"])


def test_update_rejects_unusable_account_and_cost_center(ledger_conn):
    c = ledger_conn
    remember.learn(c, tx(c), acc(c, 3100), None)
    e = remember.entries(c)[0]
    with pytest.raises(ValueError):
        remember.update(c, e["id"], e["check"], acc(c, 1200), None)  # Bank: kein Gegenkonto
    with pytest.raises(ValueError):
        remember.update(c, e["id"], e["check"], acc(c, 3100), 4242)
