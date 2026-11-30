"""Fix-Runde nach Review des Buchhaltungskerns (#57). Nur erfundene Daten."""
import sqlite3

import pytest

from kassivo import db, ledger, reports, restore
from kassivo.ledger import LedgerError, Part

IBAN1 = "DE00000000000000000000"
IBAN2 = "DE11111111111111111111"


def acc(c, number):
    return c.execute("select id from ledger_account where number=?", (number,)).fetchone()[0]


def role(c, name):
    return c.execute("select id from ledger_account where role=?", (name,)).fetchone()[0]


def bank(c, iban=IBAN1):
    c.execute("insert or ignore into account(iban) values(?)", (iban,))
    aid = c.execute("select id from account where iban=?", (iban,)).fetchone()[0]
    return aid, ledger.bank_ledger_account(c, aid)


def bank_tx(c, amount=1700, day="2026-03-01", iban=IBAN1):
    aid, _ = bank(c, iban)
    n = c.execute('select count(*) from "transaction"').fetchone()[0]
    return c.execute(
        'insert into "transaction"(account_id, booking_date, amount_cents, dedupe_key)'
        " values(?,?,?,?)", (aid, day, amount, f"k{n}")).lastrowid


def drop(c, *triggers):
    for t in triggers:
        c.execute(f"drop trigger if exists {t}")


def raw_posting(c, rows, *, source="manual", opening=None, day="2026-03-01"):
    pid = c.execute("insert into posting(booking_date, source, opening_account_id, created_at)"
                    " values(?,?,?,'2026-03-01T00:00:00')", (day, source, opening)).lastrowid
    for d, cr, ct, cc in rows:
        c.execute("insert into posting_row(posting_id, debit_account_id, credit_account_id,"
                  " cents, cost_center_id) values(?,?,?,?,?)", (pid, d, cr, ct, cc))
    return pid


def has(found, *words):
    return any(all(w in f for w in words) for f in found)


# --- M1: ledger.check -------------------------------------------------------------

def test_check_clean_with_openings_and_closed_period(ledger_conn):
    c = ledger_conn
    tx = bank_tx(c)
    ledger.book_tx(c, tx, [Part(acc(c, 3000), 1700)], source="manual")
    debt = ledger.create_account(c, "Darlehen", "liability")
    ledger.set_opening(c, acc(c, 1000), 5000, "2026-01-01")
    ledger.set_opening(c, acc(c, 1200), -300, "2026-01-01")
    ledger.set_opening(c, debt, 800, "2026-01-01")
    c.execute("update period set status='closed', closed_at='2026-12-31T00:00:00'")
    assert ledger.check(c) == []


def test_check_overlapping_periods(ledger_conn):
    c = ledger_conn
    drop(c, "period_no_overlap")
    c.execute("insert into period(name, start_date, end_date)"
              " values('X', '2026-06-01', '2027-01-31')")
    assert has(ledger.check(c), "überschneiden")


def test_check_role_missing(ledger_conn):
    c = ledger_conn
    drop(c, "ledger_account_role_fixed")
    c.execute("update ledger_account set role=null where role='fees'")
    assert has(ledger.check(c), "fees", "fehlt")


def test_check_role_hidden(ledger_conn):
    c = ledger_conn
    c.execute("pragma ignore_check_constraints = ON")
    c.execute("update ledger_account set hidden=1 where role='equity'")
    assert has(ledger.check(c), "equity", "ausgeblendet")


def test_check_role_wrong_kind(ledger_conn):
    c = ledger_conn
    drop(c, "ledger_account_role_fixed")
    c.execute("update ledger_account set role=null where role='equity'")
    c.execute("update ledger_account set role='equity' where number=1000")
    assert has(ledger.check(c), "equity", "Kontoart")


def test_check_bank_asset_hidden(ledger_conn):
    c = ledger_conn
    _, la = bank(c, IBAN2)  # zweites Konto: ohne Rolle
    _, la2 = bank(c, "DE22222222222222222222")
    c.execute("pragma ignore_check_constraints = ON")
    c.execute("update ledger_account set hidden=1 where id=?", (la2,))
    assert has(ledger.check(c), "ausgeblendet")


def test_check_rule_target_kind(ledger_conn):
    c = ledger_conn
    drop(c, "posting_rule_target")
    c.execute("insert into posting_rule(account_id, field, contains) values(?, 'purpose', 'x')",
              (acc(c, 1000),))
    assert has(ledger.check(c), "Regel")


def test_check_group_kind(ledger_conn):
    c = ledger_conn
    drop(c, "ledger_account_group_kind_upd")
    g = c.execute("select id from account_group where kind='income'").fetchone()[0]
    c.execute("update ledger_account set group_id=? where number=1000", (g,))
    assert has(ledger.check(c), "Kontogruppe")


def test_check_opening_not_against_equity(ledger_conn):
    c = ledger_conn
    raw_posting(c, [(acc(c, 1000), acc(c, 1200), 500, None)], source="opening",
                opening=acc(c, 1000))
    assert has(ledger.check(c), "Eröffnungsbestand")


def test_check_opening_must_touch_own_account(ledger_conn):
    c = ledger_conn
    raw_posting(c, [(acc(c, 1200), role(c, "equity"), 500, None)], source="opening",
                opening=acc(c, 1000))
    assert has(ledger.check(c), "Eröffnungsbestand")


def test_check_opening_on_income_account(ledger_conn):
    c = ledger_conn
    raw_posting(c, [(role(c, "equity"), acc(c, 3100), 500, None)], source="opening",
                opening=acc(c, 3100))
    assert has(ledger.check(c), "Eröffnungsbestand")


def test_check_cost_center_on_balance_rows(ledger_conn):
    c = ledger_conn
    cc = ledger.create_cost_center(c, "Jugend")
    drop(c, "posting_row_cost_center")
    raw_posting(c, [(acc(c, 1000), acc(c, 1200), 500, cc)])
    assert has(ledger.check(c), "Kostenstelle")


def test_strict_check_rejects_finding(ledger_conn):
    c = ledger_conn
    raw_posting(c, [(acc(c, 1000), acc(c, 1200), 500, None)], source="opening",
                opening=acc(c, 1000))
    c.commit()
    c.row_factory = None  # wie restore._open
    with pytest.raises(restore.RestoreError) as e:
        restore._strict_check(c)
    assert str(e.value) == restore.E_LEDGER


# --- M2: recursive_triggers ----------------------------------------------------------

def test_recursive_triggers_on(ledger_conn, tmp_path):
    assert ledger_conn.execute("pragma recursive_triggers").fetchone()[0] == 1
    raw = sqlite3.connect(":memory:")
    restore.harden(raw)
    assert raw.execute("pragma recursive_triggers").fetchone()[0] == 1
    raw.close()


def test_insert_or_replace_posting_blocked(ledger_conn):
    c = ledger_conn
    pid = ledger.post(c, "2026-03-01", [(acc(c, 1000), acc(c, 3100), 500, None)],
                      source="manual")
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("insert or replace into posting(id, booking_date, source, created_at)"
                  " values(?, '2026-03-02', 'manual', 'x')", (pid,))
    row = c.execute("select id from posting_row where posting_id=?", (pid,)).fetchone()[0]
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("insert or replace into posting_row(id, posting_id, debit_account_id,"
                  " credit_account_id, cents) values(?,?,?,?,1)",
                  (row, pid, acc(c, 1000), acc(c, 3100)))
    assert c.execute("select cents from posting_row where id=?", (row,)).fetchone()[0] == 500


def test_insert_or_replace_booked_tx_blocked(ledger_conn):
    c = ledger_conn
    tx = bank_tx(c)
    ledger.book_tx(c, tx, [Part(acc(c, 3000), 1700)], source="manual")
    aid = c.execute('select account_id from "transaction" where id=?', (tx,)).fetchone()[0]
    with pytest.raises(sqlite3.IntegrityError):
        c.execute('insert or replace into "transaction"(id, account_id, booking_date,'
                  " amount_cents, dedupe_key) values(?,?,'2026-03-01',9999,'k0')", (tx, aid))
    assert c.execute('select amount_cents from "transaction" where id=?',
                     (tx,)).fetchone()[0] == 1700


# --- M3: Schutz im Schema ------------------------------------------------------------

def test_booked_tx_amount_and_account_fixed(ledger_conn):
    c = ledger_conn
    tx = bank_tx(c)
    other, _ = bank(c, IBAN2)
    ledger.book_tx(c, tx, [Part(acc(c, 3000), 1700)], source="manual")
    for sql, arg in (('update "transaction" set amount_cents=1 where id=?', (tx,)),
                     ('update "transaction" set account_id=? where id=?', (other, tx))):
        with pytest.raises(sqlite3.IntegrityError):
            c.execute(sql, arg)
    c.execute('update "transaction" set purpose=? where id=?', ("neu", tx))  # Rest frei


def test_unbooked_tx_amount_changeable(ledger_conn):
    c = ledger_conn
    tx = bank_tx(c)
    c.execute('update "transaction" set amount_cents=-5 where id=?', (tx,))


def test_reversed_tx_amount_still_fixed(ledger_conn):
    c = ledger_conn
    tx = bank_tx(c)
    ledger.book_tx(c, tx, [Part(acc(c, 3000), 1700)], source="manual")
    ledger.unbook_tx(c, tx, source="manual")
    with pytest.raises(sqlite3.IntegrityError):
        c.execute('update "transaction" set amount_cents=1 where id=?', (tx,))


def test_bank_asset_not_hideable_in_schema(ledger_conn):
    c = ledger_conn
    _, la = bank(c)
    _, la2 = bank(c, IBAN2)
    for a in (la, la2):
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("update ledger_account set hidden=1 where id=?", (a,))
    c.execute("update ledger_account set hidden=1 where number=1000")  # Barkasse
    c.execute("update ledger_account set name='Kasse' where id=?", (la,))  # Umbenennen


def test_role_fixed_in_schema(ledger_conn):
    c = ledger_conn
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("update ledger_account set role=null where role='fees'")
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("update ledger_account set role='bank_default' where role='fees'")
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("update ledger_account set role='fees' where number=3100")
    c.execute("update ledger_account set name='Mitgliedsbeiträge' where role='fees'")


def test_reference_schema_matches_fresh_db(ledger_conn):
    objects, _ = restore._reference()
    assert {n for t, n, _, _ in objects if t == "trigger"} >= {
        "transaction_booked_fixed", "transaction_booked_keep", "ledger_account_role_fixed"}


# --- M4: lange Kategorienamen ----------------------------------------------------------

def test_new_account_4_cuts_base_before_suffix(ledger_conn):
    c = ledger_conn
    groups = {"income": c.execute("select id from account_group where kind='income'")
              .fetchone()[0]}
    long = "A" * 89 + " " + "B" * 20
    first = db._new_account_4(c, long, "income", groups)
    second = db._new_account_4(c, long, "income", groups)
    names = [c.execute("select name from ledger_account where id=?", (i,)).fetchone()[0]
             for i in (first, second)]
    assert names == ["A" * 89, "A" * 89 + " (2)"]


# --- M5: Auswertung bei gleichen Kontonamen ----------------------------------------

def test_report_distinguishes_same_names(ledger_conn):
    c = ledger_conn
    g = ledger.create_group(c, "income", "Sport")
    twin = ledger.create_account(c, "Spenden", "income", number=3150, group_id=g)
    t1, t2 = bank_tx(c, 1000), bank_tx(c, 2000)
    ledger.book_tx(c, t1, [Part(acc(c, 3100), 1000)], source="manual")
    ledger.book_tx(c, t2, [Part(twin, 2000)], source="manual")
    names = [x["name"] for x in reports.year_summary(c, 2026)["by_category"]]
    assert names == ["3150 Spenden", "3100 Spenden"]


# --- M7: _atomic ohne Transaktion --------------------------------------------------

def test_atomic_keeps_original_error_when_transaction_ended(ledger_conn):
    c = ledger_conn
    with pytest.raises(ZeroDivisionError):
        with ledger._atomic(c):
            c.execute("rollback")
            1 / 0
