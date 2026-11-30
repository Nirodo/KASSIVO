"""Import verbucht nach dem Gemerkten vor den Regeln (#83, Plan E7). Erfundene Daten."""
from kassivo import ledger
from kassivo.categories import add_rule
from kassivo.ingest import import_and_assign
from tests.helpers import IBAN, OTHER_IBAN, make_camt, make_zip


def _zip(tmp_path, entries, day="2026-03-02", name="a.zip"):
    p = tmp_path / name
    p.write_bytes(make_zip({"a.xml": make_camt(IBAN, 10000, entries, day)}))
    return p


def acc(conn, number):
    return conn.execute("select id from ledger_account where number=?", (number,)).fetchone()[0]


def remember_row(conn, direction, kind, key, account, cc=None):
    conn.execute("insert into remembered_booking(direction, key_kind, key, account_id,"
                 " cost_center_id) values(?,?,?,?,?)", (direction, kind, key, account, cc))
    conn.commit()


def counter(conn, purpose):
    t = conn.execute('select id from "transaction" where purpose=?', (purpose,)).fetchone()[0]
    return ledger.counter_accounts(conn, [t]).get(t)


def test_remembered_before_rule(conn, tmp_path):
    remember_row(conn, "out", "iban", OTHER_IBAN, acc(conn, 4000))
    add_rule(conn, acc(conn, 4900), "purpose", "Material")
    conn.commit()
    out = import_and_assign(conn, _zip(tmp_path, [
        {"amount": -500, "name": "Kiosk", "cp_iban": OTHER_IBAN, "purpose": "Material",
         "ref": "R1"}]))
    assert out.categorized == 1
    assert counter(conn, "Material") == [acc(conn, 4000)]


def test_remembered_by_name_without_iban(conn, tmp_path):
    remember_row(conn, "in", "name", "kiosk am platz", acc(conn, 3900))
    import_and_assign(conn, _zip(tmp_path, [
        {"amount": 250, "name": "Kiosk  am Platz", "purpose": "Pfand", "ref": "R1"}]))
    assert counter(conn, "Pfand") == [acc(conn, 3900)]


def test_direction_separates(conn, tmp_path):
    remember_row(conn, "out", "iban", OTHER_IBAN, acc(conn, 4000))
    import_and_assign(conn, _zip(tmp_path, [
        {"amount": 300, "name": "Kiosk", "cp_iban": OTHER_IBAN, "purpose": "Erstattung",
         "ref": "R1"}]))
    assert counter(conn, "Erstattung") is None


def test_rule_still_applies_without_remembered(conn, tmp_path):
    add_rule(conn, acc(conn, 4900), "purpose", "Material")
    conn.commit()
    import_and_assign(conn, _zip(tmp_path, [
        {"amount": -500, "name": "Kiosk", "cp_iban": OTHER_IBAN, "purpose": "Material",
         "ref": "R1"}]))
    assert counter(conn, "Material") == [acc(conn, 4900)]
