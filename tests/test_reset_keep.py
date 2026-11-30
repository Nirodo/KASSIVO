"""Neu anfangen mit Stammdaten (#67): nur Bewegungsdaten löschen. Nur erfundene Daten."""
import re
import sqlite3
from datetime import date
from pathlib import Path

import pytest

from kassivo import db as dbmod
from kassivo import dues, forecast, ledger, periods, restore
from kassivo.db import connect, get_setting, schema_version, set_setting
from kassivo.members import create_member, set_member_type
from kassivo.restore import RestoreError
from tests.helpers import make_client

SECRET_PURPOSE = "BEWEGUNG-GEHEIM-4711"
SECRET_NAME = "Bruno Bewegungsdaten"


def _fill(path):
    """Jede Tabelle hat mindestens eine Zeile; Startplan teils geändert."""
    c = connect(path)
    c.execute("insert into membership_type(name) values('Ehrenmitglied')")
    c.execute("insert into fee_rate(type_id, cents, valid_from) values(3, 0, '2026-01')")
    c.execute("insert into fee_rate(type_id, cents, valid_from) values(1, 1850, '2026-07')")
    c.commit()
    erika = create_member(c, "Erika Muster", "Aktiv", date(2025, 12, 1),
                          iban="XX00FAKE0000000001")
    max_ = create_member(c, "Max Beispiel", "Passiv", date(2025, 11, 15))
    set_member_type(c, max_, "Ehrenmitglied", "2026-05")
    c.execute("insert into member_iban(iban, member_id) values('XX00FAKE0000000001', ?)",
              (erika,))
    c.execute("insert into member_iban(iban, member_id) values('XX00FAKE0000000009', null)")
    c.execute("insert into account(iban, label) values('XX00FAKE0000000099', 'Testbank')")
    bank = ledger.bank_ledger_account(c, 1)
    zinsen = c.execute("select id from ledger_account where number = 3200").fetchone()[0]
    ledger.delete_account(c, zinsen)  # gelöschtes Startkonto darf nicht zurückkommen
    group = ledger.create_group(c, "expense", "Sport")
    halle = ledger.create_account(c, "Hallenmiete", "expense", number=4200, group_id=group)
    ledger.set_account_hidden(c, halle, True)
    ledger.create_cost_center(c, "Jugend")
    c.execute("insert into posting_rule(account_id, field, contains) values(?, 'purpose', 'Halle')",
              (halle,))
    periods.ensure_period(c, "2025-06-01")
    c.execute("insert into import_batch(filename, imported_at, new_count) "
              "values('auszug.xml', '2026-03-02T10:00:00', 1)")
    c.execute('insert into "transaction"(account_id, booking_date, amount_cents, dedupe_key, '
              "cp_name, purpose, member_id, batch_id) values(1, '2026-03-01', 1700, 'k1', ?, ?, ?, 1)",
              (SECRET_NAME, SECRET_PURPOSE, erika))
    ledger.book_fees_if_unbooked(c, 1)
    ledger.set_opening(c, bank, 50000, "2026-01-01")
    c.execute("insert into allocation(tx_id, member_id, month, cents, status, source) "
              "values(1, ?, '2026-03', 1700, 'confirmed', 'manual')", (erika,))
    c.execute("update period set status = 'closed', closed_at = '2026-01-10T00:00:00' "
              "where name = 'Jahr 2025'")
    c.commit()
    set_setting(c, "update_check", "1")
    set_setting(c, dues.CHECK_START_KEY, "2026-01")
    c.close()


def _rows(path, table):
    c = sqlite3.connect(path)
    try:
        return c.execute(f'select * from "{table}" order by rowid').fetchall()
    finally:
        c.close()


def _count(path, table):
    return len(_rows(path, table))


@pytest.fixture
def target(tmp_path):
    p = tmp_path / "data" / "kassivo.db"
    _fill(p)
    return p


def _dirs(target):
    return target.parent / "restore", target.parent / "backups"


def _backups(target):
    d = target.parent / "backups"
    return sorted(p.name for p in d.iterdir()) if d.exists() else []


def _keep(target, start="2027-01", **kw):
    staging, backups = _dirs(target)
    return restore.reset_keep_master(target, staging, backups, start, **kw)


# --- Zuordnung der Tabellen ---

def test_every_table_is_classified(tmp_path):
    """Neue Tabelle im Schema: hier eintragen, ob sie beim Neuanfang bleibt oder geht."""
    p = tmp_path / "frisch.db"
    connect(p).close()
    tables = {r[0] for r in sqlite3.connect(p).execute(
        "select name from sqlite_master where type = 'table' and name not like 'sqlite_%'")}
    keep, drop = set(restore.KEEP_TABLES), set(restore.DROP_TABLES)
    assert not keep & drop
    assert tables == keep | drop
    assert len(restore.KEEP_TABLES) == len(keep)


def test_fixture_fills_every_table(target):
    for table in restore.KEEP_TABLES + restore.DROP_TABLES:
        assert _count(target, table) > 0, table


# --- Ablauf ---

def test_keeps_master_data_and_drops_movement(target):
    before = {t: _rows(target, t) for t in restore.KEEP_TABLES}
    safety = _keep(target)
    assert safety in _backups(target)
    assert _count(target.parent / "backups" / safety, "transaction") == 1
    for table in restore.KEEP_TABLES:
        if table in ("period", "settings"):
            continue
        assert _rows(target, table) == before[table], table  # gleiche IDs, keine Dubletten
    for table in restore.DROP_TABLES:
        assert _count(target, table) == 0, table
    c = connect(target)
    try:
        assert schema_version(c) == dbmod.SCHEMA_VERSION
        assert [tuple(r) for r in c.execute(
            "select id, name, start_date, end_date, status, closed_at from period order by id")] \
            == [(r[0], r[1], r[2], r[3], "open", None) for r in before["period"]]
        assert get_setting(c, "update_check") == "1"
        assert get_setting(c, dues.CHECK_START_KEY) == "2027-01"
        old_settings = {k: v for k, v in before["settings"]}
        assert get_setting(c, periods.ACTIVE_KEY) == old_settings[periods.ACTIVE_KEY]
        assert c.execute("pragma integrity_check").fetchone()[0] == "ok"
        assert c.execute("pragma foreign_key_check").fetchall() == []
        assert ledger.check(c) == []
        assert c.execute("select count(*) from ledger_account where number = 3200"
                         ).fetchone()[0] == 0
        # wieder voll nutzbar: Eröffnungsbestand für den Neustart setzen
        bank = ledger.bank_ledger_account(c, 1)
        periods.ensure_period(c, "2027-01-01")
        ledger.set_opening(c, bank, 123456, "2027-01-01")
        c.commit()
        assert ledger.get_opening(c, bank) == (123456, "2027-01-01")
    finally:
        c.close()
    assert not any(Path(str(target) + s).exists() for s in restore.SIDECARS)


def test_no_old_movement_bytes_in_new_file(target):
    assert SECRET_PURPOSE.encode() in target.read_bytes()
    _keep(target)
    raw = target.read_bytes()
    assert SECRET_PURPOSE.encode() not in raw
    assert SECRET_NAME.encode() not in raw
    assert b"Erika Muster" in raw


def test_dues_from_old_year_not_overdue(target):
    _keep(target, "2027-01")
    c = connect(target)
    try:
        today = date(2027, 2, 15)
        for row in dues.dues_grid(c, 2026, today):
            assert {m.status for m in row["months"]} == {"NONE"}
        erika = c.execute("select id from member where name = 'Erika Muster'").fetchone()[0]
        assert dues.month_status(c, erika, "2026-06", today).status == "NONE"
        assert dues.month_status(c, erika, "2027-01", today).status == "OVERDUE"
        items = forecast.forecast(c, date(2027, 2, 28), today).items
        assert items and min(m for _, m, _ in items) == "2027-01"
        # Mitgliederdaten unverändert, auch "Zahlt ab Monat"
        assert c.execute("select fee_start from member where id = ?", (erika,)
                         ).fetchone()[0] == "2026-01"
    finally:
        c.close()


@pytest.mark.parametrize("start", ["", "2027-13", "2027-1", "27-01", None, "2027-01-01"])
def test_invalid_start_changes_nothing(target, start):
    before = target.read_bytes()
    with pytest.raises(RestoreError) as e:
        _keep(target, start)
    assert str(e.value) == restore.E_START
    assert target.read_bytes() == before
    assert _backups(target) == []


def test_foreign_change_between_read_and_swap_aborts(target, monkeypatch):
    staging, _ = _dirs(target)
    real = restore.verify

    def verify_and_write(path):
        w = sqlite3.connect(target)
        w.execute("insert into member(name) values('Später angelegt')")
        w.commit()
        w.close()
        return real(path)
    monkeypatch.setattr(restore, "verify", verify_and_write)
    with pytest.raises(RestoreError) as e:
        _keep(target)
    assert str(e.value) == restore.E_CHANGED
    assert _count(target, "transaction") == 1  # alte Datenbank bleibt
    assert any(r[1] == "Später angelegt" for r in _rows(target, "member"))
    assert list(staging.iterdir()) == []


def test_verify_failure_keeps_old_db(target, monkeypatch):
    staging, _ = _dirs(target)
    before = target.read_bytes()

    def bad(path):
        raise RestoreError(restore.E_LEDGER)
    monkeypatch.setattr(restore, "verify", bad)
    with pytest.raises(RestoreError):
        _keep(target)
    assert target.read_bytes() == before
    assert _backups(target) == []
    assert list(staging.iterdir()) == []


def test_swap_failure_keeps_old_db(target, monkeypatch):
    staging, _ = _dirs(target)
    before = target.read_bytes()

    def boom(a, b):
        raise PermissionError("gesperrt")
    monkeypatch.setattr(restore, "_swap", boom)
    with pytest.raises(RestoreError):
        _keep(target)
    assert target.read_bytes() == before
    assert list(staging.iterdir()) == []


def test_refuses_with_open_transaction(target):
    before = target.read_bytes()
    holder = sqlite3.connect(target)
    holder.execute("begin immediate")
    holder.execute("insert into member(name) values('Offen')")
    try:
        with pytest.raises(RestoreError) as e:
            _keep(target, timeout=0.1)
        assert str(e.value) == restore.E_BUSY
        assert _backups(target) == []
    finally:
        holder.rollback()
        holder.close()
    assert target.read_bytes() == before


def test_older_schema_refused(tmp_path):
    p = tmp_path / "alt.db"
    connect(p, migrations={2: dbmod.MIGRATIONS[2]}).close()
    before = p.read_bytes()
    with pytest.raises(RestoreError):
        restore.reset_keep_master(p, tmp_path / "restore", tmp_path / "backups", "2027-01")
    assert p.read_bytes() == before


def test_twice_in_a_row(target):
    _keep(target)
    first = {t: _rows(target, t) for t in restore.KEEP_TABLES}
    _keep(target, "2027-02")
    for t in restore.KEEP_TABLES:
        if t != "settings":
            assert _rows(target, t) == first[t]


# --- Web ---

WORD = "LÖSCHEN"


@pytest.fixture
def web(target):
    return target, make_client(target)


def _token(html):
    return re.search(r'name="token" value="([0-9a-f]{32})"', html)[1]


def _post(client, **data):
    data.setdefault("confirm", WORD)
    data.setdefault("token", _token(client.get("/settings/reset").text))
    return client.post("/settings/reset", data=data)


def test_page_offers_two_unselected_choices_with_counts(web):
    _, client = web
    t = client.get("/settings/reset").text
    radios = re.findall(r'<input[^>]*type="radio"[^>]*>', t)
    assert len(radios) == 2
    assert all('name="mode"' in r and "checked" not in r for r in radios)
    assert 'value="buchungen"' in t and 'value="alles"' in t
    assert "Nur Buchungen löschen" in t and "Alles löschen" in t
    assert re.search(r"Mitglieder[^<]*</th>\s*<td[^>]*>2<", t)
    assert re.search(r"Umsätze[^<]*</th>\s*<td[^>]*>1<", t)
    assert re.search(r"Buchungen[^<]*</th>\s*<td[^>]*>2<", t)  # Umsatz und Eröffnungsbestand
    assert re.search(r"Verteilungen[^<]*</th>\s*<td[^>]*>1<", t)
    assert re.search(r"Importe[^<]*</th>\s*<td[^>]*>1<", t)
    assert 'name="check_start"' in t and "Beiträge zählen ab" in t
    assert "Erika Muster" not in t


@pytest.mark.parametrize("mode", [None, "", "beides", "ALLES"])
def test_missing_or_unknown_mode_changes_nothing(web, mode):
    target, client = web
    before = target.read_bytes()
    data = {} if mode is None else {"mode": mode}
    r = _post(client, **data)
    assert r.status_code == 422
    assert "Bitte wählen" in r.text
    assert target.read_bytes() == before
    assert _backups(target) == []


@pytest.mark.parametrize("start", ["", "2027-13", "abc"])
def test_keep_mode_needs_valid_start(web, start):
    target, client = web
    before = target.read_bytes()
    r = _post(client, mode="buchungen", check_start=start)
    assert r.status_code == 422
    assert "Beiträge zählen ab" in r.text
    assert target.read_bytes() == before
    assert _backups(target) == []


def test_keep_mode_wrong_word_changes_nothing(web):
    target, client = web
    before = target.read_bytes()
    r = _post(client, mode="buchungen", check_start="2027-01", confirm="JA")
    assert r.status_code == 422
    assert target.read_bytes() == before


def test_keep_mode_roundtrip(web):
    target, client = web
    r = _post(client, mode="buchungen", check_start="2027-01")
    assert r.status_code == 303
    (name,) = _backups(target)
    assert r.headers["location"] == f"/settings/reset?done=1&mode=buchungen&safety={name}"
    t = client.get(r.headers["location"]).text
    assert "Buchungen wurden gelöscht" in t and name in t
    assert _count(target, "member") == 2
    assert _count(target, "transaction") == 0
    assert client.get("/members").status_code == 200
    assert client.get("/dues?year=2026").status_code == 200
    assert client.get("/").status_code == 200


def test_keep_mode_double_submit_runs_once(web):
    target, client = web
    token = _token(client.get("/settings/reset").text)
    first = _post(client, mode="buchungen", check_start="2027-01", token=token)
    after = target.read_bytes()
    second = _post(client, mode="buchungen", check_start="2027-01", token=token)
    assert second.headers["location"] == first.headers["location"]
    assert len(_backups(target)) == 1
    assert target.read_bytes() == after


def test_all_mode_still_deletes_everything(web):
    target, client = web
    r = _post(client, mode="alles")
    assert r.status_code == 303
    assert "mode=" not in r.headers["location"]
    assert _count(target, "member") == 0
