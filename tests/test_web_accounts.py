"""Seite Kontenplan /accounts (Schritt 2, Task 6; E12 bis E15). Nur erfundene Daten."""
import re

import pytest

from kassivo import ledger
from kassivo.db import connect
from tests.helpers import book_on, make_client

FULL = "XX00FAKEOWN0000001234"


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


def _id(db, name):
    rows = [a for a in ledger.list_accounts(db) if a["name"] == name]
    assert len(rows) == 1, name
    return rows[0]["id"]


def _acc(db, account_id):
    return next((a for a in ledger.list_accounts(db) if a["id"] == account_id), None)


def _text(html):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


def _item(html, account_id):
    m = re.search(rf'<li id="konto-{account_id}".*?</li>', html, re.S)
    assert m, account_id
    return m[0]


def _block(html, kind):
    m = re.search(rf'<section[^>]*id="art-{kind}".*?</section>', html, re.S)
    assert m, kind
    return m[0]


def _tx(db, amount=-500, purpose="Testzweck"):
    db.execute("insert or ignore into account(id, iban) values(1, ?)", (FULL,))
    cur = db.execute(
        'insert into "transaction"(account_id, booking_date, amount_cents, purpose, dedupe_key)'
        " values(1,'2026-01-05',?,?,?)", (amount, purpose, purpose))
    db.commit()
    return cur.lastrowid


def _count(db):
    return len(ledger.list_accounts(db))


# --- Anzeige -------------------------------------------------------------------------

def test_page_blocks_groups_and_start_plan(client):
    r = client.get("/accounts")
    assert r.status_code == 200
    t = r.text
    # Aufwand und Ertrag zuerst, darunter Aktiv und Passiv
    pos = [t.index(f'id="art-{k}"') for k in ("expense", "income", "asset", "liability")]
    assert pos == sorted(pos)
    assert "Umlaufvermögen" in _block(t, "asset") and "Eigenkapital" in _block(t, "liability")
    asset = _block(t, "asset")
    assert asset.index("1000") < asset.index("1200")
    assert ("Ertrags- und Aufwandskonten erscheinen beim Verbuchen in der Auswahl „Wofür?“;"
            " die zur Richtung des Umsatzes passende Art steht oben.") in t
    assert "KASSIVO folgt keinem amtlichen Kontenrahmen." in t
    assert "<script" not in t and "style=" not in t


def test_required_accounts_explained_and_without_hide_or_delete(client, db):
    t = client.get("/accounts").text
    for account_id in (_id(db, "Beiträge"), ledger.equity_account_id(db), _id(db, "Bank")):
        item = _item(t, account_id)
        assert "von KASSIVO benötigt" in item
        assert "lässt sich umbenennen, aber nicht ausblenden oder löschen" in _text(item)
        assert f"/accounts/{account_id}/hidden" not in item
        assert f"/accounts/{account_id}/delete" not in item
    cash = _item(t, _id(db, "Barkasse"))
    assert f"/accounts/{_id(db, 'Barkasse')}/hidden" in cash
    assert "von KASSIVO benötigt" not in cash


def test_bank_iban_only_masked(client, db):
    _tx(db)
    bank = ledger.bank_ledger_account(db, 1)
    db.commit()
    t = client.get("/accounts").text
    assert "Bankkonto XX00…1234" in _item(t, bank)
    assert FULL not in t and "FAKEOWN" not in t


# --- Der Nutzerfall: genau ein Geldkonto "Kasse" -------------------------------------

def test_rename_bank_to_kasse_and_hide_barkasse(client, db):
    bank, cash = _id(db, "Bank"), _id(db, "Barkasse")
    row = _acc(db, bank)
    r = client.post(f"/accounts/{bank}", data={
        "name": "Kasse", "number": "", "group_id": str(row["group_id"])})
    assert r.status_code == 303 and r.headers["location"] == "/accounts?ok=saved"
    r = client.post(f"/accounts/{cash}/hidden", data={"hidden": "1"})
    assert r.status_code == 303 and r.headers["location"] == "/accounts?ok=hidden"
    assert (_acc(db, bank)["name"], _acc(db, bank)["number"]) == ("Kasse", None)
    assert _acc(db, bank)["role"] == "bank_default" and _acc(db, cash)["hidden"] == 1
    assert 'class="is-hidden"' in _item(client.get("/accounts").text, cash)
    r = client.post(f"/accounts/{cash}/hidden", data={"hidden": "0"})
    assert r.headers["location"] == "/accounts?ok=shown" and _acc(db, cash)["hidden"] == 0


def test_hidden_accounts_at_end_of_group(client, db):
    client.post(f"/accounts/{_id(db, 'Spenden')}/hidden", data={"hidden": "1"})
    block = _block(client.get("/accounts").text, "income")
    assert block.index(f'id="konto-{_id(db, "Sonstige Einnahmen")}"') < block.index(
        f'id="konto-{_id(db, "Spenden")}"')


# --- Anlegen und ändern ---------------------------------------------------------------

def test_create_without_number_appears_in_category_select(client, db):
    _tx(db)
    group = ledger.find_group(db, "expense", "Ausgaben")
    r = client.post("/accounts", data={
        "name": " Raummiete ", "number": "", "kind": "expense", "group_id": str(group)})
    assert r.status_code == 303 and r.headers["location"] == "/accounts?ok=created"
    new = _acc(db, _id(db, "Raummiete"))
    assert (new["number"], new["group_id"], new["kind"]) == (None, group, "expense")
    assert "Raummiete" in client.get("/transactions?year=all").text
    assert "Konto angelegt." in client.get(r.headers["location"]).text


def test_create_shows_free_number_hints(client):
    t = _text(client.get("/accounts").text)
    for hint in ("Aufwand 4500", "Ertrag 3500", "Aktiv 1001", "Passiv 2001"):
        assert hint in t


@pytest.mark.parametrize("data, message", [
    ({"name": "Neu", "number": "1200", "kind": "asset"}, "Die Kontonummer ist schon vergeben."),
    ({"name": "Neu", "number": "0", "kind": "asset"}, "ganze Zahl von 1 bis 99999"),
    ({"name": "Neu", "number": "-5", "kind": "asset"}, "ganze Zahl von 1 bis 99999"),
    ({"name": "Neu", "number": "12,5", "kind": "asset"}, "ganze Zahl von 1 bis 99999"),
    ({"name": "Neu", "number": "100000", "kind": "asset"}, "ganze Zahl von 1 bis 99999"),
    ({"name": "  ", "number": "", "kind": "asset"}, "1 bis 100 Zeichen"),
    ({"name": "x" * 101, "number": "", "kind": "asset"}, "1 bis 100 Zeichen"),
    ({"name": "Nicht verbucht", "number": "", "kind": "expense"}, "reserviert"),
    ({"name": "Neu", "number": "", "kind": "bogus"}, "Unbekannte Kontoart."),
    ({"name": "Neu", "number": "", "kind": "asset", "group_id": "abc"}, "Kontogruppe"),
    ({"name": "Neu", "number": "", "kind": "asset", "group_id": "999999"}, "Kontogruppe"),
])
def test_create_invalid_is_422_and_saves_nothing(client, db, data, message):
    before = _count(db)
    r = client.post("/accounts", data=data)
    assert r.status_code == 422 and message in r.text
    assert _count(db) == before


def test_duplicate_name_same_group_case_insensitive_keeps_values(client, db):
    group = ledger.find_group(db, "asset", "Umlaufvermögen")
    r = client.post("/accounts", data={
        "name": "bARKASSE", "number": "1777", "kind": "asset", "group_id": str(group)})
    assert r.status_code == 422 and "gibt es in dieser Gruppe schon" in r.text
    assert 'value="bARKASSE"' in r.text and 'value="1777"' in r.text
    assert re.search(r'<details[^>]*id="neues-konto"[^>]*\sopen', r.text)


def test_group_of_other_kind_rejected(client, db):
    group = ledger.find_group(db, "income", "Ertrag")
    r = client.post("/accounts", data={
        "name": "Neu", "number": "", "kind": "expense", "group_id": str(group)})
    assert r.status_code == 422 and "gehört zu einer anderen Kontoart" in r.text


def test_update_error_reopens_that_account_with_values(client, db):
    cash = _id(db, "Barkasse")
    r = client.post(f"/accounts/{cash}", data={"name": "Kiste", "number": "1200", "group_id": ""})
    assert r.status_code == 422 and "Die Kontonummer ist schon vergeben." in r.text
    item = _item(r.text, cash)
    assert re.search(r"<details[^>]*\sopen", item) and 'value="Kiste"' in item
    assert _acc(db, cash)["name"] == "Barkasse"


def test_update_without_group_field_keeps_group(client, db):
    cash = _id(db, "Barkasse")
    group = _acc(db, cash)["group_id"]
    assert client.post(f"/accounts/{cash}", data={"name": "Kiste", "number": ""}).status_code == 303
    assert _acc(db, cash)["group_id"] == group


def test_rename_changes_transaction_list_and_report(client, db):
    account = book_on(db, _tx(db), "Hallenmiete alt")
    db.commit()
    client.post(f"/accounts/{account}", data={"name": "Hallenmiete neu", "number": ""})
    for url in ("/transactions?year=all", "/reports?year=2026"):
        t = client.get(url).text
        assert "Hallenmiete neu" in t and "Hallenmiete alt" not in t, url


# --- Ausblenden und löschen -----------------------------------------------------------

def test_hide_removes_from_select_but_booking_stays_visible(client, db):
    first = _tx(db)
    account = book_on(db, first, "Altkonto")
    second = _tx(db, purpose="Zweite")
    db.commit()
    assert client.post(f"/accounts/{account}/hidden", data={"hidden": "1"}).status_code == 303
    assert "Altkonto" in client.get("/transactions?year=all").text
    # Verbuchen-Seite (#83): nur der schon gebuchte Umsatz zeigt das ausgeblendete Konto
    assert "Altkonto (ausgeblendet)" in client.get(f"/transactions/{first}/book").text
    assert "Altkonto" not in client.get(f"/transactions/{second}/book").text


def test_hide_required_account_explains(client, db):
    bank = _id(db, "Bank")
    r = client.post(f"/accounts/{bank}/hidden", data={"hidden": "1"})
    assert r.status_code == 422 and "lässt sich nicht ausblenden" in r.text
    assert _acc(db, bank)["hidden"] == 0


def test_hidden_flag_must_be_0_or_1(client, db):
    cash = _id(db, "Barkasse")
    for data in ({}, {"hidden": "yes"}):
        assert client.post(f"/accounts/{cash}/hidden", data=data).status_code == 422
    assert _acc(db, cash)["hidden"] == 0


def test_delete_needs_confirm_and_works_once(client, db):
    cash = _id(db, "Barkasse")
    r = client.post(f"/accounts/{cash}/delete")
    assert r.status_code == 422 and "Bitte das Löschen bestätigen." in r.text
    assert _acc(db, cash) is not None
    r = client.post(f"/accounts/{cash}/delete", data={"confirm": "yes"})
    assert r.status_code == 303 and r.headers["location"] == "/accounts?ok=deleted"
    assert _acc(db, cash) is None
    r = client.post(f"/accounts/{cash}/delete", data={"confirm": "yes"})
    assert r.status_code == 404 and "Das Konto gibt es nicht (mehr)." in r.text


def test_used_account_cannot_be_deleted(client, db):
    account = book_on(db, _tx(db), "Benutzt")
    db.commit()
    item = _item(client.get("/accounts").text, account)
    assert f"/accounts/{account}/delete" not in item
    r = client.post(f"/accounts/{account}/delete", data={"confirm": "yes"})
    assert r.status_code == 422
    assert "Das Konto ist benutzt und lässt sich nur ausblenden." in r.text
    assert _acc(db, account) is not None


@pytest.mark.parametrize("url", ["/accounts/{}", "/accounts/{}/hidden", "/accounts/{}/delete"])
@pytest.mark.parametrize("account_id", [0, 999999, 2**70])
def test_unknown_account_is_404(client, url, account_id):
    r = client.post(url.format(account_id),
                    data={"name": "x", "number": "", "hidden": "1", "confirm": "yes"})
    assert r.status_code == 404


# --- Kontogruppen (E12) ---------------------------------------------------------------

def test_group_create_rename_delete(client, db):
    r = client.post("/accounts/groups", data={"kind": "expense", "name": "Veranstaltungen"})
    assert r.status_code == 303 and r.headers["location"] == "/accounts?ok=group_created"
    group = ledger.find_group(db, "expense", "Veranstaltungen")
    assert "Veranstaltungen" in _block(client.get("/accounts").text, "expense")  # auch leer
    r = client.post(f"/accounts/groups/{group}", data={"name": "Feste"})
    assert r.headers["location"] == "/accounts?ok=group_saved"
    assert ledger.find_group(db, "expense", "Feste") == group
    assert client.post(f"/accounts/groups/{group}/delete").status_code == 422
    r = client.post(f"/accounts/groups/{group}/delete", data={"confirm": "yes"})
    assert r.headers["location"] == "/accounts?ok=group_deleted"
    assert ledger.find_group(db, "expense", "Feste") is None
    r = client.post(f"/accounts/groups/{group}/delete", data={"confirm": "yes"})
    assert r.status_code == 404 and "Die Kontogruppe gibt es nicht (mehr)." in r.text


def test_group_errors(client, db):
    r = client.post("/accounts/groups", data={"kind": "expense", "name": "ausgaben"})
    assert r.status_code == 422 and "gibt es in dieser Kontoart schon" in r.text
    assert client.post("/accounts/groups", data={"kind": "x", "name": "A"}).status_code == 422
    assert client.post("/accounts/groups", data={"kind": "asset", "name": " "}).status_code == 422
    full = ledger.find_group(db, "expense", "Ausgaben")
    r = client.post(f"/accounts/groups/{full}/delete", data={"confirm": "yes"})
    assert r.status_code == 422 and "enthält Konten" in r.text
    for gid in (999999, 2**70):
        assert client.post(f"/accounts/groups/{gid}", data={"name": "A"}).status_code == 404


def test_names_are_escaped(client):
    client.post("/accounts", data={"name": "<b>x</b>", "number": "", "kind": "expense"})
    t = client.get("/accounts").text
    assert "<b>x</b>" not in t and "&lt;b&gt;x&lt;/b&gt;" in t


# --- Herkunft und Verweise ------------------------------------------------------------

@pytest.mark.parametrize("url", ["/accounts", "/accounts/1", "/accounts/1/hidden",
                                 "/accounts/1/delete", "/accounts/groups",
                                 "/accounts/groups/1", "/accounts/groups/1/delete"])
def test_foreign_origin_is_403(client, url):
    r = client.post(url, data={"name": "x"}, headers={"origin": "http://boese.example"})
    assert r.status_code == 403


@pytest.mark.parametrize("url", ["/categories", "/wiki/kategorien"])
def test_hints_link_to_account_plan(client, url):
    assert '<a href="/accounts">Kontenplan</a>' in client.get(url).text


def test_delete_buttons_are_danger_not_primary(client, db):
    ledger.create_group(db, "asset", "Leer")
    db.commit()
    t = client.get("/accounts").text
    buttons = re.findall(r"<button[^>]*>(?:Konto|Gruppe) löschen</button>", t)
    assert buttons and all('class="danger"' in b for b in buttons)
    css = client.get("/static/style.css").text
    assert "button.danger" in css


def test_hide_money_account_with_balance_422(client, db):
    cash = _id(db, "Barkasse")
    ledger.set_opening(db, cash, 2500, "2026-01-01")
    db.commit()
    r = client.post(f"/accounts/{cash}/hidden", data={"hidden": "1"})
    assert r.status_code == 422
    assert "Stand von 25,00 €" in r.text
    assert _acc(db, cash)["hidden"] == 0
