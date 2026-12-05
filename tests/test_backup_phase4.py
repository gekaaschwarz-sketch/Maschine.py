"""Phase 4: 178 (Backup erstellen) und 130 (Bestand pruefen). Nur temporaere Daten."""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from tests.helpers import copy_script

DB = "speditions_tresor.db"
REG = ".rotation_register.json"
LOCK = ".backup_rotation.lock"


class Basis(unittest.TestCase):
    unterordner = False

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="phase 4 ")
        self.addCleanup(tmp.cleanup)
        self.basis = Path(tmp.name).resolve()
        self.skripte = self.basis / "05_backup_restore" if self.unterordner else self.basis
        self.skripte.mkdir(exist_ok=True)
        for name in ("130_backup_clean.py", "136_backup_check.py", "178_backup_rotation.py"):
            copy_script("05_backup_restore/" + name, str(self.skripte))
        self.backups = self.basis / "backups"
        self.db_anlegen(self.basis / DB)
        alt = os.getcwd()
        os.chdir(self.basis)
        self.addCleanup(os.chdir, alt)

    def db_anlegen(self, pfad):
        verbindung = sqlite3.connect(pfad)
        for tabelle in ("fleet_trucks", "kunden", "system_log"):
            verbindung.execute(f"CREATE TABLE {tabelle} (id INTEGER)")
        verbindung.commit()
        verbindung.close()

    def modul(self, nummer):
        datei = {178: "178_backup_rotation.py", 130: "130_backup_clean.py"}[nummer]
        spec = importlib.util.spec_from_file_location(f"skript{nummer}", self.skripte / datei)
        modul = importlib.util.module_from_spec(spec)
        with mock.patch.object(sys, "dont_write_bytecode", True):
            spec.loader.exec_module(modul)
        return modul

    def lauf(self, nummer, *args, modul=None):
        modul = modul or self.modul(nummer)
        puffer = io.StringIO()
        with contextlib.redirect_stdout(puffer):
            code = modul.main(list(args))
        self.ausgabe = puffer.getvalue()
        return code

    def register(self):
        return json.loads((self.backups / REG).read_text())["backups"]

    def eintragen(self, name, inhalt=None, anlegen=True):
        """Legt Datei und passenden Registereintrag an."""
        self.backups.mkdir(exist_ok=True)
        pfad = self.backups / name
        if inhalt is None:
            self.db_anlegen(pfad)
            daten = pfad.read_bytes()
        else:
            pfad.write_bytes(inhalt)
            daten = inhalt
        eintraege = self.register() if (self.backups / REG).exists() else []
        eintraege.append({"name": name, "size_bytes": len(daten),
                          "sha256": hashlib.sha256(daten).hexdigest(),
                          "created_utc": "2020-01-01T00:00:00Z"})
        (self.backups / REG).write_text(json.dumps({"version": 1, "backups": eintraege}))
        if not anlegen:
            pfad.unlink()

    def abbild(self):
        ergebnis = {}
        for pfad in sorted(self.basis.rglob("*")):
            info = os.lstat(pfad)
            inhalt = pfad.read_bytes() if pfad.is_file() and not pfad.is_symlink() else None
            ergebnis[str(pfad)] = (info.st_ino, info.st_mode, inhalt)
        return ergebnis

    def checker(self, code):
        (self.skripte / "136_backup_check.py").write_text(f"raise SystemExit({code})\n")

    def namen(self, muster):
        return sorted(p.name for p in self.backups.glob(muster))


class Test178(Basis):
    def test_creates_registers_and_keeps_everything(self):
        for tag in range(1, 6):
            self.eintragen(f"tresor_backup_2020010{tag}_000000Z.db")
        for name in ("vor_restore_x.db", "vor_migration_x.db", "fremd.db"):
            (self.backups / name).write_text(name)
        (self.backups / "tot").symlink_to("nirgendwo")
        vorher = self.abbild()
        self.assertEqual(self.lauf(178), 0, self.ausgabe)
        nachher = self.abbild()
        for pfad, wert in vorher.items():
            if not pfad.endswith(REG):
                self.assertEqual(nachher[pfad], wert, pfad)
        self.assertEqual(len(self.register()), 6)
        neu = self.backups / self.register()[-1]["name"]
        self.assertEqual(os.stat(neu).st_nlink, 1)
        self.assertEqual(os.stat(neu).st_mode & 0o777, 0o600)
        self.assertEqual(self.namen("tmp_*"), [])

    def test_wrong_arguments_and_wrong_folder(self):
        self.assertEqual(self.lauf(178, "--loeschen"), 4)
        with tempfile.TemporaryDirectory() as fremd:
            os.chdir(fremd)
            self.assertEqual(self.lauf(178), 6)
            os.chdir(self.basis)
        self.assertFalse(self.backups.exists())

    def test_missing_and_symlinked_live_db(self):
        (self.basis / DB).rename(self.basis / "echt.db")
        self.assertEqual(self.lauf(178), 1)
        (self.basis / DB).symlink_to("echt.db")
        self.assertEqual(self.lauf(178), 6)
        self.assertFalse(self.backups.exists())

    def test_symlinked_backups_folder(self):
        (self.basis / "woanders").mkdir()
        self.backups.symlink_to("woanders")
        self.assertEqual(self.lauf(178), 6)
        self.assertEqual(self.lauf(130), 6)
        self.assertEqual(list((self.basis / "woanders").iterdir()), [])

    def test_invalid_registers(self):
        self.backups.mkdir()
        for text in ("kein json", '{"version": 2, "backups": []}',
                     '{"version": true, "backups": []}',
                     '{"version": 1, "backups": [{"name": "../x"}]}'):
            (self.backups / REG).write_text(text)
            self.assertEqual(self.lauf(178), 6, text)
            self.assertEqual(self.lauf(178, "--nur-pruefen"), 6, text)
            self.assertEqual(self.lauf(130), 6, text)
            self.assertNotIn("Feste Sicherung", self.ausgabe)
        self.assertEqual(self.namen("tresor_*"), [])

    def test_checker_results(self):
        for rueckgabe, erwartet in ((1, 3), (2, 2), (3, 2), (4, 3), (77, 3)):
            self.checker(rueckgabe)
            self.assertEqual(self.lauf(178), erwartet, rueckgabe)
            self.assertEqual(self.namen("t*"), [])
            self.assertFalse((self.backups / REG).exists())
        (self.skripte / "136_backup_check.py").unlink()
        self.assertEqual(self.lauf(178), 3)

    def test_invalid_source_is_not_published(self):
        (self.basis / DB).write_bytes(b"keine datenbank" * 100)
        self.assertEqual(self.lauf(178), 7, self.ausgabe)
        self.assertEqual(self.namen("t*"), [])

    def test_name_collision(self):
        modul = self.modul(178)
        fest = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)

        class Uhr(datetime):
            @classmethod
            def now(cls, tz=None):
                return fest

        self.backups.mkdir()
        (self.backups / "tresor_backup_20260102_030405Z.db").symlink_to("nirgendwo")
        with mock.patch.object(modul, "datetime", Uhr):
            self.assertEqual(self.lauf(178, modul=modul), 6)
            self.assertEqual(self.lauf(178, "--nur-pruefen", modul=modul), 6)

    def test_temp_unlink_failure(self):
        echt = os.unlink

        def kaputt(pfad, *a, **k):
            if str(pfad).endswith(".part"):
                raise OSError("simuliert")
            return echt(pfad, *a, **k)

        with mock.patch("os.unlink", kaputt):
            self.assertEqual(self.lauf(178), 8, self.ausgabe)
        self.assertFalse((self.backups / REG).exists())
        self.assertEqual(len(self.namen("t*")), 2)
        self.assertIn(".part", self.ausgabe)

    def test_directory_sync_failures(self):
        for nummer, registriert in ((1, False), (2, True)):
            self.setUp()
            self.backups.mkdir()
            modul = self.modul(178)
            echt, aufrufe = modul.ordner_synchronisieren, []

            def kaputt(ordner):
                aufrufe.append(ordner)
                if len(aufrufe) == nummer:
                    raise OSError("simuliert")
                echt(ordner)

            with mock.patch.object(modul, "ordner_synchronisieren", kaputt):
                self.assertEqual(self.lauf(178, modul=modul), 8, self.ausgabe)
            self.assertEqual(len(self.namen("tresor_*")), 1)
            self.assertEqual((self.backups / REG).exists(), registriert)

    def test_register_write_failure(self):
        self.eintragen("tresor_backup_20200101_000000Z.db")
        vorher = (self.backups / REG).read_bytes()
        with mock.patch("os.replace", side_effect=OSError("simuliert")):
            self.assertEqual(self.lauf(178), 8, self.ausgabe)
        self.assertEqual((self.backups / REG).read_bytes(), vorher)
        self.assertEqual(len(self.namen("tresor_*")), 2)
        self.assertEqual(self.namen(REG + ".tmp_*"), [])

    def test_foreign_temp_file_survives(self):
        self.backups.mkdir()
        fremd = self.backups / f"tmp_tresor_backup_{os.getpid()}.part"
        fremd.write_text("fremd")
        self.assertEqual(self.lauf(178), 6)
        self.assertEqual(fremd.read_text(), "fremd")

    def test_check_only_changes_nothing(self):
        vorher = self.abbild()
        with mock.patch.dict(sys.modules, {"fcntl": None}):
            self.assertEqual(self.lauf(178, "--nur-pruefen"), 0, self.ausgabe)
        self.assertEqual(self.abbild(), vorher)

    def test_without_fcntl_nothing_is_created(self):
        with mock.patch.dict(sys.modules, {"fcntl": None}):
            self.assertEqual(self.lauf(178), 9)
        self.assertFalse(self.backups.exists())

    def test_busy_lock(self):
        import fcntl
        self.backups.mkdir()
        fd = os.open(self.backups / LOCK, os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.assertEqual(self.lauf(178), 9)
        self.assertEqual(self.lauf(130), 9)


class TestUnterordner(Basis):
    unterordner = True

    def test_uses_project_root_from_both_folders(self):
        os.chdir(self.skripte)
        self.assertEqual(self.lauf(178), 0, self.ausgabe)
        self.assertTrue((self.backups / REG).exists())
        self.assertFalse((self.skripte / "backups").exists())
        os.chdir(self.basis)
        self.assertEqual(self.lauf(130), 0, self.ausgabe)
        self.assertIn("stimmen mit der Live-Datenbank", self.ausgabe)


class Test130(Basis):
    def test_missing_folder_is_not_created(self):
        vorher = self.abbild()
        with mock.patch.dict(sys.modules, {"fcntl": None}):
            self.assertEqual(self.lauf(130), 0, self.ausgabe)
        self.assertEqual(self.abbild(), vorher)

    def test_only_lock_file_is_added(self):
        self.eintragen("tresor_backup_20200101_000000Z.db")
        vorher = self.abbild()
        self.assertEqual(self.lauf(130), 0, self.ausgabe)
        nachher = self.abbild()
        self.assertEqual(set(nachher) - set(vorher), {str(self.backups / LOCK)})
        for pfad, wert in vorher.items():
            self.assertEqual(nachher[pfad], wert)

    def test_mismatch_and_missing_file(self):
        self.eintragen("tresor_backup_20200101_000000Z.db", anlegen=False)
        self.eintragen("tresor_backup_20200102_000000Z.db")
        (self.backups / "tresor_backup_20200102_000000Z.db").write_text("anders")
        self.checker(77)
        self.assertEqual(self.lauf(130), 6, self.ausgabe)
        self.assertIn("Datei fehlt", self.ausgabe)
        self.assertIn("weicht ab", self.ausgabe)
        self.assertNotIn("Pruefe das neueste", self.ausgabe)

    def test_only_newest_is_checked_and_future_is_skipped(self):
        self.eintragen("tresor_backup_20200101_000000Z.db", inhalt=b"kaputt")
        self.eintragen("tresor_backup_20200102_000000Z.db")
        zukunft = datetime.now(timezone.utc) + timedelta(days=3)
        self.eintragen(f"tresor_backup_{zukunft:%Y%m%d_%H%M%S}Z.db", inhalt=b"kaputt")
        self.assertEqual(self.lauf(130), 0, self.ausgabe)
        self.assertIn("Zukunft", self.ausgabe)

    def test_newest_invalid(self):
        self.eintragen("tresor_backup_20200101_000000Z.db", inhalt=b"kaputt" * 100)
        self.assertEqual(self.lauf(130), 2, self.ausgabe)
        (self.skripte / "136_backup_check.py").unlink()
        self.assertEqual(self.lauf(130), 3)

    def test_empty_register_and_delete_option(self):
        self.backups.mkdir()
        self.checker(77)
        self.assertEqual(self.lauf(130), 0, self.ausgabe)
        vorher = self.abbild()
        self.assertEqual(self.lauf(130, "--loeschen"), 4)
        self.assertEqual(self.abbild(), vorher)


if __name__ == "__main__":
    unittest.main()
