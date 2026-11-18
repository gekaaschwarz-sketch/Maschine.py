import hashlib
import os
import sqlite3
import stat
import subprocess
import sys
from datetime import datetime
from pathlib import Path

# Aufruf (im Projektordner): python3 05_backup_restore/145_sql_restore.py [--pflicht t1,t2] [--nur-pruefen]
#
# Ablauf (Kurzfassung):
#   1. Backup pruefen (Datei vorhanden, nicht identisch mit Live-DB, 136 meldet Exitcode 0)
#   2. Live-DB schuetzen (keine -journal/-wal/-shm, keine Temp-Reste, gleicher Besitzer)
#   3. Ausdrueckliche Bestaetigung "JA" (--nur-pruefen endet vorher, ohne Schreibzugriff)
#   4. Sicherheitskopie der Live-DB (Rohkopie, Hash H0/H1/H2) in backups/vor_restore_*.db
#   5. Backup per SQLite-Backup-API in eine Temp-Datei neben der Live-DB, 136 prueft sie
#   6. Modus der Live-DB uebernehmen, fsync, os.replace(), fsync des Ordners
#   7. Nachpruefung; bei Fehler Rueckfall auf die Sicherheitskopie (Rohkopie, Hash gleich H0)
#
# Grenze: Die Schutzpruefung ist Best-Effort. Auf Linux gelingt os.replace() auch bei einer
# geoeffneten Datei. Vor dem Restore muessen alle Programme geschlossen sein, die die
# Datenbank benutzen.
#
# Exitcodes (fuer Skripte und Tests):
#   0 = Restore erfolgreich (bei --nur-pruefen: alle Pruefungen bestanden, nichts geaendert)
#   1 = Backup-Datei fehlt
#   2 = Backup ungueltig (136 meldet einen Fehler, auch fehlende Pflichttabelle)
#   3 = Pruefroutine 136 nicht gefunden oder nicht startbar
#   4 = falscher Aufruf
#   5 = Abbruch durch Nutzer (keine JA-Bestaetigung)
#   6 = Schutzabbruch, Live-DB unveraendert (Journal/WAL/shm, Temp-Rest auch als toter
#       Link, Live-DB oder Sicherungsordner ist ein Symlink, Sicherungsordner ist kein
#       Ordner, anderer Besitzer, Status der Live-DB nicht lesbar, Backup identisch mit
#       Live-DB, Sicherheitskopie nicht verifizierbar)
#   7 = Restore fehlgeschlagen, Live-DB im Ursprungszustand (vor dem Austausch gescheitert
#       oder Rueckfall erfolgreich)
#   8 = Restore fehlgeschlagen UND Rueckfall fehlgeschlagen (Notfall, nichts wird geloescht)

LIVE_DATEI = "speditions_tresor.db"
BACKUP_DATEI = "speditions_tresor_BACKUP.db"
SICHERUNG_ORDNER = "backups"
PRUEF_SKRIPT = "136_backup_check.py"
BLOCKGROESSE = 1024 * 1024

EXIT_OK = 0
EXIT_BACKUP_FEHLT = 1
EXIT_BACKUP_UNGUELTIG = 2
EXIT_PRUEFROUTINE = 3
EXIT_AUFRUF = 4
EXIT_NUTZERABBRUCH = 5
EXIT_SCHUTZ = 6
EXIT_RESTORE_FEHLER = 7
EXIT_RUECKFALL_FEHLER = 8


_HINWEIS_DAUERHAFTIGKEIT = (
    "WICHTIG: Die Dauerhaftigkeit des Verzeichniseintrags konnte nicht bestaetigt werden. "
    "Hash und Modus wurden geprueft und sind korrekt."
)


class AufrufFehler(Exception):
    pass


def meldung(text=""):
    try:
        print(text, flush=True)
    except UnicodeEncodeError:
        kodierung = getattr(sys.stdout, "encoding", None) or "ascii"
        print(text.encode(kodierung, "replace").decode(kodierung), flush=True)


# --- Hilfsfunktionen (Tests ersetzen einzelne davon, um Fehler gezielt auszuloesen) ---

def sha256_datei(pfad):
    h = hashlib.sha256()
    with open(pfad, "rb") as datei:
        while True:
            block = datei.read(BLOCKGROESSE)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def _kurz(hash_wert):
    return hash_wert[:16]


def _vorhanden(pfad):
    """True, wenn es den Pfad gibt - auch als ins Leere zeigender Symlink (exists() waere hier False)."""
    return os.path.lexists(str(pfad))


def _fd_modus_erzwingen(fd, modus_soll):
    """Setzt den Modus ausdruecklich (os.open() ist durch die umask eingeschraenkt) und prueft ihn.
    Auf Windows gibt es keine POSIX-Modi, dort entfaellt das."""
    if os.name == "nt" or not hasattr(os, "fchmod"):
        return
    os.fchmod(fd, modus_soll)
    ist = stat.S_IMODE(os.fstat(fd).st_mode)
    if ist != modus_soll:
        raise OSError(f"Dateimodus {oct(ist)} statt {oct(modus_soll)} (umask?)")


def _ordner_modus_erzwingen(pfad, modus_soll):
    """Wie _fd_modus_erzwingen, fuer einen NEU angelegten Ordner (os.mkdir() unterliegt der umask)."""
    if os.name == "nt":
        return
    os.chmod(str(pfad), modus_soll)
    ist = stat.S_IMODE(os.stat(str(pfad)).st_mode)
    if ist != modus_soll:
        raise OSError(f"Ordnermodus {oct(ist)} statt {oct(modus_soll)} (umask?)")


def _status_lesen(pfad):
    return os.stat(str(pfad))


def _besitzer_von(pfad):
    """(Benutzer-ID, Gruppen-ID) einer Datei; None, wenn das System keine IDs kennt (Windows)."""
    if not hasattr(os, "getuid"):
        return None
    status = _status_lesen(pfad)
    return (status.st_uid, status.st_gid)


def _rohkopie(quelle, ziel):
    """Bytegenaue Kopie in eine NEUE Datei (O_EXCL, Modus 0600). Ueberschreibt nie."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(str(ziel), flags, 0o600)
    try:
        _fd_modus_erzwingen(fd, 0o600)
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, "wb") as aus, open(quelle, "rb") as ein:
        while True:
            block = ein.read(BLOCKGROESSE)
            if not block:
                break
            aus.write(block)


def _temp_anlegen(pfad):
    """Leere Datei exklusiv mit Modus 0600 anlegen (nie mit zu weiten Rechten)."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(str(pfad), flags, 0o600)
    try:
        _fd_modus_erzwingen(fd, 0o600)
    finally:
        os.close(fd)


def _backup_api(quelle, ziel):
    """SQLite-Backup-API: Quelle nur lesend, Ziel ist die vorab angelegte Temp-Datei."""
    verbindung_quelle = sqlite3.connect(Path(quelle).resolve().as_uri() + "?mode=ro", uri=True)
    verbindung_ziel = sqlite3.connect(str(ziel))
    try:
        verbindung_quelle.backup(verbindung_ziel)
    finally:
        verbindung_ziel.close()
        verbindung_quelle.close()


def _sync_datei(pfad):
    """fsync auf eine Datei (sichert Daten und Metadaten wie den Modus)."""
    with open(str(pfad), "rb+") as datei:
        os.fsync(datei.fileno())


def _sync_verzeichnis(pfad):
    """fsync auf ein Verzeichnis (Verzeichniseintrag dauerhaft). Gibt False zurueck, wenn
    das Betriebssystem das nicht unterstuetzt (Windows)."""
    if os.name == "nt":
        return False
    fd = os.open(str(pfad), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    return True


def _verzeichnis_sichern(pfad):
    """fsync auf einen Ordner NACH einem erfolgreich ausgefuehrten Austausch.
    Ein Fehler hier macht den Austausch nicht rueckgaengig: es gibt nur eine Warnung.
    Gibt True zurueck, wenn die Dauerhaftigkeit bestaetigt wurde, sonst False."""
    try:
        if _sync_verzeichnis(pfad):
            return True
        meldung("Hinweis: fsync auf Verzeichnisse wird auf diesem System nicht unterstuetzt.")
    except OSError as fehler:
        meldung(f"WARNUNG: Dauerhaftigkeit nicht bestaetigt (fsync auf den Ordner: {fehler}).")
    return False


def _modus_am_fd(pfad, fd, modus_soll):
    """Setzt den endgueltigen Dateimodus ueber den offenen Deskriptor und prueft ihn."""
    if os.name == "nt" or not hasattr(os, "fchmod"):
        os.chmod(str(pfad), modus_soll)
    else:
        _fd_modus_erzwingen(fd, modus_soll)


def _sync_fd(pfad, fd):
    """fsync ueber den offenen Deskriptor."""
    os.fsync(fd)


def _modus_setzen_und_sichern(pfad, modus_soll):
    """Endgueltigen Modus setzen und die Datei per fsync sichern, ueber EINEN Deskriptor.
    Die Datei wird geoeffnet, solange sie noch den Modus 0600 hat (eigene Temp-Datei). Ein
    spaeteres erneutes Oeffnen zum Schreiben wuerde bei Modi wie 0400, 0444 oder 0000 scheitern.
    Reihenfolge immer: chmod -> fsync (-> danach os.replace)."""
    flags = os.O_RDWR | getattr(os, "O_BINARY", 0)
    fd = os.open(str(pfad), flags)
    try:
        _modus_am_fd(pfad, fd, modus_soll)
        _sync_fd(pfad, fd)
    finally:
        os.close(fd)


def _ersetzen(quelle, ziel):
    os.replace(str(quelle), str(ziel))


def _loeschen(pfad):
    os.remove(str(pfad))


def integritaet_pruefen(pfad):
    """Nur Dokumentation: liefert 'ok', 'FEHLER: ...' oder 'nicht lesbar (...)'."""
    verbindung = None
    try:
        verbindung = sqlite3.connect(Path(pfad).resolve().as_uri() + "?mode=ro", uri=True)
        ergebnis = verbindung.execute("PRAGMA integrity_check;").fetchall()
        if ergebnis == [("ok",)]:
            return "ok"
        return "FEHLER: " + "; ".join(str(zeile[0]) for zeile in ergebnis[:3])
    except sqlite3.Error as fehler:
        return f"nicht lesbar ({fehler})"
    finally:
        if verbindung is not None:
            verbindung.close()


def _pruefe_mit_136(pruefskript, datei, pflicht, arbeitsordner):
    """Startet 136 als eigenen Prozess und zeigt dessen Ausgabe an.
    Gibt den Exitcode zurueck (None = nicht startbar)."""
    befehl = [sys.executable, str(pruefskript), str(datei)]
    if pflicht:
        befehl += ["--pflicht", pflicht]
    umgebung = dict(os.environ, PYTHONIOENCODING="utf-8")
    try:
        ergebnis = subprocess.run(
            befehl, cwd=str(arbeitsordner), env=umgebung,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
    except OSError as fehler:
        meldung(f"FEHLER: Pruefroutine 136 nicht startbar: {fehler}")
        return None
    # stdout und stderr von 136 werden getrennt erfasst und unveraendert angezeigt: erst stdout, dann
    # stderr. Ihre zeitliche Mischung bleibt dabei nicht erhalten.
    if ergebnis.stdout:
        meldung(ergebnis.stdout.rstrip("\n"))
    if ergebnis.stderr:
        meldung(ergebnis.stderr.rstrip("\n"))
    return ergebnis.returncode


def _nachpruefung(live, soll_modus, pruefskript, pflicht):
    """Pruefung der neuen Live-DB nach dem Austausch: 136 und Dateimodus."""
    try:
        code = _pruefe_mit_136(pruefskript, live, pflicht, Path(live).parent)
        if code != 0:
            meldung(f"Nachpruefung: 136 meldet Exitcode {code}.")
            return False
        ist = stat.S_IMODE(os.stat(live).st_mode)
        if ist != soll_modus:
            meldung(f"Nachpruefung: Dateimodus {oct(ist)}, erwartet {oct(soll_modus)}.")
            return False
    except OSError as fehler:
        # Ein Dateisystemfehler zaehlt als fehlgeschlagene Nachpruefung -> kontrollierter Rueckfall.
        meldung(f"Nachpruefung: Dateisystemfehler: {fehler}")
        return False
    return True


# --- Sicherheitskopie ---

def _sicherheitskopie(live, ordner, h0):
    """Rohkopie der Live-DB nach <ordner>/vor_restore_<Zeitstempel>[_n].db.
    Gibt den Pfad zurueck. Wirft RuntimeError/OSError bei Fehlern (Kopie bleibt dann liegen)."""
    if ordner.is_symlink():
        raise RuntimeError(
            f"Der Sicherungsordner {ordner} ist ein symbolischer Link; es wird nichts angelegt"
        )
    ordner_neu = False
    if not _vorhanden(ordner):
        os.mkdir(str(ordner), 0o700)
        ordner_neu = True
        _ordner_modus_erzwingen(ordner, 0o700)
    stempel = datetime.now().strftime("%Y%m%d_%H%M%S")
    kopie = None
    for zaehler in range(1, 1000):
        zusatz = "" if zaehler == 1 else f"_{zaehler}"
        kandidat = ordner / f"vor_restore_{stempel}{zusatz}.db"
        try:
            _rohkopie(live, kandidat)
        except FileExistsError:
            continue
        kopie = kandidat
        break
    if kopie is None:
        raise RuntimeError("Kein freier Name fuer die Sicherheitskopie gefunden")

    meldung(f"Sicherheitskopie angelegt: {kopie}")
    _sync_datei(kopie)
    h1 = sha256_datei(live)
    h2 = sha256_datei(kopie)
    meldung(f"SHA-256 Live vor Kopie (H0):  {h0}")
    meldung(f"SHA-256 Live nach Kopie (H1): {h1}")
    meldung(f"SHA-256 Sicherheitskopie (H2): {h2}")
    if not (h0 == h1 == h2):
        raise RuntimeError(
            "Hashwerte H0/H1/H2 stimmen nicht ueberein (Live-DB hat sich waehrend des "
            f"Kopierens geaendert oder die Kopie ist fehlerhaft). Die Datei {kopie} bleibt liegen."
        )
    meldung("Hashpruefung: H0 = H1 = H2 bestanden.")
    # Nur Dokumentation, verhindert den Restore nie (Live-DB kann schon beschaedigt sein)
    meldung(f"Sicherheitskopie integrity_check: {integritaet_pruefen(kopie)}")

    if not _sync_verzeichnis(ordner):
        meldung("Hinweis: fsync auf Verzeichnisse wird auf diesem System nicht unterstuetzt.")
    else:
        if ordner_neu:
            _sync_verzeichnis(ordner.parent)
    return kopie


# --- Rueckfall ---

def _vorhandene_dateien_melden(pfade):
    meldung("Vorhandene Wiederherstellungsdateien (nichts wurde geloescht):")
    for pfad in pfade:
        if pfad is not None and _vorhanden(pfad):
            meldung(f"   - {pfad}")


def _rueckfall(live, sicherung, h0, modus_orig, backup, besitzer_soll=None):
    """Stellt den Ursprungszustand wieder her. Gibt EXIT_RESTORE_FEHLER (7) bei Erfolg,
    EXIT_RUECKFALL_FEHLER (8) bei Misserfolg zurueck. Loescht nie etwas."""
    meldung("")
    meldung("RUECKFALL: Nachpruefung fehlgeschlagen, stelle den Ursprungszustand wieder her.")
    rueckfall_tmp = Path(str(live) + ".rollback_tmp")
    stempel = datetime.now().strftime("%Y%m%d_%H%M%S")
    ziel = None
    try:
        if sicherung is None:
            # Es gab vorher keine Live-DB: die fehlgeschlagene neue Datei wird umbenannt.
            for zaehler in range(1, 1000):
                zusatz = "" if zaehler == 1 else f"_{zaehler}"
                kandidat = Path(str(live) + f".restore_fehlgeschlagen_{stempel}{zusatz}")
                if not _vorhanden(kandidat):
                    ziel = kandidat
                    break
            if ziel is None:
                raise RuntimeError("Kein freier Name fuer die fehlgeschlagene Datei")
            _ersetzen(live, ziel)
            dauerhaft = _verzeichnis_sichern(Path(live).parent)
            meldung(f"Fehlgeschlagene neue Datei umbenannt nach: {ziel}")
            if _vorhanden(live) or not _vorhanden(ziel):
                raise RuntimeError(
                    "Nach dem Umbenennen entspricht der Zustand nicht dem Ursprungszustand (keine Live-DB)"
                )
            meldung("Rueckfall erfolgreich: Der Ursprungszustand (keine Live-DB) wurde geprueft "
                    "und ist wiederhergestellt.")
            if not dauerhaft:
                meldung(_HINWEIS_DAUERHAFTIGKEIT)
            return EXIT_RESTORE_FEHLER

        if _vorhanden(rueckfall_tmp):
            raise RuntimeError(f"Die Datei {rueckfall_tmp} existiert bereits")
        _rohkopie(sicherung, rueckfall_tmp)
        _sync_datei(rueckfall_tmp)
        h_sicherung = sha256_datei(sicherung)
        h_tmp = sha256_datei(rueckfall_tmp)
        if not (h_sicherung == h0 and h_tmp == h0):
            raise RuntimeError(
                "Hash der Sicherheitskopie oder der Rueckfall-Datei weicht von H0 ab; "
                "es wird nicht ersetzt"
            )
        if besitzer_soll is not None:
            ist_besitzer = _besitzer_von(rueckfall_tmp)
            if ist_besitzer != besitzer_soll:
                raise RuntimeError(
                    f"Eigentuemer/Gruppe der Rueckfall-Datei {ist_besitzer} weichen vom "
                    f"Ursprung {besitzer_soll} ab; es wird nicht ersetzt"
                )
        _modus_setzen_und_sichern(rueckfall_tmp, modus_orig)
        _ersetzen(rueckfall_tmp, live)
        # Ab hier ist der Austausch geschehen: ein fsync-Problem ist nur eine Warnung.
        dauerhaft = _verzeichnis_sichern(Path(live).parent)
        if sha256_datei(live) != h0 or stat.S_IMODE(os.stat(live).st_mode) != modus_orig:
            raise RuntimeError("Live-DB entspricht nach dem Rueckfall nicht dem Ursprungszustand")
        meldung("Rueckfall erfolgreich: Live-DB hat wieder den urspruenglichen Hash (H0) und Modus.")
        if not dauerhaft:
            meldung(_HINWEIS_DAUERHAFTIGKEIT)
        return EXIT_RESTORE_FEHLER
    except Exception as fehler:
        meldung(f"KRITISCH: Rueckfall fehlgeschlagen: {fehler}")
        _vorhandene_dateien_melden([live, sicherung, backup, rueckfall_tmp, ziel])
        return EXIT_RUECKFALL_FEHLER


# --- Hauptablauf ---

def wiederherstellen(live, backup, ordner, pflicht=None, nur_pruefen=False,
                     eingabe=input, pruefskript=None):
    live = Path(live).absolute()
    backup = Path(backup).absolute()
    ordner = Path(ordner).absolute()
    if pruefskript is None:
        pruefskript = Path(__file__).resolve().parent / PRUEF_SKRIPT
    pruefskript = Path(pruefskript)
    temp = Path(str(live) + ".restore_tmp")
    rueckfall_temp = Path(str(live) + ".rollback_tmp")

    meldung("")
    meldung("=========================================")
    meldung("--- SQL-RESTORE (145) ---")
    meldung("=========================================")
    meldung(f"Live-DB:  {live}")
    meldung(f"Backup:   {backup}")
    meldung(f"Ordner fuer Sicherheitskopien: {ordner}")

    # 1. Backup
    if not backup.is_file():
        meldung(f"FEHLER: Die Backup-Datei '{backup}' fehlt. Es wurde nichts geaendert.")
        return EXIT_BACKUP_FEHLT
    if live.exists() and os.path.samefile(live, backup):
        meldung("SCHUTZABBRUCH: Backup und Live-DB sind dieselbe Datei. Es wurde nichts geaendert.")
        return EXIT_SCHUTZ
    if live.resolve() == backup.resolve():
        meldung("SCHUTZABBRUCH: Backup und Live-DB sind dieselbe Datei. Es wurde nichts geaendert.")
        return EXIT_SCHUTZ
    if not pruefskript.is_file():
        meldung(f"FEHLER: Pruefroutine 136 nicht gefunden: {pruefskript}")
        return EXIT_PRUEFROUTINE
    meldung("")
    meldung("Pruefe das Backup mit 136 ...")
    code = _pruefe_mit_136(pruefskript, backup, pflicht, live.parent)
    if code is None:
        return EXIT_PRUEFROUTINE
    if code == 4:
        meldung("FEHLER: 136 meldet falschen Aufruf (Exitcode 4), z. B. ungueltige --pflicht-Angabe.")
        return EXIT_AUFRUF
    if code != 0:
        meldung(f"FEHLER: Das Backup ist nicht verwendbar (136 Exitcode {code}). Es wurde nichts geaendert.")
        return EXIT_BACKUP_UNGUELTIG
    meldung("Backup-Pruefung bestanden.")

    # 2. Schutz der Live-DB
    live_vorhanden = live.exists()
    gruende = []
    # is_symlink() prueft den Link selbst (auch einen ins Leere zeigenden); exists()/is_file()
    # folgen dem Link und wuerden ihn nicht erkennen. os.replace() wuerde den Link ersetzen.
    if live.is_symlink():
        gruende.append(f"'{live}' ist ein symbolischer Link (Ziel und Link bleiben unveraendert)")
    elif live_vorhanden and not live.is_file():
        gruende.append(f"'{live}' ist keine normale Datei")
    for endung in ("-journal", "-wal", "-shm"):
        nebendatei = Path(str(live) + endung)
        if _vorhanden(nebendatei):
            gruende.append(f"Nebendatei vorhanden: {nebendatei}")
    for rest in (temp, rueckfall_temp):
        if _vorhanden(rest):
            gruende.append(f"Rest einer frueheren Aktion vorhanden (wird nicht geloescht): {rest}")
    if live_vorhanden:
        # Der Sicherungsordner wird nur gebraucht, wenn es eine Live-DB zu sichern gibt.
        if ordner.is_symlink():
            gruende.append(f"Der Sicherungsordner '{ordner}' ist ein symbolischer Link "
                           "(auch ein toter Link wird abgelehnt; der Ordner bleibt unveraendert)")
        elif _vorhanden(ordner) and not ordner.is_dir():
            gruende.append(f"Der Sicherungsordner '{ordner}' ist kein Ordner")
    besitzer_soll = None
    if hasattr(os, "getuid"):
        besitzer_soll = (os.getuid(), os.getgid())
    if live_vorhanden and live.is_file() and besitzer_soll is not None:
        try:
            besitzer_live = _besitzer_von(live)
        except OSError as fehler:
            gruende.append(f"Status der Live-DB nicht lesbar: {fehler}")
        else:
            if besitzer_live != besitzer_soll:
                gruende.append("Besitzer oder Gruppe der Live-DB weichen vom aktuellen Benutzer ab")
    if gruende:
        meldung("")
        meldung("SCHUTZABBRUCH: Die Live-DB wird nicht angefasst:")
        for grund in gruende:
            meldung(f"   - {grund}")
        meldung("Es wurde nichts geaendert. Alle Programme schliessen, die die Datenbank nutzen.")
        return EXIT_SCHUTZ

    modus_orig = None
    if live_vorhanden:
        try:
            modus_orig = stat.S_IMODE(_status_lesen(live).st_mode)
        except OSError as fehler:
            meldung("")
            meldung(f"SCHUTZABBRUCH: Status der Live-DB nicht lesbar: {fehler}")
            meldung("Es wurde nichts geaendert.")
            return EXIT_SCHUTZ
        meldung(f"Live-DB integrity_check (nur Hinweis): {integritaet_pruefen(live)}")
        meldung(f"Live-DB Dateimodus: {oct(modus_orig)}")
    soll_modus = modus_orig if live_vorhanden else 0o600

    # 3. Nur pruefen
    if nur_pruefen:
        meldung("")
        meldung("--nur-pruefen: alle Pruefungen bestanden. Es wurde nichts geaendert.")
        return EXIT_OK

    # 4. Bestaetigung
    meldung("")
    meldung("ACHTUNG: Die Live-DB wird durch das Backup ersetzt.")
    if live_vorhanden:
        meldung("Vorher wird eine Sicherheitskopie der Live-DB angelegt.")
    else:
        meldung("Es gibt keine Live-DB, daher ist KEINE Sicherheitskopie moeglich.")
    meldung("Der Schutz vor offenen Verbindungen ist nur Best-Effort. Alle Programme, die die")
    meldung("Datenbank nutzen, muessen geschlossen sein.")
    try:
        antwort = eingabe("Zum Fortfahren JA eingeben (alles andere bricht ab): ")
    except EOFError:
        antwort = ""
    if antwort.strip() != "JA":
        meldung("Abbruch durch Nutzer. Es wurde nichts geaendert.")
        return EXIT_NUTZERABBRUCH

    # 5. Sicherheitskopie
    sicherung = None
    h0 = None
    if live_vorhanden:
        meldung("")
        try:
            h0 = sha256_datei(live)
            sicherung = _sicherheitskopie(live, ordner, h0)
        except (OSError, RuntimeError) as fehler:
            meldung(f"SCHUTZABBRUCH: Sicherheitskopie nicht verifizierbar: {fehler}")
            meldung("Die Live-DB wurde nicht veraendert.")
            return EXIT_SCHUTZ
    else:
        meldung("")
        meldung("Hinweis: keine Live-DB vorhanden, es wird KEINE Sicherheitskopie angelegt.")

    # 6. Temp-Datei per Backup-API
    meldung("")
    meldung("Schreibe das Backup per SQLite-Backup-API in eine Temp-Datei ...")
    temp_angelegt = False
    try:
        _temp_anlegen(temp)
        temp_angelegt = True
        _backup_api(backup, temp)
        code = _pruefe_mit_136(pruefskript, temp, pflicht, live.parent)
        if code != 0:
            raise RuntimeError(f"Pruefung der Temp-Datei fehlgeschlagen (136 Exitcode {code})")
        if besitzer_soll is not None:
            ist_besitzer = _besitzer_von(temp)
            if ist_besitzer != besitzer_soll:
                raise RuntimeError(
                    f"Eigentuemer/Gruppe der Temp-Datei {ist_besitzer} weichen von der Live-DB "
                    f"{besitzer_soll} ab (z. B. Ordner mit Setgid-Bit); es wird nicht ersetzt"
                )
        _modus_setzen_und_sichern(temp, soll_modus)
    except Exception as fehler:
        meldung(f"FEHLER vor dem Austausch: {fehler}")
        if temp_angelegt and temp.exists():
            try:
                _loeschen(temp)
            except OSError:
                pass
        meldung("Die Live-DB wurde nicht veraendert.")
        return EXIT_RESTORE_FEHLER

    # 7. Austausch
    try:
        _ersetzen(temp, live)
    except OSError as fehler:
        meldung(f"FEHLER beim Austausch: {fehler}")
        if temp.exists():
            try:
                _loeschen(temp)
            except OSError:
                pass
        meldung("Die Live-DB wurde nicht veraendert.")
        return EXIT_RESTORE_FEHLER
    _verzeichnis_sichern(live.parent)

    # 8. Nachpruefung und ggf. Rueckfall
    meldung("")
    meldung("Nachpruefung der neuen Live-DB ...")
    if not _nachpruefung(live, soll_modus, pruefskript, pflicht):
        return _rueckfall(live, sicherung, h0, modus_orig, backup, besitzer_soll)

    meldung("")
    meldung("SUCCESS: Die Live-DB wurde aus dem Backup wiederhergestellt.")
    if sicherung is not None:
        meldung(f"Sicherheitskopie der vorherigen Live-DB: {sicherung}")
    meldung("Kontrollierter Rueckfall war nicht noetig.")
    return EXIT_OK


def argumente_lesen(argumente):
    """Liefert (pflicht, nur_pruefen). Wirft AufrufFehler bei falscher Benutzung."""
    pflicht = None
    nur_pruefen = False
    i = 0
    while i < len(argumente):
        arg = argumente[i]
        if arg == "--nur-pruefen":
            nur_pruefen = True
        elif arg == "--pflicht" or arg.startswith("--pflicht="):
            if arg == "--pflicht":
                i += 1
                if i >= len(argumente):
                    raise AufrufFehler("--pflicht braucht eine Liste, z. B. --pflicht fleet_trucks,kunden")
                pflicht = argumente[i]
            else:
                pflicht = arg.split("=", 1)[1]
            if not pflicht.strip():
                raise AufrufFehler("--pflicht enthaelt keinen Tabellennamen")
        else:
            raise AufrufFehler(f"Unbekannte Option oder Argument: {arg}")
        i += 1
    return pflicht, nur_pruefen


def main(argumente=None):
    if argumente is None:
        argumente = sys.argv[1:]
    try:
        pflicht, nur_pruefen = argumente_lesen(argumente)
    except AufrufFehler as fehler:
        meldung(f"AUFRUFFEHLER: {fehler}")
        meldung("   Aufruf: python3 145_sql_restore.py [--pflicht tabelle1,tabelle2] [--nur-pruefen]")
        return EXIT_AUFRUF
    arbeitsordner = Path.cwd()
    return wiederherstellen(
        arbeitsordner / LIVE_DATEI,
        arbeitsordner / BACKUP_DATEI,
        arbeitsordner / SICHERUNG_ORDNER,
        pflicht=pflicht,
        nur_pruefen=nur_pruefen,
    )


if __name__ == "__main__":
    sys.exit(main())
