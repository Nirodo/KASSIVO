"""Kostenstellen (#83, kleinste Verwaltung): anlegen, umbenennen, ausblenden, unbenutzte
löschen. Alle Regeln prüft ledger.py; hier nur Eingaben lesen, Meldungen zeigen, committen.
Die volle Verwaltung (Gruppen, Auswertung) folgt mit Schritt 3b."""
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from kassivo import ledger
from kassivo.web.common import check_id, get_conn, render, with_note

router = APIRouter()
E_GONE = "Die Kostenstelle gibt es nicht (mehr)."


def _page(request, conn, status=200, error=None, name=""):
    return render(request, "cost_centers.html", status, rows=ledger.list_cost_centers(conn),
                  errors=[error] if error else [], new_name=name)


def _known(conn, cc_id: int) -> bool:
    check_id(cc_id)
    return conn.execute("select 1 from cost_center where id = ?", (cc_id,)).fetchone() is not None


def _run(request, conn, cc_id: int | None, action, note: str):
    if cc_id is not None and not _known(conn, cc_id):
        return render(request, "error.html", 404, message=E_GONE, back="/cost-centers",
                      back_label="Zu den Kostenstellen")
    try:
        action()
    except ValueError as e:  # LedgerError: deutsche Meldung ohne Personendaten
        conn.rollback()
        return _page(request, conn, 422, str(e))
    conn.commit()
    return RedirectResponse(with_note("/cost-centers", note, 0), status_code=303)


@router.get("/cost-centers")
async def cost_centers(request: Request, conn=Depends(get_conn)):
    return _page(request, conn)


@router.post("/cost-centers")
async def create(request: Request, name: str = Form(""), conn=Depends(get_conn)):
    try:
        ledger.create_cost_center(conn, name)
    except ValueError as e:
        conn.rollback()
        return _page(request, conn, 422, str(e), name=name[:100])
    conn.commit()
    return RedirectResponse(with_note("/cost-centers", "cc_saved", 0), status_code=303)


@router.post("/cost-centers/{cc_id:int}")
async def rename(request: Request, cc_id: int, name: str = Form(""), conn=Depends(get_conn)):
    return _run(request, conn, cc_id, lambda: ledger.rename_cost_center(conn, cc_id, name),
                "cc_saved")


@router.post("/cost-centers/{cc_id:int}/hide")
async def hide(request: Request, cc_id: int, conn=Depends(get_conn)):
    return _run(request, conn, cc_id, lambda: ledger.set_cost_center_hidden(conn, cc_id, True),
                "cc_saved")


@router.post("/cost-centers/{cc_id:int}/show")
async def show(request: Request, cc_id: int, conn=Depends(get_conn)):
    return _run(request, conn, cc_id, lambda: ledger.set_cost_center_hidden(conn, cc_id, False),
                "cc_saved")


@router.post("/cost-centers/{cc_id:int}/delete")
async def delete(request: Request, cc_id: int, conn=Depends(get_conn)):
    return _run(request, conn, cc_id, lambda: ledger.delete_cost_center(conn, cc_id),
                "cc_deleted")
