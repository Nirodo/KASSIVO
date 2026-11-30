"""Umsätze: Liste mit Status, Gegenkonto, Mitglied, Unklar-Liste, Verteilung."""
import re
import sqlite3
from datetime import date
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from kassivo import dues, ledger, matching, periods, verbuchen
from kassivo.iban import normalize_iban
from kassivo.ingest import mask_iban
from kassivo.members import list_members
from kassivo.money import parse_cents
from kassivo.web.common import (
    E_MONTH, MAX_CENTS, MAX_YEAR, MIN_YEAR, check_id, get_conn, parse_id, parse_month,
    render, safe_next, with_note,
)

router = APIRouter()
PAGE_SIZE = 100
MAX_PAGE = 100_000
MAX_Q = 200
EXTRA_ROWS = 3
MAX_ROWS = 200
STATUS_TEXT = {"NONE": "kein Beitrag fällig", "PAID": "bezahlt", "PARTIAL": "teilweise bezahlt",
               "OPEN": "offen", "OVERDUE": "überfällig"}
ALLOC_TEXT = {"proposed": "vorgeschlagen", "confirmed": "bestätigt"}
_ROW_KEY = re.compile(r"(month|amount)_([0-9]{1,3})", re.ASCII)


def _see_other(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def _error(request, message: str, status: int = 422, back="/transactions",
           back_label="Zu den Buchungen"):
    return render(request, "error.html", status, message=message, back=back,
                  back_label=back_label)


def _tx(conn, tx_id: int):
    check_id(tx_id)
    row = conn.execute('select * from "transaction" where id=?', (tx_id,)).fetchone()
    if row is None:
        raise HTTPException(404)
    return row


def _cats(conn, kinds=("income", "expense")):
    """Auswahl „Wofür?“: sichtbare Ertrags- und Aufwandskonten."""
    return [{"id": a["id"], "name": ledger.account_label(a)}
            for a in ledger.list_accounts(conn, visible_only=True, kinds=kinds)]


def _cp(row) -> dict:
    iban = normalize_iban(row["cp_iban"]) if row["cp_iban"] else ""
    return {"tx": row, "iban": mask_iban(iban) if iban else ""}


def _remember_change(request, conn) -> dict | None:
    """Hinweis nach einem Wechsel des gemerkten Mitglieds (#55, Fix-Runde I2).

    Nur aus geprüften IDs: die Zahlung gibt es, ihr Mitglied ist das jetzt
    gemerkte, das vorherige Mitglied gibt es und ist ein anderes. Sonst None,
    dann bleibt der allgemeine Hinweis. Namen und IBAN stehen nie in der URL.
    """
    q = request.query_params
    if q.get("note") not in ("changed", "changed_r"):
        return None
    tx_id, prev = parse_id(q.get("tx", "")), parse_id(q.get("prev", ""))
    if tx_id is None or prev is None:
        return None
    tx = conn.execute('select member_id, cp_iban from "transaction" where id=?',
                      (tx_id,)).fetchone()
    iban = normalize_iban(tx["cp_iban"]) if tx and tx["cp_iban"] else None
    if not iban or tx["member_id"] is None or tx["member_id"] == prev:
        return None
    entry = conn.execute("select rowid as id, iban, member_id from member_iban where iban=?",
                         (iban,)).fetchone()
    if entry is None or entry["member_id"] != tx["member_id"]:
        return None
    names = dict(conn.execute("select id, name from member where id in (?, ?)",
                              (prev, tx["member_id"])).fetchall())
    if prev not in names:
        return None
    raw = q.get("n", "")
    moved = int(raw) if q.get("note") == "changed_r" and re.fullmatch(r"[0-9]{1,7}", raw) else 0
    return {"entry_id": entry["id"], "check": matching.entry_check(entry["iban"]),
            "new_name": names[tx["member_id"]], "prev_name": names[prev], "moved": moved}


# --- Liste -------------------------------------------------------------------

E_PERIOD = "Unbekannte Buchungsperiode im Filter."


STATUSES = tuple(verbuchen.STATUS_TEXT)


def _parse_filters(params) -> tuple[dict, str | None]:
    period = params.get("period", "").strip()
    # mit Periode ohne Jahr: nur die Periodengrenzen gelten
    year = params.get("year", "").strip() or ("all" if period else str(date.today().year))
    category = params.get("category", "").strip()
    q = params.get("q", "").strip()
    kind = params.get("kind", "").strip()
    page = params.get("page", "").strip() or "1"
    proposed = params.get("proposed", "").strip()
    status = params.get("status", "").strip()
    f = {"year": year, "category": category, "q": q, "kind": kind, "proposed": proposed,
         "period": period, "status": status, "page": 1}
    if year != "all" and not (re.fullmatch(r"[0-9]{4}", year)
                              and MIN_YEAR <= int(year) <= MAX_YEAR):
        return f, f"Jahr muss „all“ oder eine Zahl von {MIN_YEAR} bis {MAX_YEAR} sein."
    if period and parse_id(period) is None:
        return f, E_PERIOD
    if category not in ("", "none") and parse_id(category) is None:
        return f, "Ungültiges Konto im Filter „Wofür“."
    if kind not in ("", "in", "out"):
        return f, "Art muss Einnahme, Ausgabe oder leer sein."
    if status not in ("",) + STATUSES:
        return f, "Status muss neu, pruefen, verbucht, gesperrt oder leer sein."
    if proposed not in ("", "1"):
        return f, "Filter für offene Vorschläge muss 1 oder leer sein."
    if len(q) > MAX_Q:
        return f, f"Der Suchtext darf höchstens {MAX_Q} Zeichen lang sein."
    if not re.fullmatch(r"[0-9]{1,6}", page) or not 1 <= int(page) <= MAX_PAGE:
        return f, f"Seite muss eine Zahl von 1 bis {MAX_PAGE} sein."
    f["page"] = int(page)
    return f, None


def _where(f: dict, with_status: bool = True) -> tuple[str, list]:
    """WHERE nur aus festen Fragmenten; Nutzerwerte stehen ausschließlich in params."""
    parts, params = [], []
    if with_status and f.get("status"):
        parts.append(f"{verbuchen.STATUS} = ?")
        params.append(f["status"])
    if f["year"] != "all":
        parts.append("t.booking_date >= ? and t.booking_date < ?")
        params += [f"{int(f['year']):04d}-01-01", f"{int(f['year']) + 1:04d}-01-01"]
    if f.get("bounds"):
        parts.append("t.booking_date between ? and ?")
        params += list(f["bounds"])
    if f["category"] == "none":
        parts.append("not " + ledger.BOOKED)
    elif f["category"]:
        parts.append(ledger.ON_ACCOUNT)
        params.append(int(f["category"]))
    if f["kind"] == "in":
        parts.append("t.amount_cents > 0")
    elif f["kind"] == "out":
        parts.append("t.amount_cents < 0")
    if f["proposed"] == "1":
        parts.append("exists (select 1 from allocation a"
                     " where a.tx_id = t.id and a.status = 'proposed')")
    if f["q"]:
        parts.append("(instr(cf(t.cp_name), ?) > 0 or instr(cf(t.purpose), ?) > 0)")
        params += [f["q"].casefold()] * 2
    return (" where " + " and ".join(parts)) if parts else "", params


def _casefold_fn(conn) -> None:
    conn.create_function("cf", 1, lambda s: s.casefold() if isinstance(s, str) else "",
                         deterministic=True)


def resolve_filters(conn, params) -> tuple[dict, sqlite3.Row | None, str | None]:
    """Filter der Umsatzliste mit Voreinstellung: ohne Jahr und Periode die aktive
    Periode (#83). Auch für "Speichern und nächster" auf der Verbuchen-Seite."""
    f, err = _parse_filters(params)
    if err:
        return f, None, err
    if not params.get("year", "").strip() and not f["period"]:
        active = periods.get_active(conn, date.today())
        if active is not None:
            f["period"], f["year"], f["default"] = str(active["id"]), "all", True
    period_row = None
    if f["period"]:
        period_row = conn.execute("select id, name, start_date, end_date from period"
                                  " where id = ?", (int(f["period"]),)).fetchone()
        if period_row is None:
            return f, None, E_PERIOD
        f["bounds"] = (period_row["start_date"], period_row["end_date"])
    return f, period_row, None


def _counter_text(conn, rows) -> dict[int, str]:
    """Wofür je Umsatz: Kontoname, "aufgeteilt" oder nichts."""
    ids = sorted({r["counter_id"] for r in rows if r["counter_id"] is not None})
    names = {}
    if ids:
        marks = ",".join("?" * len(ids))
        names = {a["id"]: ledger.account_label(a) for a in conn.execute(
            f"select id, number, name from ledger_account where id in ({marks})", ids)}
    out = {}
    for r in rows:
        if r["counter_id"] is not None:
            out[r["id"]] = names.get(r["counter_id"], "")
        elif r["booked"]:
            out[r["id"]] = "aufgeteilt"
    return out


def list_url(f: dict, page: int = 1) -> str:
    """Adresse der Liste mit ausdrücklichen Filtern (auch der Voreinstellung)."""
    base = {k: f[k] for k in ("year", "category", "q", "kind", "proposed", "period", "status")
            if f[k]}
    return "/transactions?" + urlencode({**base, "page": page} if page > 1 else base)


@router.get("/transactions")
async def transactions(request: Request, conn=Depends(get_conn)):
    f, period_row, err = resolve_filters(conn, request.query_params)
    if err:
        return _error(request, err, back="/transactions?year=all")
    _casefold_fn(conn)
    where, params = _where(f)
    count, income, expense = conn.execute(
        "select count(*), coalesce(sum(case when t.amount_cents > 0 then t.amount_cents end), 0),"
        " coalesce(sum(case when t.amount_cents < 0 then t.amount_cents end), 0)"
        f' from "transaction" t{where}', params).fetchone()
    rows = conn.execute(
        f"select t.*, m.name as member_name, {ledger.COUNTER} as counter_id,"
        f' {ledger.BOOKED} as booked, {verbuchen.STATUS} as status from "transaction" t'
        f" left join member m on m.id = t.member_id{where}"
        " order by t.booking_date desc, t.id desc limit ? offset ?",
        params + [PAGE_SIZE, (f["page"] - 1) * PAGE_SIZE]).fetchall()
    where_all, params_all = _where(f, with_status=False)
    by_status = dict(conn.execute(
        f'select {verbuchen.STATUS} as s, count(*) from "transaction" t{where_all} group by s',
        params_all).fetchall())
    status_links = [{"key": k, "text": verbuchen.STATUS_TEXT[k], "n": by_status.get(k, 0),
                     "url": list_url({**f, "status": k}), "current": f["status"] == k}
                    for k in STATUSES]
    pages = max(1, -(-count // PAGE_SIZE))
    reasons = ({r["id"]: dues.review_reason(conn, r["id"]) for r in rows}
               if f["proposed"] == "1" else {})
    checks = {r["id"]: verbuchen.reason(conn, r) for r in rows
              if r["status"] in (verbuchen.CHECK, verbuchen.LOCKED)}
    outside = 0
    if f.get("default") and period_row is not None:  # Hinweis auf Arbeit außerhalb (#83)
        outside = conn.execute(
            f'select count(*) from "transaction" t where {verbuchen.STATUS} in (?, ?)'
            " and (t.booking_date < ? or t.booking_date > ?)",
            (verbuchen.NEW, verbuchen.CHECK, period_row["start_date"],
             period_row["end_date"])).fetchone()[0]
    return render(
        request, "transactions.html", f=f, period=period_row, rows=[_cp(r) for r in rows],
        count=count, income=income, expense=expense, cats=_cats(conn),
        counters=_counter_text(conn, rows), status_text=verbuchen.STATUS_TEXT,
        status_links=status_links, all_status_url=list_url({**f, "status": ""}),
        checks=checks, outside=outside, periods=periods.list_periods(conn),
        members=list_members(conn),
        reasons=reasons, remember_change=_remember_change(request, conn),
        next_url=safe_next(list_url(f, f["page"])), pages=pages,
        prev_url=list_url(f, f["page"] - 1) if f["page"] > 1 else None,
        next_page_url=list_url(f, f["page"] + 1) if f["page"] < pages else None,
    )


@router.get("/unmatched")
async def unmatched(request: Request, conn=Depends(get_conn)):
    return render(request, "unmatched.html", rows=[_cp(r) for r in matching.unmatched(conn)],
                  members=list_members(conn), next_url="/unmatched",
                  remember_change=_remember_change(request, conn))


@router.post("/unmatched/auto")
async def unmatched_auto(conn=Depends(get_conn)):
    """Regeln und Zuordnung erneut anwenden: gelernte und Stamm-IBANs auf "Unklar"."""
    n = matching.auto_assign(conn, [r["id"] for r in matching.unmatched(conn)])
    return _see_other(with_note("/unmatched", "auto", n))


# --- Gegenkonto (Schnellweg ohne Seite) und Mitglied ----------------------------

@router.post("/transactions/{tx_id:int}/category")
async def set_category(request: Request, tx_id: int, category_id: str = Form(""),
                       next: str = Form(""), conn=Depends(get_conn)):
    """Ein Gegenkonto für den ganzen Umsatz (Adresse bleibt für Lesezeichen und Tests).
    Bucht ins Journal; gleiche Auswahl noch einmal schreibt nichts, leer storniert."""
    _tx(conn, tx_id)
    account = None
    if category_id.strip():
        account = parse_id(category_id)
        row = None if account is None else conn.execute(
            "select kind from ledger_account where id=?", (account,)).fetchone()
        if row is None or row["kind"] not in ("income", "expense"):
            return _error(request, "Unbekanntes Konto. Bitte ein Ertrags- oder "
                          "Aufwandskonto wählen.", back=safe_next(next))
    try:
        ledger.set_counter_account(conn, tx_id, account, source="manual")
    except ValueError as e:  # LedgerError, PeriodError: deutsche Meldung ohne Personendaten
        conn.rollback()
        return _error(request, str(e), back=safe_next(next))
    conn.commit()
    return _see_other(safe_next(next))


@router.post("/transactions/{tx_id:int}/member")
async def set_member(request: Request, tx_id: int, member_id: str = Form(""),
                     learn: str = Form(""), next: str = Form(""), conn=Depends(get_conn)):
    _tx(conn, tx_id)
    member = None
    if member_id.strip():
        member = parse_id(member_id)
        if member is None:
            return _error(request, "Unbekanntes Mitglied.", back=safe_next(next))
    learning = learn == "on"
    prev = matching.effective_member(conn, _tx(conn, tx_id)["cp_iban"])
    before = dues.auto_snapshot(conn)
    try:
        learned = matching.assign_member(conn, tx_id, member, learn=learning)
    except ValueError as e:
        return _error(request, str(e), back=safe_next(next))
    moved = dues.count_changed(before, dues.auto_snapshot(conn), exclude=tx_id)
    if learned is None:
        target = safe_next(next)
        return _see_other(with_note(target, "recomputed_other", moved) if moved else target)
    if learned == "multiple":
        return _see_other(with_note(safe_next(next), "ambiguous_r", moved) if moved
                          else with_note(safe_next(next), "ambiguous", 0))
    if learned == "changed":
        # Gemerkt, aber keine weiteren Zahlungen zuordnen (#55): zahlt die
        # Eltern-IBAN für zwei Kinder, würde sonst still alles auf das zuletzt
        # gewählte Kind gebucht. Der Hinweis nennt beide Mitglieder (Namen nur
        # serverseitig aus den IDs, nie in der URL) und bietet "zahlt für mehrere".
        url = (with_note(safe_next(next), "changed_r", moved) if moved
               else with_note(safe_next(next), "changed", 0))
        return _see_other(f"{url}&tx={int(tx_id)}&prev={int(prev)}" if prev else url)
    # Neu oder unverändert gemerkte IBAN gleich auf die übrigen unklaren
    # Zahlungen dieses Absenders anwenden.
    iban = normalize_iban(_tx(conn, tx_id)["cp_iban"])
    others = [r["id"] for r in matching.unmatched(conn)
              if iban and normalize_iban(r["cp_iban"]) == iban]
    n = matching.auto_assign(conn, others)
    target = safe_next(next)
    if n:
        return _see_other(with_note(target, "learned_r", n, moved) if moved
                          else with_note(target, "learned", n))
    return _see_other(with_note(target, "recomputed_other", moved) if moved else target)


# --- Verteilung ----------------------------------------------------------------

def _cents_text(cents: int) -> str:
    return f"{cents // 100},{cents % 100:02d}"


def _alloc_tx(conn, tx_id: int):
    """(Buchung, Mitglied, Fehlertext). 404 nur bei fehlender Buchung."""
    tx = _tx(conn, tx_id)
    if tx["amount_cents"] <= 0:
        return tx, None, "Eine Verteilung gibt es nur für Zahlungseingänge."
    if tx["member_id"] is None:
        return tx, None, "Die Buchung ist keinem Mitglied zugeordnet."
    member = conn.execute("select * from member where id=?", (tx["member_id"],)).fetchone()
    return tx, member, None


def _alloc_page(request, conn, tx, member, status=200, rows=None, errors=None, nxt=""):
    stored = conn.execute(
        "select month, cents, status, source from allocation where tx_id=? order by month, id",
        (tx["id"],)).fetchall()
    by_month = {r["month"]: r for r in stored}
    if rows is None:
        rows = [{"month": r["month"], "amount": _cents_text(r["cents"])} for r in stored]
    rows = [dict(r) for r in rows]
    empties = sum(1 for r in rows if not r["month"] and not r["amount"])
    rows += [{"month": "", "amount": ""} for _ in range(max(0, EXTRA_ROWS - empties))]
    today, total = date.today(), 0
    for r in rows:
        r["alloc"] = ALLOC_TEXT[by_month[r["month"]]["status"]] if r["month"] in by_month else "–"
        r["info"], r["stale"] = None, False
        if parse_month(r["month"]) is not None:
            ms = dues.month_status(conn, member["id"], r["month"].strip(), today)
            r["info"] = {"text": STATUS_TEXT[ms.status], "expected": ms.expected, "paid": ms.paid}
            stored_row = by_month.get(r["month"].strip())
            r["stale"] = (ms.status == "PAID" and stored_row is not None
                          and stored_row["status"] == "proposed")
        try:
            total += parse_cents(r["amount"])
        except ValueError:
            pass
    fee = ledger.fee_cents(conn, tx["id"])  # nur der Anteil auf "Beiträge" zählt (#83)
    return render(request, "allocate.html", status, tx=tx, member=member, rows=rows,
                  stored=stored, total=total, diff=fee - total, fee=fee,
                  errors=errors or [], next_value=safe_next(nxt), cp=_cp(tx),
                  restart=dues.restart_block(conn, tx["booking_date"]))


def _allocate_url(tx_id: int, nxt: str) -> str:
    url = f"/transactions/{tx_id}/allocate"
    safe = safe_next(nxt, "")
    return f"{url}?next={quote(safe, safe='')}" if safe else url


@router.get("/transactions/{tx_id:int}/allocate")
async def allocate_form(request: Request, tx_id: int, conn=Depends(get_conn)):
    tx, member, err = _alloc_tx(conn, tx_id)
    if err:
        return _error(request, err)
    return _alloc_page(request, conn, tx, member, nxt=request.query_params.get("next", ""))


@router.post("/transactions/{tx_id:int}/allocate")
async def allocate_submit(request: Request, tx_id: int, conn=Depends(get_conn)):
    tx, member, err = _alloc_tx(conn, tx_id)
    if err:
        return _error(request, err)
    form = await request.form()
    nxt = form.get("next", "")
    nxt = nxt if isinstance(nxt, str) else ""
    raw: dict[int, dict] = {}
    for key, value in form.multi_items():
        m = _ROW_KEY.fullmatch(key)
        if m and isinstance(value, str):
            raw.setdefault(int(m[2]), {"month": "", "amount": ""})[m[1]] = value.strip()
    if len(raw) > MAX_ROWS:
        return _alloc_page(request, conn, tx, member, 422, [], ["Zu viele Zeilen."], nxt)
    rows = [raw[i] for i in sorted(raw)]
    errors, pairs, seen = [], [], set()
    for n, r in enumerate((r for r in rows if r["month"] or r["amount"]), start=1):
        month = parse_month(r["month"])
        try:
            cents = parse_cents(r["amount"])
        except ValueError:
            cents = None
        if month is None:
            errors.append(f"Zeile {n}: {E_MONTH}")
        if cents is None or not 1 <= cents <= MAX_CENTS:
            errors.append(f"Zeile {n}: Betrag muss zwischen 0,01 und 100.000,00 liegen "
                          "(Format 12,50).")
        if month is not None and month in seen:
            errors.append(f"Zeile {n}: Monat {month} kommt doppelt vor.")
        if month is None or cents is None or not 1 <= cents <= MAX_CENTS:
            continue
        seen.add(month)
        pairs.append((month, cents))
    before = dues.auto_snapshot(conn, tx["member_id"])
    if not errors:
        try:
            dues.confirm_allocations(conn, tx_id, pairs)
        except ValueError as e:
            errors.append(str(e))
    if errors:
        return _alloc_page(request, conn, tx, member, 422, rows, errors, nxt)
    moved = dues.count_changed(before, dues.auto_snapshot(conn, tx["member_id"]), exclude=tx_id)
    target = safe_next(nxt)
    return _see_other(with_note(target, "recomputed_other", moved) if moved else target)


@router.post("/transactions/{tx_id:int}/allocate/propose")
async def allocate_propose(request: Request, tx_id: int, next: str = Form(""),
                           conn=Depends(get_conn)):
    tx, member, err = _alloc_tx(conn, tx_id)
    if err:
        return _error(request, err)
    try:
        dues.propose_allocations(conn, tx_id, auto=False)  # nur Vorschlag, nie bestätigt
    except ValueError as e:
        return _alloc_page(request, conn, tx, member, 422, errors=[str(e)], nxt=next)
    return _see_other(_allocate_url(tx_id, next))


@router.post("/transactions/{tx_id:int}/allocate/clear")
async def allocate_clear(request: Request, tx_id: int, confirm: str = Form(""),
                         next: str = Form(""), conn=Depends(get_conn)):
    tx, member, err = _alloc_tx(conn, tx_id)
    if err:
        return _error(request, err)
    if confirm != "yes":
        return _alloc_page(request, conn, tx, member, 422, nxt=next, errors=[
            "Bitte bestätigen Sie, dass die Verteilung aufgehoben wird."])
    before = dues.auto_snapshot(conn, tx["member_id"])
    try:
        dues.clear_allocations(conn, tx_id)
    except ValueError as e:
        return _alloc_page(request, conn, tx, member, 422, errors=[str(e)], nxt=next)
    moved = dues.count_changed(before, dues.auto_snapshot(conn, tx["member_id"]), exclude=tx_id)
    url = _allocate_url(tx_id, next)
    return _see_other(with_note(url, "recomputed_other", moved) if moved else url)
