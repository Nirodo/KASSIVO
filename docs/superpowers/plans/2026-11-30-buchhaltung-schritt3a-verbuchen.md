# Buchhaltung Schritt 3a: Verbuchen (Issue #83)

**Ziel:** Die Liste "Buchungen" wird eine Umsatzliste mit Status (Neu, Prüfen, Verbucht). Je Zeile führt "Verbuchen" auf eine Seite, auf der man "Wofür?" (Gegenkonto), optional Kostenstelle und Mitglied wählt und auf mehrere Konten aufteilen kann. Ändern und Aufheben laufen über Storno und Neubuchung. Gegenkonto und Kostenstelle werden je Absender und Richtung gemerkt. Das Wort "Kategorie" verschwindet aus der Oberfläche.

**Spec:** `docs/superpowers/specs/2026-11-27-buchhaltung-design.md` (Tägliche Bedienung, Merken, Korrigieren). Entscheidungen aus Schritt 2 (`2026-11-28-buchhaltung-schritt2-kern.md`, E1 bis E15) gelten weiter.

**Nicht in 3a:** Buchen von Hand ohne Umsatz (#1), Beitragstabelle, Berichte. Kostenstellen-Verwaltung siehe E9.

## Global Constraints

- Geld in Cent als Integer. Bankumsätze werden nie geändert oder gelöscht. Buchungen sind unveränderlich; Ändern = Storno + neue Buchung (`ledger.book_tx`), Aufheben = Storno (`ledger.unbook_tx`).
- Regeln (Sperre, Summe der Teile, ein Konto je Aufteilung) prüft die Fachschicht, nicht nur die Oberfläche.
- Keine IBAN, kein Name, kein Verwendungszweck in URLs, Logs oder Fehlermeldungen. IBAN nur maskiert.
- Schreibende Routen: Origin-Prüfung (Middleware), 303 nach Erfolg, Rücksprung nur über `safe_next`.
- Kein Inline-Skript, kein Inline-Style, keine Seite braucht JavaScript.
- Tests nur mit erfundenen Daten in `tmp_path` oder `:memory:`.

## Entscheidungen

### E1: Status wird abgeleitet, nicht gespeichert
Status je Umsatz aus vorhandenen Daten (SQL-Baustein `verbuchen.STATUS`, Alias `t`):
- **Prüfen**, wenn ein Grund vorliegt: Betrag 0,00 €; nicht verbucht und gesperrt (E2); auf "Beiträge" verbucht, Eingang, ohne Mitglied und ohne "— keins —".
- sonst **Verbucht**, wenn eine gültige Buchung besteht; sonst **Neu**.
Den Grund nennt `verbuchen.reason()` in Worten. Verworfen: Statusspalte am Umsatz (veränderlicher Zweitstand neben dem Journal, kann auseinanderlaufen) und eine Tabelle "geprüft" (in 3a nicht nötig).

### E2: Sperrgrund in der Fachschicht
`ledger.lock_reason(conn, booking_date)` liefert einen deutschen Satz oder None: Datum vor dem Neustart (`restart_month`, Geld steckt im Eröffnungsbestand) oder in einer abgeschlossenen Periode. `book_tx` lehnt gesperrte Umsätze mit genau diesem Satz ab; `apply_rules`, `book_fees_if_unbooked` und das Gemerkte (E3) überspringen sie still. Begründung: Beim Neustart bleibt das Jahr des Neustarts offen, wenn er nicht am 1.1. liegt; ein erneut importierter alter Auszug würde sonst verbucht und doppelt gezählt. Storno einer alten Buchung bleibt möglich, solange die Periode offen ist.

### E3: Gemerktes Konto in neuer Tabelle (Schema 6), Mitglied bleibt in `member_iban`
```
remembered_booking(id integer primary key,
  direction text not null check(direction in ('in','out')),
  key_kind text not null check(key_kind in ('iban','name')),
  key text not null check(length(key) between 1 and 200),
  label text,  -- Anzeige bei key_kind 'name'
  account_id integer not null references ledger_account(id) on delete cascade,
  cost_center_id integer references cost_center(id) on delete set null,
  unique(direction, key_kind, key))
```
Schlüssel: normalisierte IBAN; ohne IBAN der Name (Leerraum zusammengefasst, `casefold`). Letzte Entscheidung gilt (upsert). Gemerkt wird nur bei genau einer Zeile; eine Aufteilung lässt das Gemerkte unverändert.
Mitglieder bleiben in `member_iban` (IBAN, nur Eingänge), mit allen Regeln aus Schritt 1 ("zahlt für mehrere", Eltern-IBAN). Mitglieder werden **nicht** über den Namen gemerkt: Namen sind nicht eindeutig, eine falsche automatische Zuordnung verfälscht das Beitragsraster. Abweichung von der Spec, im Bericht genannt.
Migration 6 legt nur die Tabelle an; `member_iban` bleibt bitgleich (gelernte Daten verlustfrei). `KEEP_TABLES` bekommt `remembered_booking` (nach `cost_center`), Reset-Zählung "Gemerkte Konten". Löschen eines Kontos löscht sein Gemerktes (Kaskade), Löschen einer Kostenstelle leert sie im Gemerkten.
Verworfen: `member_iban` in eine gemeinsame Tabelle überführen (Umbau des heikelsten Codes, viele Tests, kein Nutzen für 3a); Spalten an `posting_rule` (Regeln sind Textsuche mit Priorität, Gemerktes ist ein exakter Schlüssel mit "letzte gilt").

### E4: Aufteilen ohne Skript
Formularzeilen `account_N`, `amount_N`, `cc_N`. Beträge in Richtung des Umsatzes (ein Eingang von 100 teilt sich in 60 und 40); ein Minus heißt Gegenrichtung (z. B. abgezogene Gebühr). Genau eine Zeile mit leerem Betrag = ganzer Betrag. Summe muss exakt stimmen, sonst Fehler mit Restbetrag. Knopf "Weitere Zeilen" zeigt drei leere Zeilen mehr, ohne zu speichern. Höchstens 50 Zeilen. Auswahl: sichtbare Ertrags- und Aufwandskonten, die zur Richtung passende Art zuerst; ein ausgeblendetes Konto der aktuellen Buchung erscheint als "(ausgeblendet)".

### E5: Ablauf beim Speichern
`verbuchen.save(conn, tx_id, parts, remember)` ohne Commit: Sperre prüfen, `book_tx(source='manual')` (gleiche Buchung = nichts schreiben, doppelt gesendetes Formular bleibt folgenlos), bei `remember` und einer Zeile merken und dasselbe sofort auf weitere **neue** Umsätze desselben Schlüssels und derselben Richtung anwenden. Danach in der Route: Mitglied geändert → `matching.assign_member(learn=remember)` (committet alles oder rollt alles zurück), sonst `commit`.
"Speichern" führt zurück zur Liste (`next`), "Speichern und nächster" zum nächsten neuen Umsatz derselben gefilterten Liste (Reihenfolge der Liste, danach von oben), sonst zur Liste mit Hinweis.

### E6: Korrigieren
Verbuchte Umsätze zeigen "Ändern" statt "Verbuchen"; dieselbe Seite. "Buchung aufheben" storniert (Umsatz wird wieder Neu). Stornierte frühere Buchungen stehen ausgeblendet in einem aufklappbaren Bereich der Seite. Gesperrte Umsätze zeigen den Grund und kein Formular.

### E7: Import
Reihenfolge: Umsätze schreiben → Gemerktes (`source='import'`) → Regeln (nur Ungebuchtes) → Mitglieder. "Gemerktes geht vor Regeln". Gemerktes auf ausgeblendetem Konto ruht; ausgeblendete Kostenstelle entfällt.

### E8: Liste
Voreinstellung ist die aktive Periode (ohne `year` und `period`); "Alle Perioden" = `year=all`. Neuer Filter `status` (neu, pruefen, verbucht) mit Zählern als Links. Spalten: Datum, Gegenpartei, Zweck, Betrag, Status (Marke mit Wort, Grund als Hinweis), Wofür, Mitglied, Verteilung, Aktion. Filter "Wofür" statt "Kategorie" ("Nicht verbucht" statt "Ohne Kategorie").

### E9: Kostenstellen-Verwaltung (kleinste Form)
Heute gibt es keine Oberfläche zum Anlegen von Kostenstellen; die Auswahl wäre leer. Neue Seite `/cost-centers` (Konten → Kostenstellen): anlegen, umbenennen, ausblenden/einblenden, unbenutzte löschen, nur über die vorhandenen Funktionen in `ledger.py`.

### E10: Wort "Kategorie"
Aus allen Seiten entfernt ("Wofür", "Konto", "nicht verbucht"). Interne Namen (`/transactions/{id}/category`, Parameter `category`) bleiben, damit Lesezeichen und Tests gelten. Wiki und README nur dort korrigiert, wo sie jetzt Falsches sagen.

## Dateien und Schnittstellen

- `db.py`: `_migrate_to_6`, `SCHEMA_VERSION = 6`.
- `ledger.py`: `lock_reason(conn, day) -> str | None`; `book_tx` prüft sie; `book_fees_if_unbooked` überspringt.
- `remember.py` (neu): `key_of(cp_iban, cp_name) -> (kind, key, label) | None`, `learn(conn, tx_id, account_id, cc_id)`, `lookup(conn, tx_row) -> Row | None`, `apply(conn, tx_ids, *, source) -> int`, `entries(conn)`, `entry_check(row)`, `update(conn, id, check, account_id, cc_id)`, `forget(conn, id, check)`.
- `verbuchen.py` (neu): `STATUS`, `STATUS_TEXT`, `reason(conn, tx) -> str | None`, `parse_rows(amount, rows) -> (parts, errors)`, `save(conn, tx_id, parts, *, remember) -> int`, `current_parts(conn, tx_id)`, `history(conn, tx_id)`.
- `categories.py`: `apply_rules` überspringt Gesperrtes. `ingest.py`: E7.
- `restore.py`: `KEEP_TABLES`. `web/reset_routes.py`: `COUNTS`.
- `web/transactions_routes.py`: Liste (E8), `GET/POST /transactions/{id}/book`, `POST /transactions/{id}/unbook`.
- `web/zuordnungen_routes.py`: Abschnitt "Konto und Kostenstelle", `POST /zuordnungen/konto/{id}`, `POST /zuordnungen/konto/{id}/forget` (id + Prüfwert).
- `web/cost_centers_routes.py` (neu), Templates `book.html`, `cost_centers.html`; `_nav.html`, `style.css` (drei Statusfarben).

## Testfälle (Auszug)

- Migration 6: Tabelle da, `member_iban` unverändert; Backup v5 wird eingespielt und umgestellt; `test_every_table_is_classified` grün; Neu anfangen behält Gemerktes.
- Sperre: abgeschlossene Periode, vor Neustart (Jahr offen), 0 €: `book_tx` lehnt ab, Regeln und Beiträge überspringen, Storno einer offenen alten Buchung geht.
- Status: Neu, Verbucht, Prüfen je Grund; Filter und Zähler.
- Aufteilen: 60+40=100; Summe falsch (Restbetrag genannt); 0 in einer Zeile; Minus-Zeile; Rundung "10,005" abgelehnt; doppeltes Konto; leerer Betrag bei einer Zeile; zwei leere Beträge; Betrag ohne Konto; Ausgang mit negativem Umsatz.
- Doppelt gesendetes Formular: eine Buchung, kein Storno. Ändern: Storno + neu, Summe Bank unverändert. Aufheben: Status Neu.
- Merken: IBAN-Schlüssel, Name-Schlüssel (Groß/Klein, Leerraum), Eingang und Ausgang getrennt, letzte gilt, Aufteilung merkt nicht, Haken aus merkt nicht, weitere neue Umsätze werden verbucht, verbuchte bleiben.
- Import: Gemerktes vor Regel; ausgeblendetes Konto ruht; gesperrt bleibt Neu.
- Web: Status-Marken mit Wort, Voreinstellung aktive Periode, "Speichern und nächster", gesperrter Umsatz zeigt Grund ohne Formular, fremde Origin 403, unbekannter Umsatz 404, veralteter Prüfwert auf `/zuordnungen` 404 mit Text, volle IBAN nie im HTML, kein "Kategorie" in Seiten außerhalb des Wikis.
- Kostenstellen: anlegen, doppelter Name, umbenennen, ausblenden, benutzte nicht löschbar.
