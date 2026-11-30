"""Verbuchen-Seite (#83): "Wofür?", Kostenstelle, Mitglied, Aufteilen, Merken, Aufheben.

Die Regeln prüft die Fachschicht (verbuchen, ledger, matching); hier nur Eingaben lesen,
Seite zeigen, committen oder zurückrollen. Nach dem Speichern zurück zur Liste (next) oder
zum nächsten neuen Umsatz derselben gefilterten Liste. Keine IBAN, kein Name in URLs.
"""
import re
from urllib.parse import parse_qsl, quote, urlsplit

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from kassivo import ledger, matching, periods, remember, verbuchen
from kassivo.iban import mask_iban, normalize_iban
from kassivo.members import list_members
from kassivo.web.common import check_id, get_conn, parse_id, render, safe_next, with_note
from kassivo.web.transactions_routes import _casefold_fn, _where, resolve_filters

router = APIRouter()
EXTRA_ROWS = 2
MORE_ROWS = 3
MAX_ROWS = 50
_ROW_KEY = re.compile(r"(account|amount|cc)_([0-9]{1,2})", re.ASCII)
KIND_GROUP = {"income": "Einnahmen (Ertragskonten)", "expense": "Ausgaben (Aufwandskonten)"}


def _tx(conn, tx_id: int):
    check_id(tx_id)
    row = conn.execute('select * from "transaction" where id = ?', (tx_id,)).fetchone()
    if row is None:
        raise HTTPException(404)
    return row


def _cents_text(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    return f"{sign}{abs(cents) // 100},{abs(cents) % 100:02d}"


def _choices(conn, tx, current: list[dict]):
    """Kontengruppen (zur Richtung passende Art zuerst), Kostenstellen, erlaubte IDs.
    Ausgeblendete Konten und Kostenstellen der aktuellen Buchung erscheinen zusätzlich."""
    order = ("income", "expense") if tx["amount_cents"] > 0 else ("expense", "income")
    groups, allowed = [], set()
    for kind in order:
        items = [{"id": a["id"], "name": ledger.account_label(a)}
                 for a in ledger.list_accounts(conn, visible_only=True, kinds=(kind,))]
        allowed |= {a["id"] for a in items}
        groups.append({"label": KIND_GROUP[kind], "items": items})
    extra_ids = [p["account_id"] for p in current if p["account_id"] not in allowed]
    if extra_ids:
        marks = ",".join("?" * len(extra_ids))
        items = [{"id": a["id"], "name": ledger.account_label(a) + " (ausgeblendet)"}
                 for a in conn.execute(f"select id, number, name from ledger_account"
                                       f" where id in ({marks})", extra_ids)]
        allowed |= {a["id"] for a in items}
        groups.append({"label": "Ausgeblendet", "items": items})
    ccs = [{"id": c["id"], "name": c["name"]}
           for c in ledger.list_cost_centers(conn, visible_only=True)]
    shown = {c["id"] for c in ccs}
    for p in current:
        cc = p["cost_center_id"]
        if cc is not None and cc not in shown:
            row = conn.execute("select name from cost_center where id = ?", (cc,)).fetchone()
            if row is not None:
                ccs.append({"id": cc, "name": row["name"] + " (ausgeblendet)"})
                shown.add(cc)
    return groups, allowed, ccs, shown


def _initial_rows(conn, tx, current: list[dict]) -> list[dict]:
    if current:
        return [{"account": str(p["account_id"]), "amount": _cents_text(p["cents"]),
                 "cc": "" if p["cost_center_id"] is None else str(p["cost_center_id"])}
                for p in current]
    hint = remember.lookup(conn, tx)
    if hint is not None and not hint["account_hidden"]:
        cc = hint["cost_center_id"] if not hint["cc_hidden"] else None
        return [{"account": str(hint["account_id"]), "amount": "",
                 "cc": "" if cc is None else str(cc)}]
    return [{"account": "", "amount": "", "cc": ""}]


def _pad(rows: list[dict], extra: int, more: bool = False) -> list[dict]:
    """Leere Zeilen anhängen: bis extra leere da sind, bei "Weitere Zeilen" immer extra neue."""
    rows = [dict(r) for r in rows][:MAX_ROWS]
    empties = 0 if more else sum(1 for r in rows if not any(r.values()))
    rows += [{"account": "", "amount": "", "cc": ""}
             for _ in range(max(0, extra - empties))]
    return rows[:MAX_ROWS]


STALE = ("Dieser Umsatz wurde inzwischen geändert (in einem anderen Fenster oder Tab). "
         "Bitte die Seite neu laden und prüfen. Es wurde nichts gespeichert.")
WHY_NOTE = {None: "booked", verbuchen.NOT_REMEMBERED_MEMBER: "booked_member",
            verbuchen.NOT_REMEMBERED_SPLIT: "booked_split",
            verbuchen.NOT_REMEMBERED_SAME: "booked_same"}


def _state(conn, tx) -> str:
    """Stand beim Laden (#83, I2): gültige Buchung, Mitglied, "— keins —". Ein Formular mit
    anderem Stand stammt aus einem veralteten Fenster und speichert nichts."""
    pid = ledger.valid_posting_id(conn, tx["id"])
    return f"{pid or 0}:{tx['member_id'] or 0}:{1 if tx['no_member'] else 0}"


def _page(request, conn, tx, nxt: str, *, status=200, rows=None, errors=None,
          member_value=None, remember_on=None, extra=EXTRA_ROWS, more=False, state=None):
    current = verbuchen.current_parts(conn, tx["id"])
    groups, _allowed, ccs, _shown = _choices(conn, tx, current)
    booked = ledger.valid_posting_id(conn, tx["id"]) is not None
    lock = None if tx["amount_cents"] == 0 else ledger.lock_reason(conn, tx["booking_date"])
    status_key = conn.execute(f'select {verbuchen.STATUS} from "transaction" t where t.id = ?',
                              (tx["id"],)).fetchone()[0]
    iban = normalize_iban(tx["cp_iban"])
    member_payer = verbuchen.member_payer(conn, tx)
    if remember_on is None:  # bei Mitgliedern nicht vorausgewählt (#83, C1)
        remember_on = not member_payer
    return render(
        request, "book.html", status, tx=tx, iban=mask_iban(iban) if iban else "",
        status_key=status_key, status_text=verbuchen.STATUS_TEXT,
        check=verbuchen.reason(conn, tx), lock=lock, booked=booked,
        can_unbook=booked and periods.is_open(conn, tx["booking_date"]),
        groups=groups, ccs=ccs,
        rows=_pad(rows if rows is not None else _initial_rows(conn, tx, current), extra,
                  more),
        members=list_members(conn) if tx["amount_cents"] > 0 else [],
        member_value=tx["member_id"] if member_value is None else member_value,
        remember_on=remember_on, member_payer=member_payer,
        history=verbuchen.history(conn, tx["id"]), errors=errors or [],
        next_value=safe_next(nxt), state=state or _state(conn, tx),
    )


@router.get("/transactions/{tx_id:int}/book")
async def book_form(request: Request, tx_id: int, conn=Depends(get_conn)):
    tx = _tx(conn, tx_id)
    return _page(request, conn, tx, request.query_params.get("next", ""))


def _form_rows(form) -> tuple[list[dict], bool]:
    raw: dict[int, dict] = {}
    for key, value in form.multi_items():
        m = _ROW_KEY.fullmatch(key)
        if m and isinstance(value, str):
            raw.setdefault(int(m[2]), {"account": "", "amount": "", "cc": ""})[m[1]] = \
                value.strip()[:40]
    return [raw[i] for i in sorted(raw)], len(raw) > MAX_ROWS


def _next_new(conn, nxt: str, tx_id: int) -> int | None:
    """Nächster neuer Umsatz der Liste nxt (nach tx in Listenreihenfolge, sonst von oben)."""
    parts = urlsplit(nxt)
    if parts.path == "/unmatched":
        ids = [r["id"] for r in matching.unmatched(conn)]
        status = dict(conn.execute(f'select t.id, {verbuchen.STATUS} from "transaction" t'
                                   " where t.amount_cents > 0").fetchall())
        ids = [i for i in ids if status.get(i) == verbuchen.NEW]
        after = ids[ids.index(tx_id) + 1:] if tx_id in ids else ids
        rest = [i for i in after + ids if i != tx_id]
        return rest[0] if rest else None
    if parts.path != "/transactions":
        return None
    f, _period, err = resolve_filters(conn, dict(parse_qsl(parts.query)))
    if err:
        return None
    _casefold_fn(conn)
    where, params = _where({**f, "status": verbuchen.NEW})
    glue = " and " if where else " where "
    me = conn.execute('select booking_date from "transaction" where id = ?', (tx_id,)).fetchone()
    row = conn.execute(
        f'select t.id from "transaction" t{where}{glue}(t.booking_date < ?'
        " or (t.booking_date = ? and t.id < ?)) order by t.booking_date desc, t.id desc limit 1",
        params + [me[0], me[0], tx_id]).fetchone()
    if row is None:
        row = conn.execute(f'select t.id from "transaction" t{where}{glue}t.id <> ?'
                           " order by t.booking_date desc, t.id desc limit 1",
                           params + [tx_id]).fetchone()
    return row[0] if row else None


@router.post("/transactions/{tx_id:int}/book")
async def book_submit(request: Request, tx_id: int, conn=Depends(get_conn)):
    tx = _tx(conn, tx_id)
    form = await request.form()

    def text(name: str) -> str:
        value = form.get(name, "")
        return value if isinstance(value, str) else ""

    nxt, action = text("next"), text("action")
    remember_on = text("remember") == "on"
    rows, too_many = _form_rows(form)
    member_shown = text("member_shown") == "1" and tx["amount_cents"] > 0
    member_raw = text("member_id").strip()
    member = parse_id(member_raw) if member_raw else None
    seen = text("state")
    keep = {"rows": rows, "remember_on": remember_on,
            "member_value": member if member_shown else None}
    if action == "more":
        return _page(request, conn, tx, nxt, extra=MORE_ROWS, more=True, state=seen, **keep)
    if too_many:
        return _page(request, conn, tx, nxt, status=422, errors=["Zu viele Zeilen."], **keep)
    if tx["amount_cents"] == 0:
        return _page(request, conn, tx, nxt, status=422,
                     errors=["Betrag 0,00 €: Es gibt nichts zu verbuchen."], **keep)
    lock = ledger.lock_reason(conn, tx["booking_date"])
    if lock is not None:
        return _page(request, conn, tx, nxt, status=422, errors=[lock], **keep)
    if member_shown and member_raw and member is None:
        return _page(request, conn, tx, nxt, status=422, errors=["Unbekanntes Mitglied."],
                     **keep)
    current = verbuchen.current_parts(conn, tx_id)
    _groups, allowed, _ccs, cc_ids = _choices(conn, tx, current)
    parts, errors = verbuchen.parse_rows(tx["amount_cents"], rows, allowed, cc_ids)
    if errors:
        return _page(request, conn, tx, nxt, status=422, errors=errors, state=seen, **keep)
    target_member = member if member_shown else tx["member_id"]
    if seen != _state(conn, tx):
        # Doppelklick: der erste Klick hat schon genau das gespeichert, also wie Erfolg
        if verbuchen.same_as_current(conn, tx_id, parts) and target_member == tx["member_id"]:
            return _done(conn, action, nxt, tx_id, 0, None)
        return _page(request, conn, tx, nxt, status=409, errors=[STALE])
    try:
        _pid, more, why = verbuchen.save(conn, tx_id, parts, remember=remember_on,
                                         member_id=target_member)
        if member_shown and member != tx["member_id"]:
            matching.assign_member(conn, tx_id, member, learn=remember_on)  # committet
        else:
            conn.commit()
    except ValueError as e:  # LedgerError und Fehler der Zuordnung: deutsch, ohne Personendaten
        if conn.in_transaction:
            conn.rollback()
        return _page(request, conn, _tx(conn, tx_id), nxt, status=422, errors=[str(e)],
                     state=seen, **keep)
    return _done(conn, action, nxt, tx_id, more, why)


def _done(conn, action: str, nxt: str, tx_id: int, more: int, why: str | None):
    """Weiterleitung nach dem Speichern; der Hinweis nennt weitere verbuchte Umsätze und
    sagt, warum nichts gemerkt wurde."""
    target = safe_next(nxt)
    code = "booked_more" if more else WHY_NOTE.get(why, "booked")
    if action == "next":
        nid = _next_new(conn, target, tx_id)
        if nid is not None:
            url = f"/transactions/{nid}/book?next={quote(target, safe='')}"
            return RedirectResponse(with_note(url, code, more), status_code=303)
        return RedirectResponse(with_note(target, "all_booked", more), status_code=303)
    return RedirectResponse(with_note(target, code, more), status_code=303)


@router.post("/transactions/{tx_id:int}/unbook")
async def unbook(request: Request, tx_id: int, next: str = Form(""), state: str = Form(""),
                 conn=Depends(get_conn)):
    tx = _tx(conn, tx_id)
    if state != _state(conn, tx):
        if ledger.valid_posting_id(conn, tx_id) is None:  # Doppelklick: schon aufgehoben
            return RedirectResponse(with_note(safe_next(next), "unbooked", 0), status_code=303)
        return _page(request, conn, tx, next, status=409, errors=[STALE])
    try:
        verbuchen.unbook(conn, tx_id)
    except ValueError as e:
        if conn.in_transaction:
            conn.rollback()
        return _page(request, conn, tx, next, status=422, errors=[str(e)])
    conn.commit()
    return RedirectResponse(with_note(safe_next(next), "unbooked", 0), status_code=303)
