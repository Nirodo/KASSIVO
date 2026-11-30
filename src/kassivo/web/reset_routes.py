"""Einstellungen > Neu anfangen (#65, #67): Datenbank löschen und frisch anlegen.

Zwei Wahlmöglichkeiten, keine vorausgewählt (serverseitig geprüft): "buchungen" löscht nur
Bewegungsdaten und behält die Stammdaten (restore.reset_keep_master, braucht den Monat, ab
dem Beiträge zählen), "alles" legt die Datenbank ganz neu an (restore.reset).

Bestätigung: das Wort LÖSCHEN eintippen (serverseitig geprüft). Vorher legt KASSIVO eine
Sicherheitskopie an; den Austausch übernimmt restore mit denselben Schutzmechanismen
wie das Einspielen einer Sicherung.

Doppeltes Absenden: Das Formular trägt ein zufälliges Kennzeichen. Nach dem Erfolg liegt
dazu im Bereitstellungsordner ein Erledigt-Marker mit Wahl, Zahl der übernommenen
Beitragsmonate und Namen der Sicherheitskopie.
Kommt dasselbe Kennzeichen erneut, wird nichts mehr gelöscht und derselbe Name gemeldet.
Verworfen: einfach erneut ausführen. Das zweite Absenden würde die schon leere Datenbank
sichern und deren Namen melden; der Name der Kopie mit den echten Daten ginge verloren.
"""
import re
import secrets
import stat
import unicodedata

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from kassivo import db, dues, restore
from kassivo.backup import NAME_RE, list_backups
from kassivo.restore import RestoreError
from kassivo.settings import backup_dir
from kassivo.web.backup_routes import E_MEMORY, _backup_dir, _db_path, _staging, _valid_name
from kassivo.web.common import get_conn, parse_month, render

router = APIRouter()
WORD = "LÖSCHEN"
E_WORD = f"Bitte zur Bestätigung das Wort {WORD} eintippen. Es wurde nichts gelöscht."
E_FORM = "Das Formular ist nicht mehr gültig. Bitte die Seite neu laden. Es wurde nichts gelöscht."
E_MODE = ("Bitte wählen: „Nur Buchungen löschen“ oder „Alles löschen“. "
          "Es wurde nichts gelöscht.")
E_START = ("Bitte bei „Beiträge zählen ab“ einen Monat im Format JJJJ-MM angeben. "
           "Es wurde nichts gelöscht.")
MODES = ("buchungen", "alles")
MAX_MARKER = 64
_CARRIED_RE = re.compile(r"[0-9]{1,9}", re.ASCII)
# (Bezeichnung, Tabelle, bleibt bei "Nur Buchungen löschen")
COUNTS = (("Mitglieder", "member", True), ("Mitgliedsarten", "membership_type", True),
          ("Bankkonten", "account", True), ("Konten", "ledger_account", True),
          ("Kontogruppen", "account_group", True), ("Kostenstellen", "cost_center", True),
          ("Gemerkte Absender", "member_iban", True),
          ("Gemerkte Konten", "remembered_booking", True),
          ("Buchungsregeln", "posting_rule", True),
          ("Buchungsperioden", "period", True), ("Umsätze", "transaction", False),
          ("Buchungen", "posting", False), ("Verteilungen", "allocation", False),
          ("Importe", "import_batch", False))


def _counts(conn) -> list[tuple[str, int, bool]]:
    return [(label, conn.execute(f'select count(*) from "{table}"').fetchone()[0], keep)
            for label, table, keep in COUNTS]


def _opening_day(conn) -> str | None:
    """Erster Tag des Neustart-Monats als TT.MM.JJJJ (Datum für den Eröffnungsbestand)."""
    month = db.get_setting(conn, dues.RESTART_KEY)
    return f"01.{month[5:7]}.{month[:4]}" if month and dues._valid_month(month) else None


def _page(request, conn, status=200, error=None, values=None):
    backups = list_backups(_backup_dir(request))
    done = request.query_params.get("done") == "1"
    keep = done and request.query_params.get("mode") == "buchungen"
    return render(request, "settings_reset.html", status, error=error, done=done,
                  done_keep=keep, opening_day=_opening_day(conn) if keep else None,
                  carried=_carried(request.query_params.get("carried", "")) if done else None,
                  safety=_valid_name(request, request.query_params.get("safety", "")) if done
                  else None,
                  counts=_counts(conn), last_backup=backups[0]["stamp"] if backups
                  else None, token=secrets.token_hex(16), word=WORD, values=values or {})


def _page_own_conn(request, status, error, values=None):
    """Nach dem Versuch: eigene, kurze Verbindung (während des Austauschs war keine offen)."""
    conn = db.connect(request.app.state.db_path)
    try:
        return _page(request, conn, status, error, values)
    finally:
        conn.close()


def _carried(text) -> int | None:
    return int(text) if isinstance(text, str) and _CARRIED_RE.fullmatch(text) else None


def _marker(request, token):
    return _staging(request) / f"{token}.done"


def _already_done(request, token) -> tuple[bool, str | None, str | None, int | None]:
    """(erledigt, Name der Sicherheitskopie, Wahl, übernommene Monate). Nur eigene, gültige
    Werte werden übernommen. Inhalt des Markers: "Wahl Monate Name" (Name leer ohne
    Sicherheitskopie, Monate leer bei "alles")."""
    p = _marker(request, token)
    try:
        if not stat.S_ISREG(p.lstat().st_mode):
            return False, None, None, None
        with open(p, "rb") as f:
            raw = f.read(MAX_MARKER + 1)
    except OSError:
        return False, None, None, None
    try:
        mode, carried, name = (raw.decode("ascii").split(" ") + ["", ""])[:3]
    except UnicodeDecodeError:
        return True, None, None, None
    return (True, name if NAME_RE.fullmatch(name) else None,
            mode if mode in MODES else None, _carried(carried))


def _done_url(safety, mode=None, carried=None):
    keep = mode == "buchungen"
    return ("/settings/reset?done=1" + ("&mode=buchungen" if keep else "")
            + (f"&carried={int(carried)}" if keep and carried is not None else "")
            + (f"&safety={safety}" if safety else ""))


@router.get("/settings/reset")
async def reset_page(request: Request, conn=Depends(get_conn)):
    return _page(request, conn)


@router.post("/settings/reset")
async def reset_submit(request: Request, confirm: str = Form(""), token: str = Form(""),
                       mode: str = Form(""), check_start: str = Form("")):
    # Absichtlich ohne get_conn: unter Windows verhindert eine offene Verbindung den Austausch.
    path = _db_path(request)
    if path is None:
        return _page_own_conn(request, 422, E_MEMORY)
    if not restore.TOKEN_RE.fullmatch(token):
        return _page_own_conn(request, 422, E_FORM)
    values = {"mode": mode if mode in MODES else "", "check_start": check_start[:20]}
    if mode not in MODES:
        return _page_own_conn(request, 422, E_MODE, values)
    start = parse_month(check_start) if mode == "buchungen" else None
    if mode == "buchungen" and start is None:
        return _page_own_conn(request, 422, E_START, values)
    if unicodedata.normalize("NFC", confirm.strip()) != WORD:
        return _page_own_conn(request, 422, E_WORD, values)
    done, previous, done_mode, done_carried = _already_done(request, token)
    if done:
        return RedirectResponse(_done_url(previous, done_mode, done_carried), status_code=303)
    carried = None
    try:
        if mode == "buchungen":
            result = restore.reset_keep_master(path, _staging(request), backup_dir(path), start)
            safety, carried = result.safety, result.carried
        else:
            safety = restore.reset(path, _staging(request), backup_dir(path))
    except (RestoreError, db.DatabaseOpenError) as exc:
        return _page_own_conn(request, 422, str(exc), values)
    marker = f"{mode} {'' if carried is None else carried} {safety or ''}"
    try:
        _marker(request, token).write_bytes(marker.encode("ascii"))
    except OSError:
        pass  # nur für doppeltes Absenden; der Neuanfang selbst ist erledigt
    return RedirectResponse(_done_url(safety, mode, carried), status_code=303)
