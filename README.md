# Maschine.py

> **English summary:** Maschine.py is a freight forwarding management program written in Python 3 and SQLite. It is a learning and portfolio project with automated tests (unittest), continuous integration (GitHub Actions) and a safe backup/restore workflow. Documentation and program output are in German.

Verwaltungsprogramm für eine Spedition, geschrieben in Python 3 mit SQLite. Lern- und Portfolioprojekt, begonnen im April 2026 und in aktiver Weiterentwicklung.

## Was das Programm kann

- Fuhrpark (Tabelle `fleet_trucks`) im Hauptprogramm verwalten: anzeigen, LKW hinzufügen, LKW löschen, Last aktualisieren
- Löschen und Ändern prüfen zuerst, ob der LKW existiert; Zahleneingaben werden geprüft
- Kundenverwaltung als eigenes Modul (`kunden_modul_183.py`, Klasse `KundenVerwaltung`): Kunden anlegen und suchen
- Backup mit der SQLite-Backup-API, jedes Backup wird vor der Nutzung geprüft
- Sichere Wiederherstellung (Restore): Backup prüfen, Sicherheitskopie der laufenden Datenbank anlegen, ausdrückliche Bestätigung, Nachprüfung, Rückfall auf den Ausgangszustand bei Fehlern
- Integritätsprüfung der Datenbank

## Qualitätssicherung

- Automatisierte Tests mit `unittest`; die Tests arbeiten mit Testdatenbanken, nicht mit der echten Datenbank
- GitHub Actions prüft bei jedem Push: Syntaxprüfung, Unit-Tests und eine Regressionsprüfung
- Getestet mit Python 3.12 (GitHub Actions) und Python 3.14 (lokal, Ubuntu)

## Ausprobieren

Die Tests sind der einfachste Einstieg, sie erzeugen ihre Testdatenbank selbst. Im Hauptordner des Repositories:

```bash
python3 -m unittest discover -s tests -p "*test*" -v
```

Das Hauptprogramm erwartet die Datenbank `speditions_tresor.db` im Hauptordner. Die echte Datenbank ist nicht Teil des Repositories (`*.db` steht in der `.gitignore`). Wer das Hauptprogramm starten will, braucht eine eigene Datenbank mit der Tabelle `fleet_trucks` (Spalten `id`, `fahrer_in`, `last`):

```bash
python3 02_sqlite_basics/099_hauptprogramm_update.py
```

## Projektstruktur

| Ordner | Inhalt |
|---|---|
| `01_grundlagen` | Grundlagen |
| `02_sqlite_basics` | SQLite-Grundlagen und Hauptprogramm |
| `03_kunden_sql` | Kunden und SQL |
| `04_sql_security` | SQL-Sicherheit |
| `05_backup_restore` | Backup und Restore |
| `06_indexing_performance` | Indizes und Performance |
| `07_locking` | Sperren und Transaktionen |
| `08_wartung` | Wartung und Migrationen |
| `09_logging_export` | Logging und Export |
| `10_metadata_diagnose` | Metadaten und Diagnose |
| `tests` | Automatisierte Tests |

## Status

- Backup und Restore sind überarbeitet und getestet
- In Arbeit: Überarbeitung der Backup-Rotation
- Geplant: Vereinheitlichung der Datenbankverbindungen, Weiterentwicklung der fachlichen Funktionen

## Autor

Valentin Schwarz, Quereinsteiger aus der Transport- und Logistikbranche.
LinkedIn: https://www.linkedin.com/in/valentin-schwarz-126540396/
