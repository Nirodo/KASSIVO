"""Gemerkte Zuordnungen (#55, #83): ansehen, ändern, vergessen.

Zwei Abschnitte: Mitglied je Absender-IBAN (member_iban, matching.py) und Konto mit
Kostenstelle je Absender und Richtung (remembered_booking, remember.py).

Ändern und Vergessen ordnen keine Zahlungen um. IBANs erscheinen nur
maskiert, nie in URLs oder Fehlertexten. Ein Eintrag wird über rowid UND
Prüfkennung (SHA-256 der IBAN, verstecktes Feld) angesprochen, weil die
rowid allein nicht stabil ist.
"""
import hmac
from collections import Counter

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from kassivo import ledger, matching, remember
from kassivo.iban import normalize_iban
from kassivo.ingest import mask_iban
from kassivo.members import list_members
from kassivo.web.common import check_id, get_conn, parse_id, render, with_note

router = APIRouter()
MULTI = "multi"  # Auswahl "zahlt für mehrere Mitglieder"
STALE = ("Diese gemerkte Zuordnung gibt es nicht mehr. Vielleicht wurde sie schon"
         " geändert oder vergessen. Bitte die Seite neu laden.")


def _error(request, message: str, status: int):
    return render(request, "error.html", status, message=message, back="/zuordnungen",
                  back_label="Zu den gemerkten Zuordnungen")


def _exists(conn, entry_id: int, check: str) -> bool:
    row = conn.execute("select iban from member_iban where rowid=?", (entry_id,)).fetchone()
    return row is not None and hmac.compare_digest(matching.entry_check(row["iban"]), check)


@router.get("/zuordnungen")
async def zuordnungen(request: Request, conn=Depends(get_conn)):
    rows = [{"id": r["id"], "member_id": r["member_id"], "member_name": r["member_name"],
             "iban": mask_iban(normalize_iban(r["iban"]) or r["iban"]),
             "check": matching.entry_check(r["iban"])}
            for r in matching.remembered(conn)]
    # Gleiche Maske bei verschiedenen IBANs: kurze Kennung (Anfang der
    # Prüfkennung) unterscheidet sie, ohne mehr von der IBAN zu zeigen.
    masks = Counter(r["iban"] for r in rows)
    for r in rows:
        r["code"] = r["check"][:6] if masks[r["iban"]] > 1 else ""
    return _render(request, conn, rows)


def _render(request, conn, rows, status=200, errors=None):
    accounts = [{"id": a["id"], "name": ledger.account_label(a), "kind": a["kind"]}
                for a in ledger.list_accounts(conn, visible_only=True,
                                              kinds=("income", "expense"))]
    return render(request, "zuordnungen.html", status, rows=rows, members=list_members(conn),
                  multi=MULTI, bookings=remember.entries(conn), accounts=accounts,
                  ccs=ledger.list_cost_centers(conn, visible_only=True), errors=errors or [])


@router.post("/zuordnungen/{entry_id:int}")
async def zuordnung_save(request: Request, entry_id: int, member_id: str = Form(""),
                         check: str = Form(""), conn=Depends(get_conn)):
    check_id(entry_id)
    if not _exists(conn, entry_id, check):
        return _error(request, STALE, 404)
    if member_id == MULTI:
        member = None
    else:
        member = parse_id(member_id)
        if member is None:
            return _error(request, "Bitte ein Mitglied oder „zahlt für mehrere“ wählen.", 422)
    try:
        matching.set_remembered(conn, entry_id, member, check)
    except ValueError:
        if not _exists(conn, entry_id, check):
            return _error(request, STALE, 404)
        return _error(request, "Unbekanntes Mitglied.", 422)
    return RedirectResponse(with_note("/zuordnungen", "remembered_saved", 0), status_code=303)


@router.post("/zuordnungen/{entry_id:int}/forget")
async def zuordnung_forget(request: Request, entry_id: int, check: str = Form(""),
                           conn=Depends(get_conn)):
    check_id(entry_id)
    try:
        matching.forget(conn, entry_id, check)
    except ValueError:
        return _error(request, STALE, 404)
    return RedirectResponse(with_note("/zuordnungen", "remembered_forgotten", 0),
                            status_code=303)


# --- Konto und Kostenstelle (#83) ------------------------------------------------

def _booking_exists(conn, entry_id: int, check: str) -> bool:
    return any(e["id"] == entry_id and hmac.compare_digest(e["check"], check)
               for e in remember.entries(conn))


@router.post("/zuordnungen/konto/{entry_id:int}")
async def booking_save(request: Request, entry_id: int, check: str = Form(""),
                       account_id: str = Form(""), cc_id: str = Form(""),
                       conn=Depends(get_conn)):
    check_id(entry_id)
    if not _booking_exists(conn, entry_id, check):
        return _error(request, STALE, 404)
    account = parse_id(account_id)
    cc = parse_id(cc_id) if cc_id.strip() else None
    if account is None or (cc_id.strip() and cc is None):
        return _error(request, "Bitte ein Konto und optional eine Kostenstelle wählen. "
                      "Es wurde nichts gespeichert.", 422)
    try:
        remember.update(conn, entry_id, check, account, cc)
    except ValueError as e:
        conn.rollback()
        return _error(request, f"{e} Es wurde nichts gespeichert.", 422)
    conn.commit()
    return RedirectResponse(with_note("/zuordnungen", "booking_remembered_saved", 0),
                            status_code=303)


@router.post("/zuordnungen/konto/{entry_id:int}/forget")
async def booking_forget(request: Request, entry_id: int, check: str = Form(""),
                         conn=Depends(get_conn)):
    check_id(entry_id)
    try:
        remember.forget(conn, entry_id, check)
    except ValueError:
        conn.rollback()
        return _error(request, STALE, 404)
    conn.commit()
    return RedirectResponse(with_note("/zuordnungen", "remembered_forgotten", 0),
                            status_code=303)
