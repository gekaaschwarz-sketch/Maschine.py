# 130_backup_clean.py
# Zeigt und prueft den Sicherungsbestand. Loescht und veraendert keine Sicherungen.
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASIS_UNTERORDNER = "05_backup_restore"
REGISTER_NAME = ".rotation_register.json"
SPERRE_NAME = ".backup_rotation.lock"
FESTE_SICHERUNG = "speditions_tresor_BACKUP.db"
NAMENSMUSTER = re.compile(r"tresor_backup_([0-9]{8}_[0-9]{6})Z\.db")
FELDER = {"name", "size_bytes", "sha256", "created_utc"}


class Abbruch(Exception):
    def __init__(self, code, meldung):
        super().__init__(meldung)
        self.code = code


def ordner_bestimmen():
    skriptordner = Path(__file__).resolve().parent
    basis = skriptordner.parent if skriptordner.name == BASIS_UNTERORDNER else skriptordner
    if Path.cwd().resolve() not in (skriptordner, basis):
        raise Abbruch(6, f"Unzulaessiger Aufrufordner: {Path.cwd()}")
    return skriptordner, basis


def zustand(pfad):
    """lstat ohne Symlink-Folgen; None, wenn es den Eintrag nicht gibt."""
    try:
        return os.lstat(pfad)
    except FileNotFoundError:
        return None


def ordner_pruefen(backups):
    """True: echtes Verzeichnis. False: fehlt. Sonst Schutzabbruch."""
    info = zustand(backups)
    if info is None:
        return False
    if not stat.S_ISDIR(info.st_mode):
        raise Abbruch(6, f"Kein echtes Verzeichnis (evtl. Symlink): {backups}")
    return True


def zeit_aus_name(name):
    treffer = NAMENSMUSTER.fullmatch(name)
    if not treffer:
        return None
    try:
        zeit = datetime.strptime(treffer.group(1), "%Y%m%d_%H%M%S")
    except ValueError:
        return None
    return zeit.replace(tzinfo=timezone.utc)


def eintrag_gueltig(eintrag):
    if not isinstance(eintrag, dict) or set(eintrag) != FELDER:
        return False
    name, groesse = eintrag["name"], eintrag["size_bytes"]
    summe, erstellt = eintrag["sha256"], eintrag["created_utc"]
    if not isinstance(name, str) or zeit_aus_name(name) is None:
        return False
    if type(groesse) is not int or groesse < 0:
        return False
    if not isinstance(summe, str) or not re.fullmatch(r"[0-9a-f]{64}", summe):
        return False
    if not isinstance(erstellt, str) or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", erstellt):
        return False
    try:
        datetime.strptime(erstellt, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return False
    return True


def oeffnen_ohne_folgen(pfad, flags, modus=0o600):
    return os.open(pfad, flags | os.O_NOFOLLOW | os.O_NONBLOCK, modus)


def register_lesen(pfad):
    """Liste der Eintraege; None, wenn es kein Register gibt."""
    fehler = Abbruch(6, f"Register ungueltig oder nicht lesbar: {pfad}")
    try:
        info = zustand(pfad)
        if info is None:
            return None
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise fehler
        with os.fdopen(oeffnen_ohne_folgen(pfad, os.O_RDONLY), "rb") as datei:
            daten = json.loads(datei.read().decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        raise fehler
    if (not isinstance(daten, dict) or set(daten) != {"version", "backups"}
            or type(daten["version"]) is not int or daten["version"] != 1
            or not isinstance(daten["backups"], list)
            or not all(eintrag_gueltig(e) for e in daten["backups"])):
        raise fehler
    namen = [e["name"] for e in daten["backups"]]
    if len(namen) != len(set(namen)):
        raise fehler
    return daten["backups"]


def pruefsumme(pfad):
    """(Groesse, SHA-256) einer Datei, ohne Symlinks zu folgen."""
    summe = hashlib.sha256()
    groesse = 0
    with os.fdopen(oeffnen_ohne_folgen(pfad, os.O_RDONLY), "rb") as datei:
        for block in iter(lambda: datei.read(1024 * 1024), b""):
            summe.update(block)
            groesse += len(block)
    return groesse, summe.hexdigest()


def abweichung(backups, eintrag):
    """None, wenn Datei und Registereintrag zusammenpassen, sonst der Grund."""
    pfad = backups / eintrag["name"]
    try:
        info = zustand(pfad)
        if info is None:
            return "Datei fehlt"
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return "keine regulaere Datei mit genau einem Link"
        groesse, summe = pruefsumme(pfad)
    except OSError as fehler:
        return f"nicht lesbar ({fehler})"
    if groesse != eintrag["size_bytes"]:
        return "Groesse weicht ab"
    if summe != eintrag["sha256"]:
        return "SHA-256 weicht ab"
    return None


def bestand_anzeigen(basis, backups, eintraege):
    """Zeigt den Bestand. Liefert (geeignete Namen, Anzahl Abweichungen). Nur lesend."""
    print(f"Basisordner:     {basis}")
    print(f"Backup-Ordner:   {backups}")
    fest = basis / FESTE_SICHERUNG
    print(f"Feste Sicherung: {fest} ({'vorhanden' if os.path.lexists(fest) else 'fehlt'})")
    print(f"Register:        {backups / REGISTER_NAME}")
    if eintraege is None:
        print("Kein Register vorhanden: leerer Registerbestand.")
        eintraege = []
    grenze = datetime.now(timezone.utc) + timedelta(hours=24)
    geeignet, abweichungen = [], 0
    for eintrag in eintraege:
        name = eintrag["name"]
        grund = abweichung(backups, eintrag)
        if grund:
            abweichungen += 1
            print(f"  UNGUELTIG     {name}: {grund}")
        elif zeit_aus_name(name) > grenze:
            print(f"  UEBERSPRUNGEN {name}: Zeitstempel mehr als 24 Stunden in der Zukunft")
        else:
            geeignet.append(name)
            print(f"  REGISTRIERT   {name}")
    registriert = {e["name"] for e in eintraege}
    if os.path.isdir(backups):
        try:
            namen = sorted(os.listdir(backups))
        except OSError as fehler:
            raise Abbruch(6, f"Backup-Ordner nicht lesbar: {fehler}")
        for name in namen:
            if name in registriert or name in (REGISTER_NAME, SPERRE_NAME):
                continue
            if name.startswith("vor_restore_") or name.startswith("vor_migration_"):
                art = "Schutzdatei"
            elif name.startswith("tmp_tresor_backup_") or name.startswith(REGISTER_NAME + ".tmp_"):
                art = "zurueckgebliebene Tempdatei"
            else:
                art = "nicht registriert"
            print(f"  UNANGETASTET  {name}: {art}")
    return geeignet, abweichungen


def sperre_nehmen(backups):
    """Oeffnet bzw. legt die Sperrdatei an und sperrt sie. Liefert den Deskriptor."""
    fcntl = fcntl_laden()
    pfad = backups / SPERRE_NAME
    fehler = Abbruch(6, f"Sperrdatei in unzulaessigem Zustand: {pfad}")
    try:
        try:
            fd = oeffnen_ohne_folgen(pfad, os.O_RDWR | os.O_CREAT | os.O_EXCL)
            os.fchmod(fd, 0o600)
        except FileExistsError:
            fd = oeffnen_ohne_folgen(pfad, os.O_RDWR)
    except OSError:
        raise fehler
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o600):
        os.close(fd)
        raise fehler
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise Abbruch(9, "Sperre belegt oder nicht verfuegbar.")
    return fd


def fcntl_laden():
    try:
        import fcntl
        fcntl.flock, fcntl.LOCK_EX, fcntl.LOCK_NB
    except (ImportError, AttributeError):
        raise Abbruch(9, "fcntl/flock ist auf diesem System nicht verfuegbar.")
    return fcntl


def checker_pfad(skriptordner):
    pfad = skriptordner / "136_backup_check.py"
    if not pfad.is_file():
        raise Abbruch(3, f"Pruefskript fehlt: {pfad}")
    return pfad


def checker_ausfuehren(skriptordner, basis, ziel):
    """Startet 136. 0 = bestanden; 2/3 -> Exitcode 2; alles andere -> Exitcode 3."""
    checker = checker_pfad(skriptordner)
    sys.stdout.flush()
    try:
        lauf = subprocess.run(
            [sys.executable, str(checker), str(ziel)], cwd=str(basis),
            capture_output=True, env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    except OSError as fehler:
        raise Abbruch(3, f"Pruefskript nicht startbar: {fehler}")
    ausgabe = lauf.stdout + lauf.stderr
    print(ausgabe.decode("utf-8", "replace").encode("ascii", "ignore").decode("ascii"))
    if lauf.returncode in (2, 3):
        raise Abbruch(2, f"Sicherung besteht die Pruefung nicht (136: {lauf.returncode}).")
    if lauf.returncode != 0:
        raise Abbruch(3, f"Pruefung nicht ordentlich durchgefuehrt (136: {lauf.returncode}).")


HINWEIS = ("136 prueft SQLite-Integritaet und erforderliche Tabellen, "
           "nicht fachliche Vollstaendigkeit oder Aktualitaet.")


def pruefen():
    skriptordner, basis = ordner_bestimmen()
    backups = basis / "backups"
    if not ordner_pruefen(backups):
        print("Backup-Ordner fehlt (es wird nichts angelegt).")
        bestand_anzeigen(basis, backups, None)
        print(HINWEIS)
        return
    sperre = sperre_nehmen(backups)
    try:
        eintraege = register_lesen(backups / REGISTER_NAME)
        geeignet, abweichungen = bestand_anzeigen(basis, backups, eintraege)
        if abweichungen:
            print(HINWEIS)
            raise Abbruch(6, f"{abweichungen} Abweichung(en) zwischen Register und Dateien.")
        if geeignet:
            neuestes = max(geeignet, key=zeit_aus_name)
            print(f"Pruefe das neueste registrierte Backup: {neuestes}")
            checker_ausfuehren(skriptordner, basis, backups / neuestes)
        else:
            print("Hinweis: Kein geeignetes registriertes Backup, 136 wird nicht gestartet.")
        print(HINWEIS)
    finally:
        os.close(sperre)


def main(argumente=None):
    argumente = sys.argv[1:] if argumente is None else argumente
    print("--- BACKUP-BESTANDSPRUEFUNG ---")
    try:
        if argumente:
            raise Abbruch(4, "130 kennt keine Optionen und loescht nichts.")
        pruefen()
    except Abbruch as abbruch:
        print(f"ABBRUCH ({abbruch.code}): {abbruch}")
        return abbruch.code
    except OSError as fehler:
        print(f"ABBRUCH (6): Zustand nicht sicher behandelbar: {fehler}")
        return 6
    return 0


if __name__ == "__main__":
    sys.exit(main())
