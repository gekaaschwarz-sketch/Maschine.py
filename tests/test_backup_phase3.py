import builtins
import contextlib
import errno
import hashlib
import importlib.util
import io
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from tests.helpers import repo_root, copy_script, create_test_db, run_script_in_cwd

# Phase 3: 145_sql_restore.py. Alle Tests arbeiten nur mit temporaeren Test-DBs.
# Die Test-DBs haben nur die Tabelle fleet_trucks, daher wird --pflicht fleet_trucks benutzt.

PFLICHT = "fleet_trucks"
LIVE_NAME = "speditions_tresor.db"
BACKUP_NAME = "speditions_tresor_BACKUP.db"
RESTORE_TMP = LIVE_NAME + ".restore_tmp"
ROLLBACK_TMP = LIVE_NAME + ".rollback_tmp"


def lade_145():
    pfad = repo_root() / "05_backup_restore" / "145_sql_restore.py"
    spec = importlib.util.spec_from_file_location("restore_145", str(pfad))
    modul = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modul)
    return modul


def sha(pfad):
    return hashlib.sha256(Path(pfad).read_bytes()).hexdigest()


def modus(pfad):
    return stat.S_IMODE(os.stat(str(pfad)).st_mode)


@contextlib.contextmanager
def zugriff_wie_normaler_benutzer():
    """Die Tests laufen oft als root, und root ignoriert Dateirechte. Diese Hilfe lehnt os.open() und
    open() auf die Temp-Dateien (.restore_tmp/.rollback_tmp) so ab, wie es das Betriebssystem fuer einen
    normalen Benutzer tut (EACCES): Lesen ohne Lesebit, Schreiben ohne Schreibbit des Eigentuemers.
    Neu anzulegende Dateien (es gibt sie noch nicht) sind nicht betroffen."""
    echtes_os_open = os.open
    echtes_open = builtins.open

    def pruefen(pfad, lesen, schreiben):
        if isinstance(pfad, int):
            return
        text = os.fspath(pfad)
        if not (text.endswith(RESTORE_TMP) or text.endswith(ROLLBACK_TMP)):
            return
        try:
            bits = stat.S_IMODE(os.stat(text).st_mode)
        except OSError:
            return
        if (lesen and not bits & 0o400) or (schreiben and not bits & 0o200):
            raise PermissionError(errno.EACCES, "Permission denied (simuliert)", text)

    def os_open(pfad, flags, mode=0o777, **kwargs):
        zugriff = flags & os.O_ACCMODE
        pruefen(pfad, zugriff in (os.O_RDONLY, os.O_RDWR), zugriff in (os.O_WRONLY, os.O_RDWR))
        return echtes_os_open(pfad, flags, mode, **kwargs)

    def oeffnen(datei, mode="r", *args, **kwargs):
        pruefen(datei, "r" in mode or "+" in mode, any(zeichen in mode for zeichen in "wax+"))
        return echtes_open(datei, mode, *args, **kwargs)

    with mock.patch.object(os, "open", os_open), mock.patch.object(builtins, "open", oeffnen):
        yield


def inhalt(pfad):
    """Schema, Tabellen und alle Zeilen einer DB (nur lesend)."""
    verbindung = sqlite3.connect(Path(pfad).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        schema = verbindung.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall()
        zeilen = {}
        for (name,) in verbindung.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall():
            zeilen[name] = sorted(verbindung.execute(f'SELECT * FROM "{name}"').fetchall())
        return {"schema": schema, "zeilen": zeilen}
    finally:
        verbindung.close()


class Basis(unittest.TestCase):
    """Gemeinsame Hilfen. baue() legt in jedem Aufruf ein frisches Test-Umfeld an."""

    def setUp(self):
        self.m = lade_145()
        wurzel = tempfile.TemporaryDirectory()
        self.addCleanup(wurzel.cleanup)
        self.wurzel = Path(wurzel.name)
        self.ausgabe = ""

    def baue(self, name="arbeit", live_modus=0o700, backup_modus=0o644, ordner_anlegen=True):
        self.tmp = self.wurzel / name
        self.tmp.mkdir()
        self.live = self.tmp / LIVE_NAME
        self.backup = self.tmp / BACKUP_NAME
        self.ordner = self.tmp / "backups"
        create_test_db(str(self.live))
        quelle = sqlite3.connect(str(self.live))
        ziel = sqlite3.connect(str(self.backup))
        try:
            quelle.backup(ziel)
        finally:
            ziel.close()
            quelle.close()
        os.chmod(str(self.backup), backup_modus)
        # Live-DB nach dem Backup veraendern, damit der Restore etwas beweisen muss
        verbindung = sqlite3.connect(str(self.live))
        verbindung.execute("DELETE FROM fleet_trucks WHERE id = 'HH-99'")
        verbindung.commit()
        verbindung.close()
        self.h0 = sha(self.live)  # vor dem chmod lesen: Modus 0000 ist fuer normale Benutzer unlesbar
        self.inhalt_live0 = inhalt(self.live)
        os.chmod(str(self.live), live_modus)
        if ordner_anlegen:
            os.mkdir(str(self.ordner), 0o700)
        self.inhalt_backup = inhalt(self.backup)
        self.h_backup = sha(self.backup)

    def lauf(self, live=None, backup=None, **kw):
        argumente = dict(pflicht=PFLICHT, eingabe=lambda _frage: "JA")
        argumente.update(kw)
        puffer = io.StringIO()
        with contextlib.redirect_stdout(puffer):
            code = self.m.wiederherstellen(
                live if live is not None else self.live,
                backup if backup is not None else self.backup,
                self.ordner,
                **argumente,
            )
        self.ausgabe = puffer.getvalue()
        return code

    def sicherungen(self):
        return sorted(self.ordner.glob("vor_restore_*.db")) if self.ordner.exists() else []

    def kein_rest(self):
        self.assertFalse((self.tmp / RESTORE_TMP).exists(), "restore_tmp liegt noch da")
        self.assertFalse((self.tmp / ROLLBACK_TMP).exists(), "rollback_tmp liegt noch da")

    def live_unveraendert(self):
        self.assertEqual(sha(self.live), self.h0)

    def aufzeichnen(self, stack):
        """Zeichnet Sync-, chmod- und Austausch-Schritte der Reihe nach auf (ruft das Original auf)."""
        self.rec = []
        for name, etikett in (
            ("_sync_datei", "sync_datei"),
            ("_sync_fd", "sync_datei"),
            ("_sync_verzeichnis", "sync_verz"),
            ("_modus_am_fd", "modus"),
            ("_ersetzen", "ersetzen"),
        ):
            original = getattr(self.m, name)

            def wrapper(*args, _o=original, _e=etikett, **kwargs):
                self.rec.append((_e, Path(args[0]).name))
                return _o(*args, **kwargs)

            stack.enter_context(mock.patch.object(self.m, name, wrapper))


class TestRestoreAblauf(Basis):

    def test_erfolg_inhalt_hash_und_rechte(self):
        self.baue()
        self.assertEqual(self.lauf(), 0, self.ausgabe)
        self.assertEqual(inhalt(self.live), self.inhalt_backup)
        sicherungen = self.sicherungen()
        self.assertEqual(len(sicherungen), 1)
        self.assertEqual(sha(sicherungen[0]), self.h0)
        self.assertEqual(inhalt(sicherungen[0]), self.inhalt_live0)
        self.assertEqual(modus(sicherungen[0]), 0o600)
        self.assertEqual(modus(self.live), 0o700)
        self.assertEqual(sha(self.backup), self.h_backup)
        self.assertIn("H0 = H1 = H2 bestanden", self.ausgabe)
        self.assertIn("Sicherheitskopie integrity_check: ok", self.ausgabe)
        self.kein_rest()

    def test_backup_fehlt(self):
        self.baue()
        self.backup.unlink()
        self.assertEqual(self.lauf(), 1, self.ausgabe)
        self.live_unveraendert()
        self.assertEqual(self.sicherungen(), [])

    def test_backup_ungueltig_textdatei(self):
        self.baue()
        self.backup.write_text("das ist keine datenbank")
        self.assertEqual(self.lauf(), 2, self.ausgabe)
        self.live_unveraendert()
        self.assertEqual(self.sicherungen(), [])
        self.kein_rest()

    def test_backup_beschaedigt_abgeschnitten(self):
        self.baue()
        daten = self.backup.read_bytes()
        self.backup.write_bytes(daten[: len(daten) - 100])
        self.assertEqual(self.lauf(), 2, self.ausgabe)
        self.live_unveraendert()
        self.assertEqual(self.sicherungen(), [])

    def test_pflichttabelle_fehlt(self):
        self.baue()
        self.assertEqual(self.lauf(pflicht="fleet_trucks,kunden"), 2, self.ausgabe)
        self.live_unveraendert()
        self.assertEqual(self.sicherungen(), [])

    def test_backup_identisch_mit_live(self):
        self.baue()
        self.assertEqual(self.lauf(backup=self.live), 6, self.ausgabe)
        self.live_unveraendert()
        self.assertEqual(self.sicherungen(), [])

    def test_pruefroutine_fehlt(self):
        self.baue()
        code = self.lauf(pruefskript=self.tmp / "gibt_es_nicht.py")
        self.assertEqual(code, 3, self.ausgabe)
        self.live_unveraendert()

    def test_abbruch_ohne_ja(self):
        self.baue()
        for antwort in ("nein", "", "ja", "JA!", "J"):
            with self.subTest(antwort=antwort):
                self.assertEqual(self.lauf(eingabe=lambda _f, a=antwort: a), 5, self.ausgabe)
                self.live_unveraendert()
                self.assertEqual(self.sicherungen(), [])
                self.kein_rest()

    def test_abbruch_bei_eof(self):
        self.baue()

        def eof(_frage):
            raise EOFError

        self.assertEqual(self.lauf(eingabe=eof), 5, self.ausgabe)
        self.live_unveraendert()
        self.assertEqual(self.sicherungen(), [])

    def test_nur_pruefen_aendert_nichts(self):
        self.baue()

        def nie(_frage):
            raise AssertionError("bei --nur-pruefen darf nicht gefragt werden")

        zeit_vorher = os.stat(str(self.live)).st_mtime_ns
        self.assertEqual(self.lauf(nur_pruefen=True, eingabe=nie), 0, self.ausgabe)
        self.live_unveraendert()
        self.assertEqual(os.stat(str(self.live)).st_mtime_ns, zeit_vorher)
        self.assertEqual(self.sicherungen(), [])
        self.kein_rest()

    def test_beschaedigte_live_db_wird_wiederhergestellt(self):
        self.baue()
        daten = self.live.read_bytes()
        self.live.write_bytes(daten[: len(daten) - 100])
        h_beschaedigt = sha(self.live)
        self.assertEqual(self.lauf(), 0, self.ausgabe)
        sicherungen = self.sicherungen()
        self.assertEqual(len(sicherungen), 1)
        self.assertEqual(sha(sicherungen[0]), h_beschaedigt)
        self.assertRegex(self.ausgabe, r"Sicherheitskopie integrity_check: (FEHLER|nicht lesbar)")
        self.assertIn("H0 = H1 = H2 bestanden", self.ausgabe)
        self.assertEqual(inhalt(self.live), self.inhalt_backup)

    def test_live_datei_kein_sqlite(self):
        self.baue()
        self.live.write_bytes(b"das ist kein sqlite")
        h_alt = sha(self.live)
        self.assertEqual(self.lauf(), 0, self.ausgabe)
        self.assertEqual(sha(self.sicherungen()[0]), h_alt)
        self.assertIn("Sicherheitskopie integrity_check: nicht lesbar", self.ausgabe)
        self.assertEqual(inhalt(self.live), self.inhalt_backup)

    def test_fehlende_live_db_ohne_ja_kein_restore(self):
        self.baue()
        self.live.unlink()
        self.assertEqual(self.lauf(eingabe=lambda _f: "nein"), 5, self.ausgabe)
        self.assertFalse(self.live.exists())
        self.assertEqual(self.sicherungen(), [])
        self.kein_rest()

    def test_fehlende_live_db_mit_ja(self):
        self.baue()
        self.live.unlink()
        self.assertEqual(self.lauf(), 0, self.ausgabe)
        self.assertTrue(self.live.exists())
        self.assertEqual(inhalt(self.live), self.inhalt_backup)
        self.assertEqual(modus(self.live), 0o600)
        self.assertEqual(self.sicherungen(), [])
        self.assertIn("KEINE Sicherheitskopie", self.ausgabe)
        self.kein_rest()

    def test_nebendateien_schuetzen_die_live_db(self):
        self.baue()
        for endung in ("-journal", "-wal", "-shm"):
            with self.subTest(endung=endung):
                neben = Path(str(self.live) + endung)
                neben.write_bytes(b"rest")
                try:
                    self.assertEqual(self.lauf(), 6, self.ausgabe)
                    self.live_unveraendert()
                    self.assertTrue(neben.exists())
                    self.assertEqual(neben.read_bytes(), b"rest")
                    self.assertEqual(self.sicherungen(), [])
                finally:
                    neben.unlink()

    def test_temp_reste_werden_nicht_geloescht(self):
        self.baue()
        for name in (RESTORE_TMP, ROLLBACK_TMP):
            with self.subTest(name=name):
                rest = self.tmp / name
                rest.write_bytes(b"alt")
                try:
                    self.assertEqual(self.lauf(), 6, self.ausgabe)
                    self.assertEqual(rest.read_bytes(), b"alt")
                    self.live_unveraendert()
                finally:
                    rest.unlink()

    def _symlink_ziel_festhalten(self, ziel):
        return (sha(ziel), modus(ziel), os.stat(str(ziel)).st_mtime_ns, os.stat(str(ziel)).st_ino)

    def test_symlink_auf_existierende_live_db_schuetzt_link_und_ziel(self):
        self.baue()
        ziel_ordner = self.wurzel / "ziel_ordner"
        ziel_ordner.mkdir()
        ziel = ziel_ordner / "echte_live.db"
        os.replace(str(self.live), str(ziel))
        os.symlink(str(ziel), str(self.live))
        vorher = self._symlink_ziel_festhalten(ziel)
        link_ziel = os.readlink(str(self.live))
        for nur_pruefen in (False, True):
            with self.subTest(nur_pruefen=nur_pruefen):
                aufrufe = []

                def eingabe(_frage):
                    aufrufe.append(1)
                    return "JA"

                self.assertEqual(self.lauf(nur_pruefen=nur_pruefen, eingabe=eingabe), 6, self.ausgabe)
                self.assertIn("symbolischer Link", self.ausgabe)
                self.assertEqual(aufrufe, [], "es darf nicht einmal nach JA gefragt werden")
                self.assertTrue(self.live.is_symlink(), "der Link muss ein Link bleiben")
                self.assertEqual(os.readlink(str(self.live)), link_ziel)
                self.assertEqual(self._symlink_ziel_festhalten(ziel), vorher)
                self.assertEqual(sha(self.backup), self.h_backup)
                self.assertEqual(self.sicherungen(), [])
                self.assertEqual(sorted(p.name for p in ziel_ordner.iterdir()), ["echte_live.db"])
                self.kein_rest()
        self.assertEqual(
            sorted(p.name for p in self.tmp.iterdir()),
            sorted([LIVE_NAME, BACKUP_NAME, "backups"]),
        )

    def test_symlink_ins_leere_wird_nicht_ersetzt(self):
        self.baue()
        self.live.unlink()
        fehlendes_ziel = self.wurzel / "gibt_es_nicht.db"
        os.symlink(str(fehlendes_ziel), str(self.live))
        self.assertFalse(self.live.exists())
        self.assertEqual(self.lauf(), 6, self.ausgabe)
        self.assertIn("symbolischer Link", self.ausgabe)
        self.assertTrue(self.live.is_symlink())
        self.assertEqual(os.readlink(str(self.live)), str(fehlendes_ziel))
        self.assertFalse(fehlendes_ziel.exists(), "das Link-Ziel darf nicht angelegt werden")
        self.assertEqual(self.sicherungen(), [])
        self.kein_rest()

    def test_symlink_auf_das_backup_wird_nicht_veraendert(self):
        self.baue()
        self.live.unlink()
        os.symlink(str(self.backup), str(self.live))
        self.assertEqual(self.lauf(), 6, self.ausgabe)
        self.assertTrue(self.live.is_symlink())
        self.assertEqual(sha(self.backup), self.h_backup)
        self.assertEqual(self.sicherungen(), [])
        self.kein_rest()

    def test_tote_symlinks_als_nebendatei_oder_temp_rest_schuetzen_die_live_db(self):
        self.baue()
        namen = ["-journal", "-wal", "-shm", ".restore_tmp", ".rollback_tmp"]
        for endung in namen:
            with self.subTest(endung=endung):
                link = Path(str(self.live) + endung)
                fehlendes_ziel = self.wurzel / ("gibt_es_nicht" + endung)
                os.symlink(str(fehlendes_ziel), str(link))
                self.assertFalse(link.exists(), "Testannahme: der Link ist tot")
                try:
                    self.assertEqual(self.lauf(), 6, self.ausgabe)
                    self.live_unveraendert()
                    self.assertTrue(link.is_symlink())
                    self.assertEqual(os.readlink(str(link)), str(fehlendes_ziel))
                    self.assertFalse(fehlendes_ziel.exists(), "das Link-Ziel darf nicht angelegt werden")
                    self.assertEqual(self.sicherungen(), [])
                finally:
                    link.unlink()

    def test_oserror_beim_lesen_des_live_status_ist_schutzabbruch(self):
        """Erste Statusabfrage (Besitzerpruefung) scheitert: Exit 6, keine JA-Frage, nichts veraendert."""
        self.baue()
        aufrufe = []

        def eingabe(_frage):
            aufrufe.append(1)
            return "JA"

        with mock.patch.object(self.m, "_status_lesen", side_effect=PermissionError("kein Zugriff (Test)")):
            code = self.lauf(eingabe=eingabe)
        self.assertEqual(code, 6, self.ausgabe)
        self.assertIn("Status der Live-DB nicht lesbar", self.ausgabe)
        self.assertEqual(aufrufe, [])
        self.live_unveraendert()
        self.assertEqual(self.sicherungen(), [])
        self.kein_rest()

    def test_oserror_beim_lesen_des_modus_ist_schutzabbruch(self):
        """Zweite Statusabfrage (Dateimodus) scheitert: Exit 6, keine JA-Frage, nichts veraendert."""
        self.baue()
        original = self.m._status_lesen
        zaehler = {"n": 0}
        aufrufe = []

        def eingabe(_frage):
            aufrufe.append(1)
            return "JA"

        def status(pfad, _o=original):
            zaehler["n"] += 1
            if zaehler["n"] >= 2:
                raise PermissionError("kein Zugriff (Test)")
            return _o(pfad)

        with mock.patch.object(self.m, "_status_lesen", status):
            code = self.lauf(eingabe=eingabe)
        self.assertEqual(code, 6, self.ausgabe)
        self.assertGreaterEqual(zaehler["n"], 2)
        self.assertIn("Status der Live-DB nicht lesbar", self.ausgabe)
        self.assertEqual(aufrufe, [])
        self.live_unveraendert()
        self.assertEqual(self.sicherungen(), [])
        self.kein_rest()

    def _besitzer_abweichend(self, nur_diese_endung=None):
        """Ersetzt _besitzer_von: liefert eine andere Gruppe (wie bei einem Setgid-Ordner)."""
        original = self.m._besitzer_von

        def besitzer(pfad, _o=original):
            echt = _o(pfad)
            if echt is None:
                return None
            if nur_diese_endung is None or str(pfad).endswith(nur_diese_endung):
                return (echt[0], echt[1] + 1)
            return echt

        return mock.patch.object(self.m, "_besitzer_von", besitzer)

    def test_abweichende_gruppe_der_temp_datei_bricht_vor_dem_austausch_ab(self):
        self.baue()
        ersetzt = []
        original = self.m._ersetzen

        def ersetzen(quelle, ziel, _o=original):
            ersetzt.append((str(quelle), str(ziel)))
            return _o(quelle, ziel)

        with self._besitzer_abweichend(".restore_tmp"), mock.patch.object(self.m, "_ersetzen", ersetzen):
            code = self.lauf()
        self.assertEqual(code, 7, self.ausgabe)
        self.assertIn("Eigentuemer/Gruppe der Temp-Datei", self.ausgabe)
        self.assertEqual(ersetzt, [], "es darf kein Austausch stattgefunden haben")
        self.live_unveraendert()
        self.assertEqual(len(self.sicherungen()), 1)
        self.kein_rest()

    def test_abweichende_gruppe_der_temp_datei_auch_ohne_live_db(self):
        self.baue()
        self.live.unlink()
        with self._besitzer_abweichend(".restore_tmp"):
            code = self.lauf()
        self.assertEqual(code, 7, self.ausgabe)
        self.assertFalse(self.live.exists())
        self.assertEqual(self.sicherungen(), [])
        self.kein_rest()

    def _fremder_ordner(self, name="fremder_ordner"):
        ziel = self.wurzel / name
        ziel.mkdir()
        os.chmod(str(ziel), 0o755)
        (ziel / "bestand.txt").write_bytes(b"nicht anfassen")
        return ziel

    def _ordner_zustand(self, ziel):
        return (
            sorted(p.name for p in ziel.iterdir()),
            (ziel / "bestand.txt").read_bytes(),
            modus(ziel),
            os.stat(str(ziel)).st_mtime_ns,
        )

    def test_sicherungsordner_symlink_auf_vorhandenen_ordner_wird_abgelehnt(self):
        self.baue(ordner_anlegen=False)
        ziel = self._fremder_ordner()
        os.symlink(str(ziel), str(self.ordner))
        vorher = self._ordner_zustand(ziel)
        for nur_pruefen in (False, True):
            with self.subTest(nur_pruefen=nur_pruefen):
                aufrufe = []

                def eingabe(_frage):
                    aufrufe.append(1)
                    return "JA"

                self.assertEqual(self.lauf(nur_pruefen=nur_pruefen, eingabe=eingabe), 6, self.ausgabe)
                self.assertIn("Sicherungsordner", self.ausgabe)
                self.assertIn("symbolischer Link", self.ausgabe)
                self.assertEqual(aufrufe, [], "es darf nicht einmal nach JA gefragt werden")
                self.assertTrue(self.ordner.is_symlink())
                self.assertEqual(os.readlink(str(self.ordner)), str(ziel))
                self.assertEqual(self._ordner_zustand(ziel), vorher)
                self.live_unveraendert()
                self.kein_rest()

    def test_sicherungsordner_toter_symlink_wird_abgelehnt(self):
        self.baue(ordner_anlegen=False)
        fehlendes_ziel = self.wurzel / "gibt_es_nicht_ordner"
        os.symlink(str(fehlendes_ziel), str(self.ordner))
        self.assertEqual(self.lauf(), 6, self.ausgabe)
        self.assertIn("symbolischer Link", self.ausgabe)
        self.assertTrue(self.ordner.is_symlink())
        self.assertEqual(os.readlink(str(self.ordner)), str(fehlendes_ziel))
        self.assertFalse(fehlendes_ziel.exists(), "das Link-Ziel darf nicht angelegt werden")
        self.live_unveraendert()
        self.kein_rest()

    def test_sicherungsordner_ist_eine_datei(self):
        self.baue(ordner_anlegen=False)
        self.ordner.write_bytes(b"ich bin eine Datei")
        self.assertEqual(self.lauf(), 6, self.ausgabe)
        self.assertIn("kein Ordner", self.ausgabe)
        self.assertEqual(self.ordner.read_bytes(), b"ich bin eine Datei")
        self.live_unveraendert()
        self.kein_rest()

    def test_sicherheitskopie_selbst_lehnt_symlink_ab(self):
        """Zweite Verteidigungslinie: auch ein direkter Aufruf legt ueber einen Link nichts an."""
        self.baue(ordner_anlegen=False)
        ziel = self._fremder_ordner()
        os.symlink(str(ziel), str(self.ordner))
        vorher = self._ordner_zustand(ziel)
        with self.assertRaises(RuntimeError):
            self.m._sicherheitskopie(self.live, self.ordner, self.h0)
        self.assertEqual(self._ordner_zustand(ziel), vorher)
        self.ordner.unlink()
        fehlendes_ziel = self.wurzel / "gibt_es_nicht_direkt"
        os.symlink(str(fehlendes_ziel), str(self.ordner))
        with self.assertRaises(RuntimeError):
            self.m._sicherheitskopie(self.live, self.ordner, self.h0)
        self.assertFalse(fehlendes_ziel.exists())

    def test_vorhandener_echter_sicherungsordner_bleibt_unveraendert(self):
        self.baue()
        os.chmod(str(self.ordner), 0o750)
        (self.ordner / "alt.txt").write_bytes(b"alt")
        self.assertEqual(self.lauf(), 0, self.ausgabe)
        self.assertEqual(modus(self.ordner), 0o750, "ein vorhandener Ordner wird nicht umgestellt")
        self.assertEqual((self.ordner / "alt.txt").read_bytes(), b"alt")
        self.assertEqual(len(self.sicherungen()), 1)

    def test_ohne_live_db_stoert_ein_toter_link_als_sicherungsordner_nicht(self):
        """Ohne Live-DB gibt es nichts zu sichern: der Ordner wird gar nicht gebraucht."""
        self.baue(ordner_anlegen=False)
        self.live.unlink()
        fehlendes_ziel = self.wurzel / "gibt_es_nicht_ohne_live"
        os.symlink(str(fehlendes_ziel), str(self.ordner))
        self.assertEqual(self.lauf(), 0, self.ausgabe)
        self.assertEqual(inhalt(self.live), self.inhalt_backup)
        self.assertTrue(self.ordner.is_symlink())
        self.assertFalse(fehlendes_ziel.exists())

    def test_pfade_mit_leerzeichen(self):
        self.baue(name="mit Leerzeichen und ae")
        self.assertEqual(self.lauf(), 0, self.ausgabe)
        self.assertEqual(inhalt(self.live), self.inhalt_backup)
        self.assertEqual(len(self.sicherungen()), 1)

    def test_mehrere_restores_ueberschreiben_nichts(self):
        self.baue()
        self.assertEqual(self.lauf(), 0, self.ausgabe)
        erste = self.sicherungen()
        self.assertEqual(len(erste), 1)
        hash_erste = sha(erste[0])
        self.assertEqual(self.lauf(), 0, self.ausgabe)
        zweite = self.sicherungen()
        self.assertEqual(len(zweite), 2)
        self.assertEqual(len({p.name for p in zweite}), 2)
        self.assertEqual(sha(erste[0]), hash_erste)

    def test_aufruffehler(self):
        for argumente in (["--unbekannt"], ["datei.db"], ["--pflicht"], ["--pflicht="], ["--pflicht", " "]):
            with self.subTest(argumente=argumente):
                puffer = io.StringIO()
                with contextlib.redirect_stdout(puffer):
                    self.assertEqual(self.m.main(argumente), 4)


class TestRechte(Basis):

    def test_modus_der_live_db_bleibt_erhalten(self):
        for live_modus in (0o600, 0o640, 0o700):
            with self.subTest(live_modus=oct(live_modus)):
                self.baue(name=f"modus_{live_modus:o}", live_modus=live_modus, backup_modus=0o644)
                self.assertEqual(self.lauf(), 0, self.ausgabe)
                self.assertEqual(modus(self.live), live_modus)
                # Die Rechte des Backups (0644) werden nie uebernommen
                self.assertEqual(modus(self.backup), 0o644)
                self.assertEqual(modus(self.sicherungen()[0]) & 0o077, 0)

    def test_neuer_sicherungsordner_ist_0700(self):
        self.baue(ordner_anlegen=False)
        self.assertEqual(self.lauf(), 0, self.ausgabe)
        self.assertEqual(modus(self.ordner), 0o700)

    def test_fehlende_live_db_bekommt_0600(self):
        self.baue(backup_modus=0o644)
        self.live.unlink()
        self.assertEqual(self.lauf(), 0, self.ausgabe)
        self.assertEqual(modus(self.live), 0o600)


class TestUmask(Basis):
    """Die Modi 0600/0700 gelten unabhaengig von der umask des Prozesses."""

    def _strenge_umask(self):
        alt = os.umask(0o277)
        self.addCleanup(os.umask, alt)

    def test_modi_bei_strenger_umask_im_erfolgsfall(self):
        self.baue(live_modus=0o700, ordner_anlegen=False)
        self._strenge_umask()  # erst nach baue(): sonst entstuenden schon die Test-DBs mit 0400
        aufgezeichnet = []
        original = self.m._modus_am_fd

        def modus_wrapper(pfad, fd, neuer_modus, _o=original):
            aufgezeichnet.append((Path(pfad).name, modus(pfad)))
            return _o(pfad, fd, neuer_modus)

        with mock.patch.object(self.m, "_modus_am_fd", modus_wrapper):
            self.assertEqual(self.lauf(), 0, self.ausgabe)
        self.assertEqual(aufgezeichnet, [(RESTORE_TMP, 0o600)])
        self.assertEqual(modus(self.ordner), 0o700)
        self.assertEqual(len(self.sicherungen()), 1)
        self.assertEqual(modus(self.sicherungen()[0]), 0o600)
        self.assertEqual(modus(self.live), 0o700)
        self.assertEqual(inhalt(self.live), self.inhalt_backup)

    def test_modi_bei_strenger_umask_im_rueckfall(self):
        self.baue(live_modus=0o700, ordner_anlegen=False)
        self._strenge_umask()  # erst nach baue(): sonst entstuenden schon die Test-DBs mit 0400
        aufgezeichnet = []
        original = self.m._modus_am_fd

        def modus_wrapper(pfad, fd, neuer_modus, _o=original):
            aufgezeichnet.append((Path(pfad).name, modus(pfad)))
            return _o(pfad, fd, neuer_modus)

        def nachpruefung(live, soll_modus, pruefskript, pflicht):
            return False

        with mock.patch.object(self.m, "_modus_am_fd", modus_wrapper), \
                mock.patch.object(self.m, "_nachpruefung", nachpruefung):
            code = self.lauf()
        self.assertEqual(code, 7, self.ausgabe)
        self.assertEqual(aufgezeichnet, [(RESTORE_TMP, 0o600), (ROLLBACK_TMP, 0o600)])
        self.assertEqual(modus(self.ordner), 0o700)
        self.assertEqual(modus(self.sicherungen()[0]), 0o600)
        self.live_unveraendert()
        self.assertEqual(modus(self.live), 0o700)
        self.kein_rest()

    def test_fehlt_der_erzwungene_modus_wird_abgebrochen(self):
        """Wenn der Modus nicht gesetzt werden kann, wird der Fehler gemeldet (kein stilles Weitermachen)."""
        self.baue()
        with mock.patch.object(self.m.os, "fchmod", side_effect=PermissionError("fchmod verboten (Test)")):
            code = self.lauf()
        self.assertEqual(code, 6, self.ausgabe)  # scheitert schon an der Sicherheitskopie
        self.live_unveraendert()
        self.assertFalse((self.tmp / RESTORE_TMP).exists())


class TestRestriktiveModi(Basis):
    """Modus setzen und fsync laufen ueber EINEN schon offenen Deskriptor. Ein erneutes Oeffnen
    der Temp-Datei nach dem chmod wuerde bei 0400, 0444 und 0000 am Betriebssystem scheitern."""

    MODI = (0o400, 0o444, 0o000)

    def _unit(self, ziel_modus):
        """Direkter Aufruf von _modus_setzen_und_sichern auf einer frisch angelegten Temp-Datei."""
        pfad = self.tmp / RESTORE_TMP
        self.m._temp_anlegen(pfad)
        pfad.write_bytes(b"daten")
        aufrufe = []
        original = self.m._sync_fd

        def sync_fd(p, fd, _o=original):
            aufrufe.append((isinstance(fd, int), os.fstat(fd).st_ino == os.stat(str(p)).st_ino))
            return _o(p, fd)

        with mock.patch.object(self.m, "_sync_fd", sync_fd), zugriff_wie_normaler_benutzer():
            self.m._modus_setzen_und_sichern(pfad, ziel_modus)
        self.assertEqual(aufrufe, [(True, True)], "fsync muss ueber den offenen Deskriptor derselben Datei laufen")
        self.assertEqual(modus(pfad), ziel_modus)
        os.chmod(str(pfad), 0o600)
        self.assertEqual(pfad.read_bytes(), b"daten")

    def test_modus_und_fsync_ueber_einen_deskriptor(self):
        self.baue()
        for ziel_modus in self.MODI:
            with self.subTest(modus=oct(ziel_modus)):
                self._unit(ziel_modus)
                (self.tmp / RESTORE_TMP).unlink()

    def test_restore_mit_restriktivem_live_modus(self):
        for live_modus in (0o400, 0o444):
            with self.subTest(modus=oct(live_modus)):
                self.baue(name=f"restore_{live_modus:o}", live_modus=live_modus)
                with zugriff_wie_normaler_benutzer():
                    code = self.lauf()
                self.assertEqual(code, 0, self.ausgabe)
                self.assertEqual(modus(self.live), live_modus)
                self.assertEqual(inhalt(self.live), self.inhalt_backup)
                self.assertEqual(sha(self.sicherungen()[0]), self.h0)
                self.assertEqual(modus(self.sicherungen()[0]), 0o600)
                self.kein_rest()

    def test_restore_mit_live_modus_0000(self):
        """Als normaler Benutzer kann eine Live-DB mit Modus 0000 nicht gelesen und damit nicht gesichert
        werden (Exit 6, nichts geaendert). Als root geht der Restore durch und behaelt den Modus 0000."""
        self.baue(live_modus=0o000)
        kann_lesen = os.access(str(self.live), os.R_OK)
        with zugriff_wie_normaler_benutzer():
            code = self.lauf()
        if kann_lesen:
            self.assertEqual(code, 0, self.ausgabe)
            self.assertEqual(modus(self.live), 0o000)
            self.assertEqual(inhalt(self.live), self.inhalt_backup)
        else:
            self.assertEqual(code, 6, self.ausgabe)
            self.assertEqual(modus(self.live), 0o000)
            self.assertEqual(self.sicherungen(), [])
        self.kein_rest()

    def test_rueckfall_mit_restriktivem_live_modus(self):
        for live_modus in self.MODI:
            with self.subTest(modus=oct(live_modus)):
                self.baue(name=f"rueckfall_{live_modus:o}", live_modus=live_modus)
                if live_modus == 0o000 and not os.access(str(self.live), os.R_OK):
                    continue  # als normaler Benutzer kommt der Ablauf nie bis zum Rueckfall
                code = self._lauf_mit_nachpruefung_fehler((zugriff_wie_normaler_benutzer(),))
                self.assertEqual(code, 7, self.ausgabe)
                self.live_unveraendert()
                self.assertEqual(modus(self.live), live_modus)
                self.kein_rest()

    def _lauf_mit_nachpruefung_fehler(self, extra):
        def nachpruefung(live, soll_modus, pruefskript, pflicht):
            return False

        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(self.m, "_nachpruefung", nachpruefung))
            for kontext in extra:
                stack.enter_context(kontext)
            return self.lauf()


class TestDauerhaftigkeit(Basis):

    def test_reihenfolge_im_erfolgsfall(self):
        self.baue()
        with contextlib.ExitStack() as stack:
            self.aufzeichnen(stack)
            self.assertEqual(self.lauf(), 0, self.ausgabe)
        sicherung = self.sicherungen()[0].name
        erwartet = [
            ("sync_datei", sicherung),
            ("sync_verz", "backups"),
            ("modus", RESTORE_TMP),
            ("sync_datei", RESTORE_TMP),
            ("ersetzen", RESTORE_TMP),
            ("sync_verz", self.tmp.name),
        ]
        self.assertEqual(self.rec, erwartet)

    def test_sync_fehler_an_der_sicherheitskopie_bricht_vor_dem_austausch_ab(self):
        for ziel_name in ("datei", "ordner"):
            with self.subTest(ziel=ziel_name):
                self.baue(name=f"sync_{ziel_name}")
                original_datei = self.m._sync_datei
                original_verz = self.m._sync_verzeichnis

                def datei(pfad, _o=original_datei):
                    if ziel_name == "datei" and Path(pfad).name.startswith("vor_restore_"):
                        raise OSError("simulierter fsync-Fehler")
                    return _o(pfad)

                def verz(pfad, _o=original_verz):
                    if ziel_name == "ordner" and Path(pfad).name == "backups":
                        raise OSError("simulierter fsync-Fehler")
                    return _o(pfad)

                with contextlib.ExitStack() as stack:
                    stack.enter_context(mock.patch.object(self.m, "_sync_datei", datei))
                    stack.enter_context(mock.patch.object(self.m, "_sync_verzeichnis", verz))
                    ersetzen = stack.enter_context(
                        mock.patch.object(self.m, "_ersetzen", side_effect=AssertionError("kein Austausch erlaubt"))
                    )
                    code = self.lauf()
                self.assertEqual(code, 6, self.ausgabe)
                ersetzen.assert_not_called()
                self.live_unveraendert()
                self.kein_rest()

    def test_sync_fehler_an_der_restore_temp_datei(self):
        self.baue()
        original = self.m._sync_fd

        def datei(pfad, fd, _o=original):
            if Path(pfad).name == RESTORE_TMP:
                raise OSError("simulierter fsync-Fehler")
            return _o(pfad, fd)

        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(self.m, "_sync_fd", datei))
            ersetzen = stack.enter_context(
                mock.patch.object(self.m, "_ersetzen", side_effect=AssertionError("kein Austausch erlaubt"))
            )
            code = self.lauf()
        self.assertEqual(code, 7, self.ausgabe)
        ersetzen.assert_not_called()
        self.live_unveraendert()
        self.assertFalse((self.tmp / RESTORE_TMP).exists())
        self.assertEqual(sha(self.backup), self.h_backup)

    def test_sync_fehler_am_live_ordner_nach_dem_austausch_ist_nur_eine_warnung(self):
        self.baue()
        original = self.m._sync_verzeichnis

        def verz(pfad, _o=original):
            if Path(pfad).name == self.tmp.name:
                raise OSError("simulierter fsync-Fehler")
            return _o(pfad)

        with mock.patch.object(self.m, "_sync_verzeichnis", verz):
            code = self.lauf()
        self.assertEqual(code, 0, self.ausgabe)
        self.assertIn("WARNUNG: Dauerhaftigkeit nicht bestaetigt", self.ausgabe)
        self.assertEqual(inhalt(self.live), self.inhalt_backup)

    def test_hash_aenderung_waehrend_der_kopie_bricht_ab(self):
        self.baue()
        original = self.m._rohkopie
        live_pfad = self.live

        def kopie(quelle, ziel, _o=original):
            _o(quelle, ziel)
            if Path(quelle) == Path(live_pfad):
                with open(str(quelle), "ab") as datei:
                    datei.write(b"X")  # Live-DB aendert sich waehrend des Kopierens

        bytes_vorher = self.live.read_bytes()
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(self.m, "_rohkopie", kopie))
            ersetzen = stack.enter_context(
                mock.patch.object(self.m, "_ersetzen", side_effect=AssertionError("kein Austausch erlaubt"))
            )
            code = self.lauf()
        self.assertEqual(code, 6, self.ausgabe)
        ersetzen.assert_not_called()
        self.assertIn("stimmen nicht ueberein", self.ausgabe)
        self.assertEqual(self.live.read_bytes(), bytes_vorher + b"X")
        self.assertEqual(len(self.sicherungen()), 1)
        self.kein_rest()


class TestRueckfall(Basis):

    def _lauf_mit_fehlgeschlagener_nachpruefung(self, vorher=None, extra=()):
        """Laesst die Nachpruefung scheitern. 'vorher' wird direkt davor ausgefuehrt."""
        self.api_aufrufe = []
        original_api = self.m._backup_api

        def api(quelle, ziel):
            self.api_aufrufe.append((str(quelle), str(ziel)))
            return original_api(quelle, ziel)

        def nachpruefung(live, soll_modus, pruefskript, pflicht):
            if vorher is not None:
                vorher()
            return False

        with contextlib.ExitStack() as stack:
            self.aufzeichnen(stack)
            stack.enter_context(mock.patch.object(self.m, "_backup_api", api))
            stack.enter_context(mock.patch.object(self.m, "_nachpruefung", nachpruefung))
            for kontext in extra:
                stack.enter_context(kontext)
            return self.lauf()

    def test_rueckfall_erfolgreich_stellt_den_ursprung_her(self):
        self.baue()
        gemerkt = {}

        def vorher():
            sicherung = self.sicherungen()[0]
            gemerkt["sha"] = sha(sicherung)
            gemerkt["zeit"] = os.stat(str(sicherung)).st_mtime_ns

        code = self._lauf_mit_fehlgeschlagener_nachpruefung(vorher)
        self.assertEqual(code, 7, self.ausgabe)
        # Ursprungszustand der Live-DB: Hash, Inhalt und Modus
        self.assertEqual(sha(self.live), self.h0)
        self.assertEqual(inhalt(self.live), self.inhalt_live0)
        self.assertEqual(modus(self.live), 0o700)
        # Sicherheitskopie und Backup unveraendert
        sicherung = self.sicherungen()[0]
        self.assertEqual(sha(sicherung), self.h0)
        self.assertEqual(sha(sicherung), gemerkt["sha"])
        self.assertEqual(os.stat(str(sicherung)).st_mtime_ns, gemerkt["zeit"])
        self.assertEqual(modus(sicherung), 0o600)
        self.assertEqual(sha(self.backup), self.h_backup)
        self.kein_rest()
        # Die Backup-API wird nur fuer den Restore benutzt, nie fuer den Rueckfall
        self.assertEqual(len(self.api_aufrufe), 1)
        # Reihenfolge im Rueckfall: fsync, chmod, fsync, Austausch, fsync Ordner
        index = self.rec.index(("ersetzen", RESTORE_TMP))
        self.assertEqual(
            self.rec[index + 1:],
            [
                ("sync_verz", self.tmp.name),
                ("sync_datei", ROLLBACK_TMP),
                ("modus", ROLLBACK_TMP),
                ("sync_datei", ROLLBACK_TMP),
                ("ersetzen", ROLLBACK_TMP),
                ("sync_verz", self.tmp.name),
            ],
        )

    def test_rueckfall_bei_beschaedigter_live_db(self):
        self.baue()
        daten = self.live.read_bytes()
        self.live.write_bytes(daten[: len(daten) - 100])
        h_beschaedigt = sha(self.live)
        os.chmod(str(self.live), 0o700)
        code = self._lauf_mit_fehlgeschlagener_nachpruefung()
        self.assertEqual(code, 7, self.ausgabe)
        self.assertEqual(sha(self.live), h_beschaedigt)
        self.assertEqual(modus(self.live), 0o700)
        self.assertEqual(len(self.api_aufrufe), 1)
        self.kein_rest()

    def test_rueckfall_ohne_vorherige_live_db(self):
        self.baue()
        self.live.unlink()
        code = self._lauf_mit_fehlgeschlagener_nachpruefung()
        self.assertEqual(code, 7, self.ausgabe)
        self.assertFalse(self.live.exists())
        umbenannt = list(self.tmp.glob(LIVE_NAME + ".restore_fehlgeschlagen_*"))
        self.assertEqual(len(umbenannt), 1)
        self.assertEqual(inhalt(umbenannt[0]), self.inhalt_backup)
        self.assertEqual(sha(self.backup), self.h_backup)
        self.kein_rest()

    def test_rueckfall_ohne_live_ueberschreibt_keinen_toten_symlink(self):
        """Der erste Wunschname fuer die fehlgeschlagene Datei ist ein toter Symlink: anderer Name."""
        self.baue()
        self.live.unlink()

        class FesteZeit:
            @staticmethod
            def now():
                return datetime(2026, 1, 2, 3, 4, 5)

        link = Path(str(self.live) + ".restore_fehlgeschlagen_20260102_030405")
        fehlendes_ziel = self.wurzel / "gibt_es_nicht_rueckfall"
        os.symlink(str(fehlendes_ziel), str(link))
        extra = (mock.patch.object(self.m, "datetime", FesteZeit),)
        code = self._lauf_mit_fehlgeschlagener_nachpruefung(extra=extra)
        self.assertEqual(code, 7, self.ausgabe)
        self.assertTrue(link.is_symlink(), "der tote Link muss bleiben")
        self.assertEqual(os.readlink(str(link)), str(fehlendes_ziel))
        self.assertFalse(fehlendes_ziel.exists(), "das Link-Ziel darf nicht angelegt werden")
        self.assertFalse(self.live.exists())
        zweiter_name = Path(str(link) + "_2")
        self.assertTrue(zweiter_name.is_file())
        self.assertEqual(inhalt(zweiter_name), self.inhalt_backup)
        self.assertEqual(sha(self.backup), self.h_backup)

    def test_exit8_abweichende_gruppe_der_rueckfall_datei_nichts_wird_geloescht(self):
        self.baue()
        original = self.m._besitzer_von

        def besitzer(pfad, _o=original):
            echt = _o(pfad)
            if echt is not None and str(pfad).endswith(".rollback_tmp"):
                return (echt[0], echt[1] + 1)
            return echt

        extra = (mock.patch.object(self.m, "_besitzer_von", besitzer),)
        code = self._lauf_mit_fehlgeschlagener_nachpruefung(extra=extra)
        self.assertEqual(code, 8, self.ausgabe)
        self.assertIn("Eigentuemer/Gruppe der Rueckfall-Datei", self.ausgabe)
        self.assertEqual(inhalt(self.live), self.inhalt_backup, "die neue Live-DB bleibt unangetastet")
        self.assertEqual(sha(self.tmp / ROLLBACK_TMP), self.h0)
        self.assertEqual(len(self.sicherungen()), 1)
        self.assertEqual(sha(self.sicherungen()[0]), self.h0)
        self.assertEqual(sha(self.backup), self.h_backup)

    def test_exit8_rueckfall_austausch_scheitert_nichts_wird_geloescht(self):
        self.baue()
        zaehler = {"n": 0}
        original = self.m._ersetzen

        def ersetzen(quelle, ziel):
            zaehler["n"] += 1
            if zaehler["n"] == 2:
                raise OSError("simulierter Fehler beim Rueckfall-Austausch")
            return original(quelle, ziel)

        geloescht = []
        extra = (
            mock.patch.object(self.m, "_ersetzen", ersetzen),
            mock.patch("os.remove", side_effect=lambda *a, **k: geloescht.append(a)),
            mock.patch("os.unlink", side_effect=lambda *a, **k: geloescht.append(a)),
        )
        code = self._lauf_mit_fehlgeschlagener_nachpruefung(extra=extra)
        self.assertEqual(code, 8, self.ausgabe)
        self.assertEqual(geloescht, [])
        sicherung = self.sicherungen()[0]
        self.assertEqual(sha(sicherung), self.h0)
        self.assertEqual(sha(self.backup), self.h_backup)
        rollback = self.tmp / ROLLBACK_TMP
        self.assertTrue(rollback.exists())
        self.assertEqual(sha(rollback), self.h0)
        self.assertEqual(inhalt(self.live), self.inhalt_backup)  # fehlgeschlagene neue Live-DB bleibt
        self.assertIn(str(sicherung), self.ausgabe)
        self.assertIn(ROLLBACK_TMP, self.ausgabe)

    def test_exit8_veraenderte_sicherheitskopie_wird_nicht_eingespielt(self):
        self.baue()

        def vorher():
            with open(str(self.sicherungen()[0]), "ab") as datei:
                datei.write(b"X")

        code = self._lauf_mit_fehlgeschlagener_nachpruefung(vorher)
        self.assertEqual(code, 8, self.ausgabe)
        self.assertEqual([e for e in self.rec if e[0] == "ersetzen"], [("ersetzen", RESTORE_TMP)])
        self.assertTrue(self.sicherungen()[0].exists())
        self.assertTrue((self.tmp / ROLLBACK_TMP).exists())
        self.assertEqual(sha(self.backup), self.h_backup)
        self.assertEqual(inhalt(self.live), self.inhalt_backup)

    def test_exit8_vorhandene_rollback_datei_bleibt_unberuehrt(self):
        self.baue()

        def vorher():
            (self.tmp / ROLLBACK_TMP).write_bytes(b"alt")

        code = self._lauf_mit_fehlgeschlagener_nachpruefung(vorher)
        self.assertEqual(code, 8, self.ausgabe)
        self.assertEqual((self.tmp / ROLLBACK_TMP).read_bytes(), b"alt")
        self.assertEqual([e for e in self.rec if e[0] == "ersetzen"], [("ersetzen", RESTORE_TMP)])
        self.assertEqual(sha(self.sicherungen()[0]), self.h0)

    def test_exit8_fsync_nach_chmod_scheitert(self):
        self.baue()
        original = self.m._sync_fd

        def datei(pfad, fd, _o=original):
            if Path(pfad).name == ROLLBACK_TMP:  # das fsync NACH dem chmod (ueber den Deskriptor)
                raise OSError("simulierter fsync-Fehler")
            return _o(pfad, fd)

        extra = (mock.patch.object(self.m, "_sync_fd", datei),)
        code = self._lauf_mit_fehlgeschlagener_nachpruefung(extra=extra)
        self.assertEqual(code, 8, self.ausgabe)
        # Der Rueckfall-Austausch wurde nicht ausgefuehrt
        self.assertNotIn(("ersetzen", ROLLBACK_TMP), self.rec)
        self.assertEqual(sha(self.sicherungen()[0]), self.h0)
        self.assertEqual(sha(self.backup), self.h_backup)
        self.assertEqual(sha(self.tmp / ROLLBACK_TMP), self.h0)

    def test_nachpruefung_prueft_den_dateimodus(self):
        self.baue()
        self.assertEqual(self.lauf(), 0, self.ausgabe)
        # Direkter Aufruf: falscher Soll-Modus muss scheitern, richtiger bestehen
        skript = repo_root() / "05_backup_restore" / "136_backup_check.py"
        puffer = io.StringIO()
        with contextlib.redirect_stdout(puffer):
            richtig = self.m._nachpruefung(self.live, 0o700, skript, PFLICHT)
            falsch = self.m._nachpruefung(self.live, 0o600, skript, PFLICHT)
        self.assertTrue(richtig)
        self.assertFalse(falsch)


    def test_nachpruefung_oserror_bei_stat_ist_fehlgeschlagene_nachpruefung(self):
        self.baue()
        skript = repo_root() / "05_backup_restore" / "136_backup_check.py"
        puffer = io.StringIO()
        with contextlib.redirect_stdout(puffer):
            with mock.patch.object(self.m, "_pruefe_mit_136", return_value=0):
                with mock.patch.object(self.m.os, "stat", side_effect=OSError("stat kaputt")):
                    ergebnis = self.m._nachpruefung(self.live, 0o700, skript, PFLICHT)
        self.assertIs(ergebnis, False)
        self.assertIn("Dateisystemfehler", puffer.getvalue())

    def test_nachpruefung_oserror_in_der_pruefroutine_ist_fehlgeschlagene_nachpruefung(self):
        self.baue()
        skript = repo_root() / "05_backup_restore" / "136_backup_check.py"
        puffer = io.StringIO()
        with contextlib.redirect_stdout(puffer):
            with mock.patch.object(self.m, "_pruefe_mit_136", side_effect=OSError("io kaputt")):
                ergebnis = self.m._nachpruefung(self.live, 0o700, skript, PFLICHT)
        self.assertIs(ergebnis, False)

    def test_stat_fehler_in_der_nachpruefung_loest_den_rueckfall_aus(self):
        """Gesamtablauf: os.stat der neuen Live-DB scheitert genau einmal in der Nachpruefung."""
        self.baue(live_modus=0o700)
        zustand = {"scharf": False, "ausgeloest": 0}
        original_136 = self.m._pruefe_mit_136
        original_stat = os.stat

        def pruefe(skript, datei, pflicht, ordner):
            code = original_136(skript, datei, pflicht, ordner)
            if Path(datei) == self.live:
                zustand["scharf"] = True  # das ist der Aufruf aus der Nachpruefung
            return code

        def stat_mit_fehler(pfad, *args, **kwargs):
            if zustand["scharf"] and Path(pfad) == self.live:
                zustand["scharf"] = False
                zustand["ausgeloest"] += 1
                raise PermissionError("stat gescheitert (Test)")
            return original_stat(pfad, *args, **kwargs)

        with mock.patch.object(self.m, "_pruefe_mit_136", pruefe):
            with mock.patch.object(self.m.os, "stat", stat_mit_fehler):
                code = self.lauf()
        self.assertEqual(zustand["ausgeloest"], 1)
        self.assertEqual(code, 7, self.ausgabe)
        self.assertIn("Dateisystemfehler", self.ausgabe)
        self.live_unveraendert()
        self.assertEqual(modus(self.live), 0o700)
        self.assertEqual(len(self.sicherungen()), 1)
        self.assertEqual(sha(self.sicherungen()[0]), self.h0)
        self.kein_rest()

    def test_temp_dateien_entstehen_mit_0600(self):
        """Kein Zeitfenster mit weiteren Rechten: direkt vor dem chmod ist der Modus schon 0600."""
        self.baue(live_modus=0o700, backup_modus=0o644)
        vor_chmod = []
        original = self.m._modus_am_fd

        def modus_wrapper(pfad, fd, neuer_modus, _o=original):
            vor_chmod.append((Path(pfad).name, modus(pfad)))
            return _o(pfad, fd, neuer_modus)

        extra = (mock.patch.object(self.m, "_modus_am_fd", modus_wrapper),)
        code = self._lauf_mit_fehlgeschlagener_nachpruefung(extra=extra)
        self.assertEqual(code, 7, self.ausgabe)
        self.assertEqual(vor_chmod, [(RESTORE_TMP, 0o600), (ROLLBACK_TMP, 0o600)])


    # --- Verzeichnis-fsync im Rueckfall: nach erfolgreichem Austausch nur eine Warnung ---

    def _dir_sync_im_rueckfall(self, art):
        """Der ZWEITE fsync auf den Live-Ordner (nach dem Rueckfall-Austausch) scheitert:
        art = 'oserror' wirft OSError, art = 'nicht_unterstuetzt' liefert False."""
        original = self.m._sync_verzeichnis
        zaehler = {"n": 0}
        ordner_name = self.tmp.name

        def verzeichnis(pfad, _o=original):
            if Path(pfad).name == ordner_name:
                zaehler["n"] += 1
                if zaehler["n"] == 2:
                    if art == "oserror":
                        raise OSError("simulierter fsync-Fehler")
                    return False
            return _o(pfad)

        return mock.patch.object(self.m, "_sync_verzeichnis", verzeichnis)

    def _austausch_dann_manipulieren(self, manipulation):
        """Der ZWEITE Austausch (Rueckfall) wird echt ausgefuehrt, danach wird der Zustand verfaelscht."""
        original = self.m._ersetzen
        zaehler = {"n": 0}

        def ersetzen(quelle, ziel, _o=original):
            zaehler["n"] += 1
            _o(quelle, ziel)
            if zaehler["n"] == 2:
                manipulation(quelle, ziel)

        return mock.patch.object(self.m, "_ersetzen", ersetzen)

    def _pruefe_rueckfall_mit_warnung(self, art):
        self.baue(name=f"warnung_{art}")
        code = self._lauf_mit_fehlgeschlagener_nachpruefung(
            extra=(self._dir_sync_im_rueckfall(art),)
        )
        self.assertEqual(code, 7, self.ausgabe)
        # Hash und Modus wurden geprueft: Ursprungszustand ist wiederhergestellt
        self.assertEqual(sha(self.live), self.h0)
        self.assertEqual(inhalt(self.live), self.inhalt_live0)
        self.assertEqual(modus(self.live), 0o700)
        self.assertEqual(sha(self.sicherungen()[0]), self.h0)
        self.assertEqual(sha(self.backup), self.h_backup)
        self.kein_rest()
        self.assertIn("Dauerhaftigkeit des Verzeichniseintrags konnte nicht bestaetigt werden", self.ausgabe)
        self.assertNotIn("KRITISCH", self.ausgabe)

    def test_rueckfall_dir_fsync_nicht_unterstuetzt_nur_warnung(self):
        self._pruefe_rueckfall_mit_warnung("nicht_unterstuetzt")
        self.assertIn("nicht unterstuetzt", self.ausgabe)

    def test_rueckfall_dir_fsync_oserror_nur_warnung(self):
        self._pruefe_rueckfall_mit_warnung("oserror")
        self.assertIn("WARNUNG: Dauerhaftigkeit nicht bestaetigt", self.ausgabe)

    def test_rueckfall_falscher_hash_trotz_dir_fsync_warnung_ist_exit8(self):
        self.baue()

        def anhaengen(quelle, ziel):
            with open(str(ziel), "ab") as datei:
                datei.write(b"X")

        code = self._lauf_mit_fehlgeschlagener_nachpruefung(
            extra=(self._dir_sync_im_rueckfall("oserror"), self._austausch_dann_manipulieren(anhaengen))
        )
        self.assertEqual(code, 8, self.ausgabe)
        self.assertIn("nicht dem Ursprungszustand", self.ausgabe)
        self.assertNotIn("Rueckfall erfolgreich", self.ausgabe)
        self.assertEqual(sha(self.sicherungen()[0]), self.h0)  # Sicherheitskopie bleibt erhalten
        self.assertEqual(sha(self.backup), self.h_backup)
        self.assertTrue(self.live.exists())

    def test_rueckfall_falscher_modus_trotz_dir_fsync_warnung_ist_exit8(self):
        self.baue()

        def modus_aendern(quelle, ziel):
            os.chmod(str(ziel), 0o600)

        code = self._lauf_mit_fehlgeschlagener_nachpruefung(
            extra=(self._dir_sync_im_rueckfall("nicht_unterstuetzt"),
                   self._austausch_dann_manipulieren(modus_aendern))
        )
        self.assertEqual(code, 8, self.ausgabe)
        self.assertIn("nicht dem Ursprungszustand", self.ausgabe)
        self.assertEqual(sha(self.live), self.h0)  # Inhalt stimmt, aber der Modus nicht
        self.assertEqual(modus(self.live), 0o600)
        self.assertEqual(sha(self.sicherungen()[0]), self.h0)

    def _pruefe_rueckfall_ohne_live_mit_warnung(self, art):
        self.baue(name=f"ohne_live_{art}")
        self.live.unlink()
        code = self._lauf_mit_fehlgeschlagener_nachpruefung(
            extra=(self._dir_sync_im_rueckfall(art),)
        )
        self.assertEqual(code, 7, self.ausgabe)
        # Ursprungszustand (keine Live-DB) wurde nach dem Umbenennen geprueft
        self.assertFalse(self.live.exists())
        umbenannt = list(self.tmp.glob(LIVE_NAME + ".restore_fehlgeschlagen_*"))
        self.assertEqual(len(umbenannt), 1)
        self.assertEqual(inhalt(umbenannt[0]), self.inhalt_backup)
        self.assertEqual(sha(self.backup), self.h_backup)
        self.kein_rest()
        self.assertIn("Dauerhaftigkeit des Verzeichniseintrags konnte nicht bestaetigt werden", self.ausgabe)
        self.assertIn("Ursprungszustand (keine Live-DB) wurde geprueft", self.ausgabe)

    def test_rueckfall_ohne_live_dir_fsync_nicht_unterstuetzt_nur_warnung(self):
        self._pruefe_rueckfall_ohne_live_mit_warnung("nicht_unterstuetzt")

    def test_rueckfall_ohne_live_dir_fsync_oserror_nur_warnung(self):
        self._pruefe_rueckfall_ohne_live_mit_warnung("oserror")

    def test_rueckfall_ohne_live_falscher_zustand_nach_umbenennen_ist_exit8(self):
        self.baue()
        self.live.unlink()

        def live_wieder_anlegen(quelle, ziel):
            Path(quelle).write_bytes(b"unerwartet")  # an der Live-Stelle liegt wieder eine Datei

        code = self._lauf_mit_fehlgeschlagener_nachpruefung(
            extra=(self._dir_sync_im_rueckfall("oserror"),
                   self._austausch_dann_manipulieren(live_wieder_anlegen))
        )
        self.assertEqual(code, 8, self.ausgabe)
        self.assertIn("nicht dem Ursprungszustand (keine Live-DB)", self.ausgabe)
        self.assertNotIn("Rueckfall erfolgreich", self.ausgabe)
        umbenannt = list(self.tmp.glob(LIVE_NAME + ".restore_fehlgeschlagen_*"))
        self.assertEqual(len(umbenannt), 1)  # die umbenannte Datei bleibt erhalten
        self.assertEqual(sha(self.backup), self.h_backup)


class TestSkriptEbene(unittest.TestCase):
    """145 als echtes Skript in einem temporaeren Ordner (wie in der Praxis)."""

    def umfeld(self, tmp):
        live = Path(tmp) / LIVE_NAME
        create_test_db(str(live))
        quelle = sqlite3.connect(str(live))
        ziel = sqlite3.connect(str(Path(tmp) / BACKUP_NAME))
        try:
            quelle.backup(ziel)
        finally:
            ziel.close()
            quelle.close()
        copy_script("05_backup_restore/136_backup_check.py", tmp)
        return copy_script("05_backup_restore/145_sql_restore.py", tmp), live

    def test_exitcodes_auf_skriptebene(self):
        with tempfile.TemporaryDirectory() as tmp:
            s145, live = self.umfeld(tmp)
            vorher = sha(live)
            r = run_script_in_cwd(s145, tmp, args=["--unbekannt"])
            self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
            r = run_script_in_cwd(s145, tmp, inputs="", args=["--pflicht", PFLICHT])
            self.assertEqual(r.returncode, 5, r.stdout + r.stderr)
            r = run_script_in_cwd(s145, tmp, inputs="nein\n", args=["--pflicht", PFLICHT])
            self.assertEqual(r.returncode, 5, r.stdout + r.stderr)
            r = run_script_in_cwd(s145, tmp, args=["--pflicht", PFLICHT, "--nur-pruefen"])
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(sha(live), vorher)
            self.assertFalse((Path(tmp) / "backups").exists())

    def test_symlink_live_db_auf_skriptebene_exit6(self):
        with tempfile.TemporaryDirectory() as tmp:
            s145, live = self.umfeld(tmp)
            ziel = Path(tmp) / "echtes_ziel.db"
            os.replace(str(live), str(ziel))
            os.symlink(str(ziel), str(live))
            vorher = sha(ziel)
            r = run_script_in_cwd(s145, tmp, inputs="JA\n", args=["--pflicht", PFLICHT])
            self.assertEqual(r.returncode, 6, r.stdout + r.stderr)
            self.assertTrue(live.is_symlink())
            self.assertEqual(os.readlink(str(live)), str(ziel))
            self.assertEqual(sha(ziel), vorher)
            self.assertFalse((Path(tmp) / "backups").exists())

    STUB_136 = (
        "import sys\n"
        "print('136-Ersatz: ok')\n"
        "sys.exit(0)\n"
    )

    def umfeld_mit_ascii_136(self, tmp):
        """Wie umfeld(), aber 136 wird durch einen ASCII-Ersatz ersetzt. Das echte 136 gibt Emojis
        aus, und 145 zeigt dessen Ausgabe unveraendert an; so bleibt die Ausgabe von 145 allein pruefbar."""
        s145, live = self.umfeld(tmp)
        (Path(tmp) / "136_backup_check.py").write_text(self.STUB_136, encoding="ascii")
        return s145, live

    def test_quelltext_ist_ascii(self):
        quelltext = (repo_root() / "05_backup_restore" / "145_sql_restore.py").read_text(encoding="utf-8")
        self.assertTrue(quelltext.isascii(), "145 muss ASCII-only sein")

    def test_gesamte_ausgabe_ist_ascii_bei_erfolg(self):
        with tempfile.TemporaryDirectory() as tmp:
            s145, _live = self.umfeld_mit_ascii_136(tmp)
            r = run_script_in_cwd(s145, tmp, inputs="JA\n", args=["--pflicht", PFLICHT])
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("SUCCESS: Die Live-DB wurde aus dem Backup wiederhergestellt.", r.stdout)
            self.assertTrue(r.stdout.isascii(), "stdout enthaelt Nicht-ASCII-Zeichen")
            self.assertTrue(r.stderr.isascii(), "stderr enthaelt Nicht-ASCII-Zeichen")

    def test_gesamte_ausgabe_ist_ascii_bei_abbruechen(self):
        with tempfile.TemporaryDirectory() as tmp:
            s145, live = self.umfeld_mit_ascii_136(tmp)
            r = run_script_in_cwd(s145, tmp, inputs="nein\n", args=["--pflicht", PFLICHT])
            self.assertEqual(r.returncode, 5, r.stdout + r.stderr)
            self.assertTrue(r.stdout.isascii() and r.stderr.isascii())
            ziel = Path(tmp) / "echtes_ziel.db"
            os.replace(str(live), str(ziel))
            os.symlink(str(ziel), str(live))
            r = run_script_in_cwd(s145, tmp, inputs="JA\n", args=["--pflicht", PFLICHT])
            self.assertEqual(r.returncode, 6, r.stdout + r.stderr)
            self.assertTrue(r.stdout.isascii() and r.stderr.isascii())

    def test_keine_resourcewarning(self):
        with tempfile.TemporaryDirectory() as tmp:
            s145, _live = self.umfeld(tmp)
            umgebung = dict(os.environ, PYTHONWARNINGS="error::ResourceWarning")
            r = subprocess.run(
                [sys.executable, s145, "--pflicht", PFLICHT],
                cwd=tmp, input="JA\n", text=True, capture_output=True, env=umgebung,
            )
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertNotIn("ResourceWarning", r.stderr + r.stdout)


if __name__ == "__main__":
    unittest.main()
