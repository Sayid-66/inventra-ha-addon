# Einfrierdaten und WP45-Chargen

Die Lagerortart (`FREEZER`, `FRIDGE`, `PANTRY`) steuert die Übergänge. `event_timestamp` bleibt das ursprüngliche Erfassungsdatum in Epoch-Millisekunden. `stored_at` ist das Einfrierdatum und nur bei `FROZEN_BY_ME` relevant; es ersetzt niemals ein unbekanntes Datum durch das Erfassungsdatum.

- Einkauf im Gefrierort: `FROZEN_BY_ME` setzt `stored_at=freezeDate ?? timestamp`; `BOUGHT_FROZEN` und das bei alten Clients fehlende Feld (`FROZEN_UNKNOWN`) setzen `stored_at=NULL`. Außerhalb: `FRESH`.
- Umlagern Nicht-FREEZER → FREEZER: `FROZEN_BY_ME`, Einfrierdatum = Umlagerungszeit. Vorhandenes `thawed_at` bleibt als Hinweis auf erneutes Einfrieren erhalten.
- FREEZER → FREEZER: Status und Datumsfelder unverändert. FREEZER → Nicht-FREEZER: Bei gefrorenen Chargen wechselt der Status auf `FRESH`, `stored_at` wird gelöscht und `thawed_at` auf die Umlagerungszeit gesetzt. Bereits frische Chargen bleiben unverändert. Sonstige Ortswechsel verändern die Felder nicht.
- Bestand nach oben korrigieren: mit `batchId` Status der Charge erben; ohne Charge neue Charge, im Gefrierort `FROZEN_UNKNOWN` mit `stored_at=NULL`, sonst `FRESH`.
- Chargen werden nur bei gleichen Produkt-/Orts-/Bestands- und Datums-/Statusmerkmalen zusammengeführt; ein Minimum zweier Einfrierdaten wird nicht mehr gebildet.

Chargenanpassungen auf `FROZEN_BY_ME` benötigen `freezeDate`, auch beim Ändern des Einfrierdatums. Das Datum muss >= 0 und <= Serverzeit sein. Nur Einkäufe gestatten bis zu fünf Minuten Uhrabweichung: ein ausdrückliches Datum darf weder nach `timestamp` noch nach Serverzeit + 300000 ms liegen. Für andere Gefrierstatus darf kein Einfrierdatum gesendet werden. MHD und Verbrauchsdatum werden über `dateKind` unterschieden.

## Migration und Synchronisierung

Alembic `0013_wp45_batch_state` ergänzt Lagerortart, Chargenstatus, Auftaumarker, Datumsart und Produktregel. Bestehende Gefrierchargen ohne Einfrierdatum oder mit `stored_at == event_timestamp` werden `FROZEN_UNKNOWN`, das Datum wird gelöscht. Ein abweichendes belegtes Umlagerungsdatum bleibt als `FROZEN_BY_ME` erhalten. Nicht-Gefrierchargen werden `FRESH`; `thawed_at` ist beim Backfill überall null. Auch leere Chargen und gelöschte Produkte erhalten vollständige neue change_log-Snapshots.

Alembic `0014_wp45_event_fields` persistiert die neuen Ereignisfelder. Sync und Snapshot melden `capabilities: ["wp45-batches-v1"]`. Neue Clients senden WP45-Felder nur bei freigeschaltetem Gate. `SYNC_DATA_EPOCH` bleibt 2; der Client fordert zusätzlich den einmaligen WP45-Snapshot-Resync an, bevor die Funktionen aktiv werden.

- Nach einem Adresswechsel warten Buchungen auf den Snapshot. Laufende Delta-Abfragen dürfen die neue Verbindung nicht freigeben oder deren Sync-Stand überschreiben.
- Bei anderer oder fehlender Server-ID bleiben offene Buchungen zur Prüfung gespeichert. Bei anderer ID entfernt der Snapshot alte Haushaltsdaten bis auf benötigte Verweise.
- Bei deaktivierten Chargenfunktionen bleiben Buchungen mit WP45-Feldern unverändert zur Prüfung gespeichert.

## Einmalige Korrektur alten Gefrierbestands

Vorher eine Datenbanksicherung erstellen. Das Skript `scripts/mark_freezer_stock_freezing_unknown.py` arbeitet auf einer bestehenden Datenbank:

```sh
python3 scripts/mark_freezer_stock_freezing_unknown.py /data/inventra.db --dry-run --entered-before 2026-10-05T00:00:00+00:00
python3 scripts/mark_freezer_stock_freezing_unknown.py /data/inventra.db --confirm --entered-before 2026-10-05T00:00:00+00:00
```

Den Stichtag bewusst wählen: Er betrifft nur positiven Restbestand in Lagerorten mit `kind=FREEZER`, dessen `event_timestamp` und nicht-null `stored_at` beide strikt davor liegen. Der ISO-Zeitpunkt muss eine Zeitzone enthalten. Umgelagerte Chargen sind eingeschlossen; der Betreiber entscheidet, ob deren Datum verlässlich ist. Bestand ab dem Stichtag, andere Lagerortarten und bereits unbekannte Daten bleiben erhalten.

Dry-run öffnet die Datenbank schreibgeschützt und zeigt Erfassungsdatum, `stored_at`, `relocated` sowie Summen. Confirm serialisiert mit `BEGIN IMMEDIATE`, setzt für passende Chargen `stored_at=NULL` und `freeze_state=FROZEN_UNKNOWN` und schreibt je Charge ein vollständiges Batch-UPDATE in einer gemeinsamen Revision. Fremdschlüssel werden vor dem Commit geprüft; das Skript erstellt oder migriert kein Schema. Ohne Treffer endet ein erneuter Lauf erfolgreich mit `nothing to do` und verbraucht keine Revision.


## S10 Review-Korrekturen

0013 wird in-place korrigiert unter der Annahme, dass die Revision noch nicht
veröffentlicht oder auf Live-Daten angewendet wurde. Die Snapshot-Dicts sind in
der Migration eingefroren und werden durch Serializer-Paritätstests abgesichert.
Gelöschte Lagerorte erhalten DELETE mit deletedAt; gelöschte Produkte behalten
UPDATE mit deletedAt. Batches haben kein Löschflag; auch Menge 0 wird erneuert.
Beim Downgrade wird für FROZEN_UNKNOWN ohne stored_at der Zeitstempel eines noch
vorhandenen Einkaufs wiederhergestellt; ohne Einkauf bleibt das Datum NULL.

Das Korrekturskript überspringt Chargen mit ausdrücklich gesetztem freeze_state
im Einkauf sowie Chargen mit irgendeinem batch_adjustment_events-Eintrag.
Stichtag, Dry-run und Confirm behalten ihre bisherige Bedeutung.
