import hashlib
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from tests.helpers import copy_script, create_test_db, run_script_in_cwd, query_count

REPO_DB = "speditions_tresor.db"
PFLICHT_ARGS = ["--pflicht", "fleet_trucks"]  # Test-DBs haben nur diese Tabelle


def sha256_of(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class TestBackupFileLevel(unittest.TestCase):

    def test_backup_roundtrip(self):
        """129 -> 136 -> 145: create backup, change live DB, restore (JA) and compare counts."""
        with tempfile.TemporaryDirectory() as tmp:
            dst_db = Path(tmp) / REPO_DB
            create_test_db(str(dst_db))

            s129 = copy_script('05_backup_restore/129_sql_backup.py', tmp)
            s136 = copy_script('05_backup_restore/136_backup_check.py', tmp)
            s145 = copy_script('05_backup_restore/145_sql_restore.py', tmp)

            r = run_script_in_cwd(s129, tmp)
            self.assertEqual(r.returncode, 0, msg=(r.stdout + r.stderr))
            backup_path = Path(tmp) / 'speditions_tresor_BACKUP.db'
            self.assertTrue(backup_path.exists())

            conn = sqlite3.connect(str(backup_path))
            cur = conn.cursor()
            cur.execute('PRAGMA integrity_check;')
            result = cur.fetchone()[0]
            conn.close()
            self.assertEqual(result, 'ok')

            orig_count = query_count(str(dst_db), 'fleet_trucks')

            # Live-DB nach dem Backup veraendern, damit der Restore etwas beweisen muss
            conn = sqlite3.connect(str(dst_db))
            conn.execute("DELETE FROM fleet_trucks WHERE id = 'HH-99'")
            conn.commit()
            conn.close()
            self.assertEqual(query_count(str(dst_db), 'fleet_trucks'), orig_count - 1)

            r2 = run_script_in_cwd(s145, tmp, inputs="JA\n", args=PFLICHT_ARGS)
            self.assertEqual(r2.returncode, 0, msg=(r2.stdout + r2.stderr))

            live_count = query_count(str(dst_db), 'fleet_trucks')
            self.assertEqual(live_count, orig_count)

            # Die Sicherheitskopie enthaelt den Zustand der Live-DB vor dem Restore
            sicherungen = sorted((Path(tmp) / 'backups').glob('vor_restore_*.db'))
            self.assertEqual(len(sicherungen), 1)
            self.assertEqual(query_count(str(sicherungen[0]), 'fleet_trucks'), orig_count - 1)

    def test_backup_missing_handling(self):
        """When no backup exists, 136 returns 1 and 145 returns 1 without touching the live DB."""
        with tempfile.TemporaryDirectory() as tmp:
            dst_db = Path(tmp) / REPO_DB
            create_test_db(str(dst_db))

            s136 = copy_script('05_backup_restore/136_backup_check.py', tmp)
            s145 = copy_script('05_backup_restore/145_sql_restore.py', tmp)

            backup_path = Path(tmp) / 'speditions_tresor_BACKUP.db'
            if backup_path.exists():
                backup_path.unlink()
            live_before = sha256_of(dst_db)

            r = run_script_in_cwd(s136, tmp)
            self.assertEqual(r.returncode, 1, msg=(r.stdout + r.stderr))

            r2 = run_script_in_cwd(s145, tmp, inputs="JA\n", args=PFLICHT_ARGS)
            self.assertEqual(r2.returncode, 1, msg=(r2.stdout + r2.stderr))
            self.assertTrue(dst_db.exists())
            self.assertEqual(sha256_of(dst_db), live_before)
            self.assertFalse((Path(tmp) / 'backups').exists())

    def test_backup_rotation_keeps_existing_files(self):
        """178 creates and registers one new backup and keeps all existing files."""
        with tempfile.TemporaryDirectory() as tmp:
            dst_db = Path(tmp) / REPO_DB
            create_test_db(str(dst_db))
            conn = sqlite3.connect(str(dst_db))
            conn.execute("CREATE TABLE kunden (id INTEGER)")
            conn.execute("CREATE TABLE system_log (id INTEGER)")
            conn.commit()
            conn.close()

            backups_dir = Path(tmp) / 'backups'
            backups_dir.mkdir()
            for i in range(1, 6):
                (backups_dir / f'tresor_backup_2020010{i}_000000.db').write_text('x')
            before = {p.name: sha256_of(p) for p in backups_dir.iterdir()}

            copy_script('05_backup_restore/136_backup_check.py', tmp)
            s178 = copy_script('05_backup_restore/178_backup_rotation.py', tmp)
            r = run_script_in_cwd(s178, tmp)
            self.assertEqual(r.returncode, 0, msg=(r.stdout + r.stderr))

            for name, summe in before.items():
                self.assertEqual(sha256_of(backups_dir / name), summe)
            neue = list(backups_dir.glob('tresor_backup_*Z.db'))
            self.assertEqual(len(neue), 1)
            register = (backups_dir / '.rotation_register.json').read_text()
            self.assertIn(neue[0].name, register)

    def test_corrupted_backup_detection_and_restore_behavior(self):
        """A corrupted backup is detected by 136 and refused by 145: exit code 2, live DB unchanged."""
        with tempfile.TemporaryDirectory() as tmp:
            dst_db = Path(tmp) / REPO_DB
            create_test_db(str(dst_db))

            s129 = copy_script('05_backup_restore/129_sql_backup.py', tmp)
            s136 = copy_script('05_backup_restore/136_backup_check.py', tmp)
            s145 = copy_script('05_backup_restore/145_sql_restore.py', tmp)

            r = run_script_in_cwd(s129, tmp)
            self.assertEqual(r.returncode, 0)
            backup_path = Path(tmp) / 'speditions_tresor_BACKUP.db'
            self.assertTrue(backup_path.exists())

            with open(backup_path, 'rb+') as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                truncate_to = max(0, size - 100)
                f.truncate(truncate_to)

            conn = sqlite3.connect(str(backup_path))
            cur = conn.cursor()
            try:
                cur.execute('PRAGMA integrity_check;')
                res = cur.fetchone()
            except sqlite3.DatabaseError:
                res = (None,)
            conn.close()
            self.assertNotEqual(res, ('ok',))

            orig_count = query_count(str(dst_db), 'fleet_trucks')
            live_before = sha256_of(dst_db)

            r2 = run_script_in_cwd(s145, tmp, inputs="JA\n", args=PFLICHT_ARGS)
            self.assertEqual(r2.returncode, 2, msg=(r2.stdout + r2.stderr))

            # Die Live-DB bleibt unveraendert und intakt
            self.assertEqual(sha256_of(dst_db), live_before)
            conn2 = sqlite3.connect(str(dst_db))
            cur2 = conn2.cursor()
            cur2.execute('PRAGMA integrity_check;')
            live_res = cur2.fetchone()
            conn2.close()
            self.assertEqual(live_res, ('ok',))
            self.assertEqual(query_count(str(dst_db), 'fleet_trucks'), orig_count)
            self.assertFalse((Path(tmp) / 'backups').exists())


if __name__ == '__main__':
    unittest.main()
