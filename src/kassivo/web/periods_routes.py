"""Buchungsperioden (E10, E15): anlegen, ändern, löschen, aktive Periode wählen.

Alle Regeln prüft periods.py (und die Trigger); hier nur Eingaben lesen, Meldungen zeigen
und committen. Abschließen und Übertrag kommen mit einer späteren Version."""
import re
from datetime import date, timedelta

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from kassivo import periods
from kassivo.web.common import get_conn, get_today, parse_date, parse_id, render, safe_next

router = APIRouter()

OK_TEXT = {"created": "Periode angelegt.", "saved": "Periode gespeichert.",
           "deleted": "Periode gelöscht.", "active": "Aktive Periode gewählt."}
E_NO_PERIOD = "Die Periode gibt es nicht (mehr)."
E_CONFIRM = "Bitte das Löschen bestätigen."
E_DATE = "Bitte ein gültiges Datum angeben (TT.MM.JJJJ oder JJJJ-MM-TT)."
_DE_DATE = re.compile(r"([0-9]{1,2})\.([0-9]{1,2})\.([0-9]{4})", re.ASCII)


def parse_day(text: str) -> date:
    """TT.MM.JJJJ oder JJJJ-MM-TT (Jahr 1900 bis 2100), sonst PeriodError."""
    text = (text or "").strip()
    m = _DE_DATE.fullmatch(text)
    if m:
        text = f"{m[3]}-{int(m[2]):02d}-{int(m[1]):02d}"
    d = parse_date(text)
    if d is None:
        raise periods.PeriodError(E_DATE)
    return d


def _shift_year(d: date, years: int) -> date:
    try:
        return d.replace(year=d.year + years)
    except ValueError:  # 29.02. im Folgejahr ohne Schalttag
        return d.replace(year=d.year + years, day=28)


def suggestion(rows, today: date) -> dict:
    """Nächster Zeitraum gleicher Länge nach der letzten Periode. Jahre: "Jahr JJJJ" beim
    Kalenderjahr, sonst "JJJJ/JJ" (Vereinsjahr)."""
    if not rows:
        start, end = date(today.year, 1, 1), date(today.year, 12, 31)
    else:
        s0 = date.fromisoformat(rows[-1]["start_date"])
        e0 = date.fromisoformat(rows[-1]["end_date"])
        start = e0 + timedelta(days=1)
        yearly = _shift_year(s0, 1) == start
        end = _shift_year(e0, 1) if yearly else start + (e0 - s0)
    if (start.month, start.day, end.month, end.day) == (1, 1, 12, 31) and start.year == end.year:
        name = f"Jahr {start.year}"
    elif end.year == start.year + 1 and _shift_year(start, 1) - timedelta(days=1) == end:
        name = f"{start.year}/{end.year % 100:02d}"
    else:
        name = f"Periode ab {start:%d.%m.%Y}"
    return {"name": name, "start": start.isoformat(), "end": end.isoformat()}


def _page(request, conn, today, status=200, error=None, values=None, form=""):
    rows = [dict(r) for r in periods.list_periods(conn)]
    active = periods.get_active(conn, today)
    return render(
        request, "periods.html", status, rows=rows,
        active_id=active["id"] if active else None, suggest=suggestion(rows, today),
        errors=[error] if error else [], values=values or {}, form=form,
        ok=None if error else OK_TEXT.get(request.query_params.get("ok", "")),
    )


def _not_found(request):
    return render(request, "error.html", 404, message=E_NO_PERIOD,
                  back="/periods", back_label="Zu den Buchungsperioden")


def _exists(conn, period_id: int) -> bool:
    return conn.execute("select 1 from period where id = ?", (period_id,)).fetchone() is not None


def _apply(request, conn, today, ok, action, values=None, form=""):
    """Eine Änderung ganz oder gar nicht: bei PeriodError 422 mit Meldung, sonst 303."""
    try:
        action()
    except periods.PeriodError as e:  # deutsche Meldung ohne Personendaten
        conn.rollback()
        return _page(request, conn, today, 422, str(e), values, form)
    conn.commit()
    return RedirectResponse(f"/periods?ok={ok}", status_code=303)


@router.get("/periods")
async def periods_page(request: Request, conn=Depends(get_conn),
                       today: date = Depends(get_today)):
    return _page(request, conn, today)


@router.post("/periods")
async def period_create(request: Request, name: str = Form(""), start: str = Form(""),
                        end: str = Form(""), conn=Depends(get_conn),
                        today: date = Depends(get_today)):
    values = {"name": name, "start": start, "end": end}
    return _apply(request, conn, today, "created", lambda: periods.create_period(
        conn, name, parse_day(start), parse_day(end)), values, "create")


@router.post("/periods/active")
async def period_active(request: Request, period_id: str = Form(""), next: str = Form(""),
                        conn=Depends(get_conn), today: date = Depends(get_today)):
    pid = parse_id(period_id)
    if pid is None:
        return _page(request, conn, today, 422, "Bitte eine Periode aus der Liste wählen.")
    if not _exists(conn, pid):
        return _not_found(request)
    periods.set_active(conn, pid)  # committet
    return RedirectResponse(safe_next(next, "/periods") if next else "/periods?ok=active",
                            status_code=303)


@router.post("/periods/{period_id:int}")
async def period_update(request: Request, period_id: int, name: str = Form(""),
                        start: str = Form(""), end: str = Form(""), conn=Depends(get_conn),
                        today: date = Depends(get_today)):
    if not _exists(conn, period_id):
        return _not_found(request)
    values = {"name": name, "start": start, "end": end}
    return _apply(request, conn, today, "saved", lambda: periods.update_period(
        conn, period_id, name=name, start=parse_day(start), end=parse_day(end)),
        values, f"period-{period_id}")


@router.post("/periods/{period_id:int}/delete")
async def period_delete(request: Request, period_id: int, confirm: str = Form(""),
                        conn=Depends(get_conn), today: date = Depends(get_today)):
    if not _exists(conn, period_id):
        return _not_found(request)
    if confirm != "yes":
        return _page(request, conn, today, 422, E_CONFIRM, form=f"period-{period_id}")

    def action():
        periods.delete_period(conn, period_id)
        # gelöschte aktive Periode: Wahl vergessen (eine neue Periode könnte die ID erben)
        conn.execute("delete from settings where key = ? and value = ?",
                     (periods.ACTIVE_KEY, str(period_id)))
    return _apply(request, conn, today, "deleted", action, form=f"period-{period_id}")
