"""Kontostände der Geldkonten und Eröffnungsbestand (E11).

Der Stand ist immer die Summe der Buchungen (ledger.money_accounts); hier wird nichts
gerechnet außer Summen für die Anzeige. Eröffnungsbestand ändern heißt Storno und neue
Buchung (ledger.set_opening). Der Vergleich mit dem Kontoauszug ist "laut Umsätzen":
Eröffnungsbestand plus alle importierten Umsätze bis zum Stichtag."""
from datetime import date

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from kassivo import ledger, periods
from kassivo.iban import mask_iban
from kassivo.money import parse_cents
from kassivo.overview import money_totals
from kassivo.web.common import get_conn, get_today, render
from kassivo.web.periods_routes import parse_day

router = APIRouter()

MAX_OPENING_CENTS = 10_000_000_000  # Eingabegrenze ±100.000.000,00 €
E_AMOUNT = ("Bitte einen Betrag wie 1.234,56 oder -12,50 eingeben"
            " (höchstens 100.000.000,00 €).")
E_ACCOUNT = "Einen Eröffnungsbestand tragen Sie hier nur für sichtbare Aktivkonten ein."
E_NO_ACCOUNT = "Das Konto gibt es nicht (mehr)."


def _amount(text: str) -> int:
    text = (text or "").strip()
    if not text:
        return 0
    try:
        cents = parse_cents(text)
    except ValueError:
        raise ledger.LedgerError(E_AMOUNT) from None
    if abs(cents) > MAX_OPENING_CENTS:
        raise ledger.LedgerError(E_AMOUNT)
    return cents


def _input(cents: int) -> str:
    """Cent als Eingabetext "1234,56" (ohne Tausenderpunkt, mit Minus)."""
    sign = "-" if cents < 0 else ""
    return f"{sign}{abs(cents) // 100},{abs(cents) % 100:02d}"


def _page(request, conn, today: date, status=200, error=None, values=None, form=""):
    active = periods.get_active(conn, today)
    rows = periods.list_periods(conn)
    if active is None:
        until, running, end = today.isoformat(), True, None
    else:
        running = active["start_date"] <= today.isoformat() <= active["end_date"]
        end = active["end_date"]
        until = today.isoformat() if running else end
    items = ledger.money_accounts(conn, until)
    later = ({i["id"]: i["booked_cents"] for i in ledger.money_accounts(conn, end)}
             if running and end else {})
    ibans = {r["id"]: r["iban"] for r in conn.execute("select id, iban from account")}
    bank_of = {r["id"]: r["bank_account_id"] for r in ledger.list_accounts(conn)}
    default_day = rows[0]["start_date"] if rows else today.isoformat()
    cards = []
    for i in items:
        c = dict(i, label=ledger.account_label(i))
        bank = bank_of.get(i["id"])
        c["bank"] = mask_iban(ibans[bank]) if bank is not None else None
        c["at_end"] = later.get(i["id"])
        c["before_opening"] = 0
        if bank is not None and i["opening_day"]:
            c["before_opening"] = conn.execute(
                'select count(*) from "transaction" where account_id = ? and booking_date < ?',
                (bank, i["opening_day"])).fetchone()[0]
        c["amount_input"] = _input(i["opening_cents"]) if i["opening_day"] else ""
        c["day_input"] = i["opening_day"] or default_day
        cards.append(c)
    return render(
        request, "balances.html", status, cards=cards, total=money_totals(items),
        active=active, running=running, until=until, end=end,
        errors=[error] if error else [], values=values or {}, form=form,
        ok="Eröffnungsbestand gespeichert." if not error
        and request.query_params.get("ok") == "opening" else None,
    )


@router.get("/balances")
async def balances_page(request: Request, conn=Depends(get_conn),
                        today: date = Depends(get_today)):
    return _page(request, conn, today)


@router.post("/balances/{account_id:int}/opening")
async def opening_set(request: Request, account_id: int, amount: str = Form(""),
                      day: str = Form(""), conn=Depends(get_conn),
                      today: date = Depends(get_today)):
    row = next((a for a in ledger.list_accounts(conn) if a["id"] == account_id), None)
    if row is None:
        return render(request, "error.html", 404, message=E_NO_ACCOUNT,
                      back="/balances", back_label="Zu den Kontoständen")
    values = {"amount": amount, "day": day}
    try:
        if row["kind"] != "asset" or row["hidden"]:
            raise ledger.LedgerError(E_ACCOUNT)
        cents = _amount(amount)
        # 0 heißt entfernen: dann braucht es kein Datum
        iso = parse_day(day).isoformat() if cents else today.isoformat()
        ledger.set_opening(conn, account_id, cents, iso)
    except (ledger.LedgerError, periods.PeriodError) as e:  # deutsch, ohne Personendaten
        conn.rollback()
        return _page(request, conn, today, 422, str(e), values, f"opening-{account_id}")
    conn.commit()
    return RedirectResponse("/balances?ok=opening", status_code=303)
