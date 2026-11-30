"""Kontenplan: Konten und Kontogruppen anlegen, ändern, ausblenden, löschen.

Alle Regeln prüft ledger.py; hier nur Eingaben lesen, Meldungen zeigen und committen."""
import re

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from kassivo import ledger
from kassivo.iban import mask_iban
from kassivo.web.common import get_conn, parse_id, render

router = APIRouter()

# Anordnung wie im Plan: oben Aufwand | Ertrag, darunter Aktiv | Passiv
BLOCKS = ("expense", "income", "asset", "liability")
SUGGEST_FROM = {"expense": 4500, "income": 3500, "asset": 1001, "liability": 2001}
ROLE_TEXT = {
    "bank_default": "Startkonto für das Bankkonto aus dem Import.",
    "fees": "Hierauf bucht KASSIVO die Mitgliedsbeiträge.",
    "equity": "Gegenkonto für Eröffnungsbestände.",
}
OK_TEXT = {
    "created": "Konto angelegt.", "saved": "Konto gespeichert.",
    "hidden": "Konto ausgeblendet.", "shown": "Konto eingeblendet.",
    "deleted": "Konto gelöscht.", "group_created": "Kontogruppe angelegt.",
    "group_saved": "Kontogruppe gespeichert.", "group_deleted": "Kontogruppe gelöscht.",
}
E_NO_ACCOUNT = "Das Konto gibt es nicht (mehr)."
E_NO_GROUP = "Die Kontogruppe gibt es nicht (mehr)."
E_GROUP_CHOICE = "Bitte eine Kontogruppe aus der Liste wählen."
E_CONFIRM = "Bitte das Löschen bestätigen."


def _page(request, conn, status=200, error=None, values=None, form=""):
    ibans = {r["id"]: r["iban"] for r in conn.execute("select id, iban from account")}
    accounts = []
    for row in ledger.list_accounts(conn):
        a = dict(row, label=ledger.account_label(row))
        a["required"] = a["role"] is not None or a["bank_account_id"] is not None
        a["bank"] = (None if a["bank_account_id"] is None
                     else mask_iban(ibans[a["bank_account_id"]]))
        accounts.append(a)
    groups = [dict(g) for g in ledger.list_groups(conn)]
    blocks = []
    for kind in BLOCKS:
        sections = [g for g in groups if g["kind"] == kind] + [None]  # None: ohne Gruppe
        filled = []
        for group in sections:
            gid = None if group is None else group["id"]
            own = sorted((a for a in accounts if a["kind"] == kind and a["group_id"] == gid),
                         key=lambda a: a["hidden"])  # stabil: ausgeblendete ans Ende
            if group is not None or own:
                filled.append({"group": group, "accounts": own})
        blocks.append({"kind": kind, "title": ledger.KIND_TEXT[kind], "sections": filled})
    return render(
        request, "accounts.html", status, blocks=blocks, groups=groups,
        kinds=BLOCKS, kind_text=ledger.KIND_TEXT, role_text=ROLE_TEXT,
        free={k: ledger.next_free_number(conn, SUGGEST_FROM[k]) for k in BLOCKS},
        errors=[error] if error else [], values=values or {}, form=form,
        ok=None if error else OK_TEXT.get(request.query_params.get("ok", "")),
    )


def _not_found(request, message):
    return render(request, "error.html", 404, message=message,
                  back="/accounts", back_label="Zum Kontenplan")


def _account(conn, account_id: int):
    return next((a for a in ledger.list_accounts(conn) if a["id"] == account_id), None)


def _group(conn, group_id: int):
    return next((g for g in ledger.list_groups(conn) if g["id"] == group_id), None)


def _number(text: str) -> int | None:
    text = text.strip()
    if not text:
        return None
    if not re.fullmatch(r"[0-9]{1,6}", text):
        raise ledger.LedgerError(
            f"Die Kontonummer muss eine ganze Zahl von 1 bis {ledger.MAX_NUMBER} sein.")
    return int(text)


def _group_choice(text: str) -> int | None:
    if not text.strip():
        return None
    gid = parse_id(text)
    if gid is None:
        raise ledger.LedgerError(E_GROUP_CHOICE)
    return gid


def _apply(request, conn, ok, action, values=None, form=""):
    """Eine Änderung ganz oder gar nicht: bei LedgerError 422 mit Meldung, sonst 303."""
    try:
        action()
    except ledger.LedgerError as e:  # deutsche Meldung ohne Personendaten
        conn.rollback()
        return _page(request, conn, 422, str(e), values, form)
    conn.commit()
    return RedirectResponse(f"/accounts?ok={ok}", status_code=303)


@router.get("/accounts")
async def accounts_page(request: Request, conn=Depends(get_conn)):
    return _page(request, conn)


@router.post("/accounts")
async def account_create(request: Request, name: str = Form(""), number: str = Form(""),
                         kind: str = Form(""), group_id: str = Form(""),
                         conn=Depends(get_conn)):
    values = {"name": name, "number": number, "kind": kind, "group_id": group_id}
    return _apply(request, conn, "created", lambda: ledger.create_account(
        conn, name, kind, number=_number(number), group_id=_group_choice(group_id)),
        values, "create")


@router.post("/accounts/{account_id:int}")
async def account_update(request: Request, account_id: int, name: str = Form(""),
                         number: str = Form(""), group_id: str | None = Form(None),
                         conn=Depends(get_conn)):
    row = _account(conn, account_id)
    if row is None:
        return _not_found(request, E_NO_ACCOUNT)
    if group_id is None:  # Feld nicht gesendet: Gruppe bleibt
        group_id = "" if row["group_id"] is None else str(row["group_id"])
    values = {"name": name, "number": number, "group_id": group_id}
    return _apply(request, conn, "saved", lambda: ledger.update_account(
        conn, account_id, name=name, number=_number(number),
        group_id=_group_choice(group_id)), values, f"account-{account_id}")


@router.post("/accounts/{account_id:int}/hidden")
async def account_hidden(request: Request, account_id: int, hidden: str = Form(""),
                         conn=Depends(get_conn)):
    if _account(conn, account_id) is None:
        return _not_found(request, E_NO_ACCOUNT)
    if hidden not in ("0", "1"):
        return _page(request, conn, 422, "Ungültige Eingabe.")
    return _apply(request, conn, "hidden" if hidden == "1" else "shown",
                  lambda: ledger.set_account_hidden(conn, account_id, hidden == "1"),
                  form=f"account-{account_id}")


@router.post("/accounts/{account_id:int}/delete")
async def account_delete(request: Request, account_id: int, confirm: str = Form(""),
                         conn=Depends(get_conn)):
    if _account(conn, account_id) is None:
        return _not_found(request, E_NO_ACCOUNT)
    if confirm != "yes":
        return _page(request, conn, 422, E_CONFIRM, form=f"account-{account_id}")
    return _apply(request, conn, "deleted", lambda: ledger.delete_account(conn, account_id),
                  form=f"account-{account_id}")


@router.post("/accounts/groups")
async def group_create(request: Request, kind: str = Form(""), name: str = Form(""),
                       conn=Depends(get_conn)):
    return _apply(request, conn, "group_created",
                  lambda: ledger.create_group(conn, kind, name),
                  {"kind": kind, "name": name}, "group-create")


@router.post("/accounts/groups/{group_id:int}")
async def group_rename(request: Request, group_id: int, name: str = Form(""),
                       conn=Depends(get_conn)):
    if _group(conn, group_id) is None:
        return _not_found(request, E_NO_GROUP)
    return _apply(request, conn, "group_saved",
                  lambda: ledger.rename_group(conn, group_id, name),
                  {"name": name}, f"group-{group_id}")


@router.post("/accounts/groups/{group_id:int}/delete")
async def group_delete(request: Request, group_id: int, confirm: str = Form(""),
                       conn=Depends(get_conn)):
    if _group(conn, group_id) is None:
        return _not_found(request, E_NO_GROUP)
    if confirm != "yes":
        return _page(request, conn, 422, E_CONFIRM, form=f"group-{group_id}")
    return _apply(request, conn, "group_deleted", lambda: ledger.delete_group(conn, group_id),
                  form=f"group-{group_id}")
