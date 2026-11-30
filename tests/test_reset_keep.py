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
    jugend = ledger.create_cost_center(c, "Jugend")
    c.execute("insert into remembered_booking(direction, key_kind, key, label, account_id,"
              " cost_center_id) values('out', 'name', 'hallenwart', 'Hallenwart', ?, ?)",
              (halle, jugend))
    c.execute("insert into posting_rule(account_id, field, contains) values(?, 'purpose', 'Halle')",
              (halle,))
    periods.ensure_period(c, "2025-06-01")
    periods.ensure_period(c, "2026-01-01")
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
    c.execute("insert into dues_carryover(member_id, month, cents) values(?, '2027-02', 500)",
              (erika,))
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
    safety = _keep(target, "2026-01").safety  # Perioden ab 2026 bleiben offen
    assert safety in _backups(target)
    assert _count(target.parent / "backups" / safety, "transaction") == 1
    for table in restore.KEEP_TABLES:
        if table == "settings":
            continue
        assert _rows(target, table) == before[table], table  # gleiche IDs, keine Dubletten
    for table in restore.DROP_TABLES:
        assert _count(target, table) == 0, table
    c = connect(target)
    try:
        assert schema_version(c) == dbmod.SCHEMA_VERSION
        assert get_setting(c, "update_check") == "1"
        assert get_setting(c, dues.CHECK_START_KEY) == "2026-01"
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
    assert r.headers["location"] == f"/settings/reset?done=1&mode=buchungen&carried=1&safety={name}"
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


# --- Fixrunde: Vorauszahlungen (I-1), Perioden (I-2), Kleinigkeiten ---

from kassivo import ingest, reports  # noqa: E402
from tests.helpers import IBAN, make_camt  # noqa: E402

PAYER = "XX00FAKE0000000077"
TODAY = date(2027, 2, 15)


def _statement(tmp_path):
    f = tmp_path / "auszug.xml"
    f.write_bytes(make_camt(IBAN, 0, [
        {"amount": 5100, "name": "Erika Vorab", "cp_iban": PAYER, "purpose": "Beitrag Q1 2027",
         "booking_date": "2026-12-20", "ref": "V1"},
        {"amount": 1700, "name": "Erika Vorab", "cp_iban": PAYER, "purpose": "Beitrag April",
         "booking_date": "2027-01-05", "ref": "V2"},
    ], "2027-01-05"))
    return f


@pytest.fixture
def prepaid(tmp_path):
    """Erika zahlt am 20.12.2026 Januar bis März 2027 voraus, Max teilweise den Januar.

    Verteilungen von Hand gesetzt (unabhängig von der Verteilregel)."""
    p = tmp_path / "data" / "kassivo.db"
    c = connect(p)
    for day in ("2026-01-01", "2027-01-01"):
        periods.ensure_period(c, day)
    c.commit()
    erika = create_member(c, "Erika Vorab", "Aktiv", date(2026, 11, 1))
    max_ = create_member(c, "Max Teil", "Aktiv", date(2026, 11, 1))
    c.execute("insert into member_iban(iban, member_id) values(?, ?)", (PAYER, erika))
    c.commit()
    set_setting(c, dues.CHECK_START_KEY, "2026-12")
    f = _statement(tmp_path)
    ingest.import_and_assign(c, f)
    dec, jan = (r[0] for r in c.execute('select id from "transaction" order by booking_date'))
    c.execute("delete from allocation")
    rows = [(dec, erika, "2027-01", 1700), (dec, erika, "2027-02", 1700),
            (dec, erika, "2027-03", 1700), (dec, max_, "2027-01", 850),
            (jan, erika, "2027-04", 1700)]
    c.executemany("insert into allocation(tx_id, member_id, month, cents, status, source)"
                  " values(?,?,?,?,'confirmed','manual')", rows)
    c.execute("insert into allocation(tx_id, member_id, month, cents, status, source)"
              " values(?, ?, '2027-05', 100, 'proposed', 'auto')", (dec, max_))
    c.commit()
    c.close()
    return p, f, erika, max_


def _status(path, member, month):
    c = connect(path)
    try:
        return dues.month_status(c, member, month, TODAY)
    finally:
        c.close()


def test_prepaid_months_stay_paid(prepaid):
    p, _, erika, max_ = prepaid
    staging, backups = _dirs(p)
    result = restore.reset_keep_master(p, staging, backups, "2027-01")
    assert result.carried == 4  # Erika 01-03, Max 01
    for month in ("2027-01", "2027-02", "2027-03"):
        st = _status(p, erika, month)
        assert (st.status, st.paid) == ("PAID", 1700)
    st = _status(p, max_, "2027-01")
    assert (st.status, st.paid, st.expected) == ("OVERDUE", 850, 1700)
    assert _status(p, erika, "2027-04").paid == 0  # Umsatz ab Neustart: nicht übernommen
    assert _status(p, max_, "2027-05").paid == 0  # Vorschlag: nicht übernommen
    c = connect(p)
    try:
        rows = {(r[0], r[1]): r[2] for r in c.execute(
            "select member_id, month, cents from dues_carryover")}
        assert rows == {(erika, "2027-01"): 1700, (erika, "2027-02"): 1700,
                        (erika, "2027-03"): 1700, (max_, "2027-01"): 850}
        grid = {r["member_id"]: r["months"] for r in dues.dues_grid(c, 2027, TODAY)}
        assert grid[erika][1].status == "PAID" and grid[max_][0].paid == 850
        assert dues.carried_cents(c, erika, "2027-02") == 1700
    finally:
        c.close()


def test_reimport_after_restart_counts_nothing_twice(prepaid):
    p, f, erika, max_ = prepaid
    staging, backups = _dirs(p)
    restore.reset_keep_master(p, staging, backups, "2027-01")
    c = connect(p)
    try:
        bank = ledger.bank_ledger_account(c, 1)
        ledger.set_opening(c, bank, 5100, "2027-01-01")
        c.commit()
        ingest.import_and_assign(c, f)
        ingest.import_and_assign(c, f)  # derselbe Auszug noch einmal: nichts Neues
        assert c.execute('select count(*) from "transaction"').fetchone()[0] == 2
        dec = c.execute('select id from "transaction" where booking_date = ?',
                        ("2026-12-20",)).fetchone()[0]
        assert ledger.valid_posting_id(c, dec) is None  # Periode 2026 abgeschlossen
        assert c.execute("select count(*) from allocation where tx_id = ?", (dec,)
                         ).fetchone()[0] == 0
        for month in ("2027-01", "2027-02", "2027-03", "2027-04"):
            st = dues.month_status(c, erika, month, TODAY)
            assert (st.status, st.paid) == ("PAID", 1700), month
        (item,) = [i for i in ledger.money_accounts(c, "2027-12-31") if i["id"] == bank]
        assert item["booked_cents"] == 5100 + 1700  # Eröffnung + Januar-Umsatz
        assert item["unbooked"] == 1 and item["diff_cents"] == 5100  # Dezember sichtbar
        # Einnahmenbericht ohne übernommene Monate
        summary = reports.year_summary(c, 2027)
        assert summary["income_cents"] == 1700
        assert [m["paid_cents"] for m in summary["by_member"]] == [1700]
    finally:
        c.close()


def test_second_restart_keeps_and_adds_without_doubling(prepaid):
    p, f, erika, max_ = prepaid
    staging, backups = _dirs(p)
    restore.reset_keep_master(p, staging, backups, "2027-01")
    c = connect(p)
    ingest.import_and_assign(c, f)
    c.close()
    result = restore.reset_keep_master(p, staging, backups, "2027-02")
    c = connect(p)
    try:
        rows = {(r[0], r[1]): r[2] for r in c.execute(
            "select member_id, month, cents from dues_carryover")}
        # Januar liegt vor dem neuen Start; April kommt aus dem Januar-Umsatz dazu
        assert rows == {(erika, "2027-02"): 1700, (erika, "2027-03"): 1700,
                        (erika, "2027-04"): 1700}
        assert result.carried == 3
    finally:
        c.close()


def test_check_start_not_before_restart(prepaid):
    p, _, erika, _ = prepaid
    staging, backups = _dirs(p)
    restore.reset_keep_master(p, staging, backups, "2027-01")
    c = connect(p)
    try:
        with pytest.raises(ValueError, match="Neustart"):
            dues.set_check_start_redistribute(c, "2026-12")
        with pytest.raises(ValueError, match="Neustart"):
            dues.set_check_start(c, "2026-06")
        assert get_setting(c, dues.CHECK_START_KEY) == "2027-01"
        dues.set_check_start_redistribute(c, "2027-02")  # später geht
        assert dues.month_status(c, erika, "2027-01", TODAY).status == "NONE"
        assert dues.month_status(c, erika, "2027-02", TODAY).paid == 1700
    finally:
        c.close()


def test_settings_page_rejects_check_start_before_restart(prepaid):
    p, _, _, _ = prepaid
    staging, backups = _dirs(p)
    restore.reset_keep_master(p, staging, backups, "2027-01")
    client = make_client(p)
    r = client.post("/settings/fees", data={"form": "check_start", "check_start": "2026-10"})
    assert r.status_code == 422 and "Neustart" in r.text


def test_cell_page_shows_paid_before_restart(prepaid):
    p, _, erika, _ = prepaid
    staging, backups = _dirs(p)
    restore.reset_keep_master(p, staging, backups, "2027-01")
    t = make_client(p).get(f"/dues/{erika}/2027-02").text
    assert "Vor dem Neustart bezahlt" in t and "17,00" in t


# --- Perioden (I-2) ---

def _periods(path):
    c = connect(path)
    try:
        rows = periods.list_periods(c)
        return ({r["name"]: r["status"] for r in rows}, get_setting(c, periods.ACTIVE_KEY),
                {r["id"]: r["name"] for r in rows})
    finally:
        c.close()


def test_periods_before_start_closed_and_start_period_created(tmp_path):
    p = tmp_path / "data" / "kassivo.db"
    c = connect(p)
    for day in ("2025-01-01", "2026-01-01"):
        periods.ensure_period(c, day)
    c.execute("delete from period where name = 'Jahr 2027'")
    pid = c.execute("select id from period where name = 'Jahr 2026'").fetchone()[0]
    c.commit()
    set_setting(c, periods.ACTIVE_KEY, str(pid))
    c.close()
    restore.reset_keep_master(p, *_dirs(p), "2027-01")
    status, active, names = _periods(p)
    assert status["Jahr 2025"] == status["Jahr 2026"] == "closed"
    assert status["Jahr 2027"] == "open"  # angelegt
    assert names[int(active)] == "Jahr 2027"


def test_start_mid_year_keeps_period_open(tmp_path):
    p = tmp_path / "data" / "kassivo.db"
    c = connect(p)
    for day in ("2025-01-01", "2026-01-01"):
        periods.ensure_period(c, day)
    c.commit()
    c.close()
    restore.reset_keep_master(p, *_dirs(p), "2026-07")
    status, _, _ = _periods(p)
    assert status["Jahr 2025"] == "closed" and status["Jahr 2026"] == "open"


def test_wal_database_refused(target):
    c = sqlite3.connect(target)
    c.execute("pragma journal_mode = wal")
    c.close()
    with pytest.raises(RestoreError) as e:
        _keep(target)
    assert str(e.value) == restore.E_WAL
    assert _backups(target) == []


def test_old_schema_message_names_current_db(tmp_path):
    p = tmp_path / "alt.db"
    connect(p, migrations={2: dbmod.MIGRATIONS[2]}).close()
    with pytest.raises(RestoreError) as e:
        restore.reset_keep_master(p, tmp_path / "restore", tmp_path / "backups", "2027-01")
    assert "Sicherung" not in str(e.value)


def test_choice_kept_after_error_only(web):
    _, client = web
    r = _post(client, mode="buchungen", check_start="")
    assert r.status_code == 422
    (radio,) = re.findall(r'<input[^>]*value="buchungen"[^>]*>', r.text)
    assert "checked" in radio
    assert not re.search(r'<input[^>]*value="alles"[^>]*checked', r.text)
    fresh = client.get("/settings/reset").text
    assert "checked" not in "".join(re.findall(r'<input[^>]*type="radio"[^>]*>', fresh))


def test_page_explains_hand_decisions_and_prepaid(web):
    _, client = web
    t = client.get("/settings/reset").text
    assert "von hand" in t.lower()
    assert "Vorauszahlungen" in t


def test_success_names_carried_months(prepaid):
    p, _, _, _ = prepaid
    client = make_client(p)
    r = _post(client, mode="buchungen", check_start="2027-01")
    assert r.status_code == 303 and "carried=4" in r.headers["location"]
    t = client.get(r.headers["location"]).text
    assert "4 Mitgliedsmonate" in t


# --- Letzte Fixrunde: Verteilung alter Umsätze (N-1), Texte (N-2, N-3, N-7) ---

def _restart_and_reimport(prepaid):
    p, f, erika, _ = prepaid
    restore.reset_keep_master(p, *_dirs(p), "2027-01")
    c = connect(p)
    ingest.import_and_assign(c, f)
    dec = c.execute('select id from "transaction" where booking_date = ?',
                    ("2026-12-20",)).fetchone()[0]
    return c, dec, erika


def test_old_tx_cannot_be_allocated_into_restart_months(prepaid):
    c, dec, erika = _restart_and_reimport(prepaid)
    try:
        with pytest.raises(ValueError, match="Neustart"):
            dues.confirm_allocations(c, dec, [("2027-02", 1700), ("2027-03", 1700),
                                              ("2027-04", 1700)])
        with pytest.raises(ValueError, match="Neustart"):  # auch nur ein Monat ab Neustart
            dues.confirm_allocations(c, dec, [("2026-12", 3400), ("2027-04", 1700)])
        assert c.execute("select count(*) from allocation where tx_id = ?", (dec,)
                         ).fetchone()[0] == 0
        assert dues.month_status(c, erika, "2027-04", TODAY).paid == 1700  # nur Januar-Umsatz
        # Rückstände vor dem Neustart dürfen weiter von Hand verteilt werden
        dues.confirm_allocations(c, dec, [("2026-11", 1700), ("2026-12", 3400)])
        assert c.execute("select count(*) from allocation where tx_id = ?", (dec,)
                         ).fetchone()[0] == 2
    finally:
        c.close()


def test_other_write_paths_never_allocate_old_tx_after_restart(prepaid):
    c, dec, erika = _restart_and_reimport(prepaid)
    try:
        dues.propose_allocations(c, dec, auto=False)
        dues.redistribute_all(c)
        dues.auto_distribute_pending(c)
        assert dues.clear_allocations(c, dec) == 0
        assert c.execute("select count(*) from allocation where tx_id = ? and month >= ?",
                         (dec, "2027-01")).fetchone()[0] == 0
        with pytest.raises(ValueError, match="Neustart"):  # zentraler Schutz beim Schreiben
            dues._insert(c, c.execute('select * from "transaction" where id = ?', (dec,)
                                      ).fetchone(), [("2027-05", 100)], "proposed", "auto")
    finally:
        c.close()


def test_allocate_page_names_reason_without_500(prepaid):
    c, dec, _ = _restart_and_reimport(prepaid)
    c.close()
    p = prepaid[0]
    client = make_client(p)
    page = client.get(f"/transactions/{dec}/allocate")
    assert page.status_code == 200 and "vor dem Neustart" in page.text
    r = client.post(f"/transactions/{dec}/allocate",
                    data={"month_0": "2027-02", "amount_0": "51,00"})
    assert r.status_code == 422 and "Neustart" in r.text


def test_restart_lock_message_names_way_out(prepaid):
    p = prepaid[0]
    restore.reset_keep_master(p, *_dirs(p), "2027-01")
    c = connect(p)
    try:
        with pytest.raises(ValueError, match="Backup"):
            dues.set_check_start(c, "2026-06")
    finally:
        c.close()


def test_success_page_explains_opening_balance(prepaid):
    p = prepaid[0]
    client = make_client(p)
    r = _post(client, mode="buchungen", check_start="2027-01")
    t = client.get(r.headers["location"]).text
    assert "Eröffnungsbestand" in t and "01.01.2027" in t and "/balances" in t
    assert "zu Beginn" in t


def test_page_no_longer_says_all_periods_open(web):
    _, client = web
    assert "alle wieder offen" not in client.get("/settings/reset").text
