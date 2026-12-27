"""Log-Server + Riot-API-Proxy fuer das RankYoinker Browser-Overlay.

Liefert an index.html:
  /log      Konsolen-Log von vry.exe + Ladefortschritt
  /status   laeuft vry.exe? + Ladefortschritt
  /shutdown beendet ALLES (vry.exe, andere Log-Server, sich selbst; POST, fuer stop_vry.bat)
  /api/session          Auth-Status, eigene puuid, Region
  /api/kda?puuids=...   K/D/A aus dem letzten Match je Spieler
  /api/player?puuid=..  ausfuehrliche Statistik ueber die letzten Matches
  /api/dodge            verlaesst die laufende Agentenauswahl (Queue dodgen)
  /api/gamestate        echter Spielzustand laut Riot (MENUS/PREGAME/INGAME)
  /api/instalock        Instalock scharf schalten/abfragen (laeuft serverseitig)
  /api/pair             Kopplung fuer Handys im selben Netz (QR-Code, Geraeteliste)

Der Dienst hoert auf allen Netzwerkkarten, damit die Seite auch vom Handy im
selben WLAN erreichbar ist. Weil hier echte Aktionen mit dem Riot-Account
haengen (dodgen, Instalock, Party), ist alles ausser dem PC selbst gesperrt:
Ein fremdes Geraet kommt nur mit einem gekoppelten Geraete-Token rein, den es
einmalig ueber den QR-Code auf dem PC bekommt. Vom PC (127.0.0.1) geht wie
bisher alles ohne Kopplung.

vry.exe wird bewusst NICHT blind mitgestartet: Ohne laufendes VALORANT haengt
es in "Connection error, retrying", und ohne Region im Spiel-Log bleibt es
stumm nach "opened lockfile" stehen. Ein Startwunsch wird darum vorgemerkt und
ausgefuehrt, sobald beides bereit ist. Zwei Waechter halten es danach am
Laufen: Der eine vergleicht den echten Spielzustand mit dem, was vry.exe sieht
(damit ein laufendes Match ohne Handstart erscheint), der andere erkennt ein
Log, das nicht mehr waechst, und startet den Haenger neu.

Die Riot-Endpunkte brauchen die Token des lokalen Riot Clients — dieselbe
Kette, die vry.exe auch nutzt: Lockfile -> Entitlements -> pd/glz-Hosts.
Laeuft unsichtbar via pythonw.exe, beendet sich, wenn der Port belegt ist.
"""
import base64
import ctypes
import difflib
import glob
import gzip
import hashlib
import hmac
import ipaddress
import collections
import itertools
import json
import math
import os
import queue
import random
import re
import secrets
import select
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.abspath(__file__))
# Eine .json pro Sprache (de.json, pl.json, ...) statt fest im JS eingebettet -
# lassen sich so einzeln an Uebersetzer weitergeben, und eine neue Sprache
# hinzuzufuegen heisst nur "eine weitere Datei reinlegen", kein Code-Aenderung.
# Siehe notesForCurrentLang()/LANGUAGES in index.html fuer die Verwendung.
LANG_DIR = os.path.join(BASE, "lang")
_LANG_CODE_RE = re.compile(r"^[a-z]{2}$")
PORT = 1101
CREATE_NO_WINDOW = 0x08000000

LOCALAPPDATA = os.environ.get("LOCALAPPDATA", "")
LOCKFILE = os.path.join(LOCALAPPDATA, "Riot Games", "Riot Client", "Config", "lockfile")
SHOOTER_LOG = os.path.join(LOCALAPPDATA, "VALORANT", "Saved", "Logs", "ShooterGame.log")

# Vom Programmordner (BASE = {app}, seit 2.4.2 Program Files) getrennter, garantiert vom
# aktuell eingeloggten Nutzer OHNE Sonderrechte beschreibbarer Ordner fuer
# alles, was zur Laufzeit entsteht (config.json, Presets, Kopplung, Logs,
# der heruntergeladene Update-Installer, ...).
#
# Vorher lag all das direkt in BASE, mit "Permissions: users-modify" auf dem
# GANZEN Ordner in RankYoinker.iss - also fuer JEDE lokal angemeldete Person
# beschreibbar, nicht nur den Installierenden. Kombiniert mit dem admin-
# elevierten Uninstaller, der python.exe/vry_log_server.py genau aus diesem
# Ordner ausfuehrt (siehe [UninstallRun] in RankYoinker.iss), war das eine
# echte Rechteausweitung: auf einer Mehrnutzer-Maschine konnte JEDE Person
# mit einem gewoehnlichen Standardkonto dort Code platzieren, der beim
# naechsten (admin-elevierten) Deinstallieren durch irgendjemand anderen mit
# Adminrechten ausgefuehrt worden waere (Community-Sicherheitsbericht,
# 2026-09-28). BASE ist seitdem nur noch fuer die eigentlichen Programm-
# dateien gedacht (vry.exe, pythonw.exe, *.dll/*.pyd, lib/, index.html,
# lang/, dieses Skript selbst) und hat KEINE "users-modify"-Berechtigung
# mehr - siehe [Dirs] in RankYoinker.iss.
DATA_DIR = os.path.join(LOCALAPPDATA or BASE, "RankYoinker")
try:
    os.makedirs(DATA_DIR, exist_ok=True)
except OSError:
    pass
LOGDIR = os.path.join(DATA_DIR, "logs")


def _migrate_legacy_data():
    """Einmaliger Umzug: bestehende Installationen (vor dem Sicherheitsfix
    2026-09-28) haben ihre Laufzeitdaten noch in BASE liegen. Kopiert jede
    bekannte Datei/den logs-Ordner genau EINMAL nach DATA_DIR hinueber, wenn
    sie dort noch fehlt - niemand soll seine gespeicherten Presets, die
    Handy-Kopplung oder die Spracheinstellung durch dieses Update verlieren.
    Loescht die alten Dateien bewusst NICHT (BASE ist fuer normale Nutzer ab
    jetzt ohnehin nur noch lesbar, sie wuerden gleich wieder als "vorhanden,
    aber nicht mehr benutzt" daliegen bleiben - kein Grund, das Loeschen zu
    riskieren, falls beim Kopieren doch mal was schiefgeht)."""
    legacy_names = [
        ".rankyoinker_client_id", ".rankyoinker_feature_counts.json",
        ".rankyoinker_last_report.json", ".rankyoinker_matches_tracked_seen.json",
        "config.json", "vry_presets.json", "vry_encounters.json",
        "vry_instalock.json", "vry_pair.json", "vry_lol.json",
        "vry_lol_presets.json", "vry_lol_encounters.json",
    ]
    # Seit 2.4.2 liegt das Programm in Program Files; der Installer räumt den
    # alten Ordner C:\ProgramData\RankYoinker beim Umzug leer, lässt genau
    # diese Altdaten aber liegen - also dort ebenfalls nachsehen.
    legacy_dirs = [BASE, os.path.join(os.environ.get("ProgramData") or r"C:\ProgramData", "RankYoinker")]
    for name in legacy_names:
        dst = os.path.join(DATA_DIR, name)
        for d in legacy_dirs:
            src = os.path.join(d, name)
            if os.path.exists(src) and not os.path.exists(dst):
                try:
                    shutil.copy2(src, dst)
                except OSError:
                    pass
    legacy_logs = os.path.join(BASE, "logs")
    if os.path.isdir(legacy_logs) and not os.path.isdir(LOGDIR):
        try:
            shutil.copytree(legacy_logs, LOGDIR)
        except OSError:
            pass


_migrate_legacy_data()

# Standard-Plattform-Header des VALORANT-Clients (base64-JSON)
CLIENT_PLATFORM = (
    "ewogICAgICAgICJwbGF0Zm9ybVR5cGUiOiAiUEMiLAogICAgICAgICJwbGF0Zm9ybU9TIjogIldpbmRvd3MiLA"
    "ogICAgICAgICJwbGF0Zm9ybU9TVmVyc2lvbiI6ICIxMC4wLjE5MDQyLjEuMjU2LjY0Yml0IiwKICAgICAgICAi"
    "cGxhdGZvcm1DaGlwc2V0IjogIlVua25vd24iCiAgICB9"
)

_SSL = ssl.create_default_context()
_SSL.check_hostname = False
_SSL.verify_mode = ssl.CERT_NONE


# ============================ Prozess-Steuerung ============================

def newest_log():
    files = glob.glob(os.path.join(LOGDIR, "log-*.txt"))
    return max(files, key=os.path.getmtime) if files else None


# vry.exe legt bei jedem Start ein neues log-N.txt an und loescht nie eins; die Seite fragt
# /status alle 1,5 s, und bis 2.5.7 wurde dabei das ganze neueste Log gelesen (auch mehrere MB).
# Alles, was ausgewertet wird (Fortschritt, /log, Fehlerbericht), braucht nur das Ende.
LOG_TAIL_BYTES = 256 * 1024
LOG_KEEP = 20


def _log_tail(path, max_bytes=LOG_TAIL_BYTES):
    """(Zeilen vom Ende der Datei, Dateigroesse in Bytes)."""
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        start = max(0, size - max_bytes)
        fh.seek(start)
        data = fh.read()
    lines = data.decode("utf-8", errors="replace").splitlines(True)
    if start > 0 and lines:
        lines = lines[1:]               # erste Zeile ist angeschnitten
    return lines, size


def _prune_vry_logs(keep=LOG_KEEP):
    """Beim Start: nur die neuesten Logs behalten (gerade beschriebene nie anfassen)."""
    try:
        files = sorted(glob.glob(os.path.join(LOGDIR, "log-*.txt")), key=os.path.getmtime, reverse=True)
        now = time.time()
        for f in files[keep:]:
            try:
                if now - os.path.getmtime(f) > 600:
                    os.remove(f)
            except OSError:
                pass
    except Exception:
        pass


# vry.exe bis 2.4.5-dev3 schrieb beim Token-Holen den lokalen Auth-Header
# (Basic riot:<Lockfile-Passwort>) ins Log - und /log gibt das Log auch an
# gekoppelte Handys. Neue Logs enthalten ihn nicht mehr; aeltere Dateien werden
# hier vor der Ausgabe geschwaerzt.
# {20,}: echte Werte sind deutlich laenger (Basic ~36 Zeichen, Bearer-JWT >100);
# mit {8,} wurde auch der Kartenname "Basic Training" geschwaerzt.
_LOG_SECRET_RE = re.compile(r"((?:Basic|Bearer)\s+)[A-Za-z0-9+/=._\-]{20,}")


def _redact_log(text):
    return _LOG_SECRET_RE.sub(r"\1***", text)


# ---- Windows faehrt herunter: keine Prozesse mehr starten ----
# Bis 2.6.7 fragte der Dienst alle paar Sekunden per tasklist.exe nach VALORANT/vry.exe. Faehrt Windows
# herunter (oder meldet sich der Nutzer ab), kann ein NEUER Prozess nicht mehr starten - Windows zeigt
# dann "tasklist.exe - Anwendungsfehler (0xc0000142)" und das Herunterfahren haengt an diesem Dialog.
# Seit 2.6.8: Prozessliste direkt ueber die Windows-API (_proc_table, kein Prozessstart), und alle
# uebrigen Starts (_sp_run/_sp_popen) sind gesperrt, sobald das Herunterfahren beginnt.
SM_SHUTTINGDOWN = 0x2000
SEM_FAILCRITICALERRORS = 0x0001
SHUTDOWN_STALE = 120.0       # so lange gilt ein gemeldetes Herunterfahren, ohne dass Windows es bestaetigt
_shutdown = {"at": 0.0, "mode": None}


def _shutdown_mark(on, why=""):
    """Vom Tray-Fenster (WM_QUERYENDSESSION/WM_ENDSESSION) und von _shutting_down()."""
    if on:
        if _shutdown["at"]:
            return
        _shutdown["at"] = time.time()
        try:
            # Kindprozesse erben das: scheitert doch noch ein Start, bleibt er ohne Fehlerdialog
            _shutdown["mode"] = ctypes.windll.kernel32.SetErrorMode(SEM_FAILCRITICALERRORS)
        except Exception:
            _shutdown["mode"] = None
        try:
            _ulog("Windows faehrt herunter (%s) - keine Prozesse mehr starten." % why)
        except Exception:
            pass
    elif _shutdown["at"]:
        _shutdown["at"] = 0.0
        mode, _shutdown["mode"] = _shutdown["mode"], None
        try:
            if mode is not None:
                ctypes.windll.kernel32.SetErrorMode(mode)
            _ulog("Herunterfahren abgebrochen (%s) - Prozessstarts wieder erlaubt." % why)
        except Exception:
            pass


def _session_ending():
    """Fragt Windows direkt: wird diese Sitzung gerade beendet? None = nicht feststellbar."""
    if os.name != "nt":
        return None
    try:
        return bool(ctypes.windll.user32.GetSystemMetrics(SM_SHUTTINGDOWN))
    except Exception:
        return None


def _shutting_down():
    ending = _session_ending()
    if ending:
        _shutdown_mark(True, "SM_SHUTTINGDOWN")
        return True
    if _shutdown["at"]:
        # gemeldet vom Tray-Fenster; laeuft die Sitzung nach einer Weile doch weiter, war es ein Abbruch
        if ending is False and time.time() - _shutdown["at"] > SHUTDOWN_STALE:
            _shutdown_mark(False, "Sitzung laeuft weiter")
            return False
        return True
    return False


def _sp_run(*args, **kwargs):
    """subprocess.run, aber nie waehrend Windows herunterfaehrt (OSError wie bei jedem gescheiterten Start)."""
    if _shutting_down():
        raise OSError("Windows faehrt herunter")
    return subprocess.run(*args, **kwargs)


def _ps_text(ps, timeout=10):
    """PowerShell-Ausgabe als Text. Ohne Vorgabe schreibt PowerShell in der OEM-Codepage, Python liest aber ANSI -
    schon ein "ue" (0x81) im Installationspfad liess das Lesen scheitern (League/Riot Client nicht erkannt)."""
    ps = "try{[Console]::OutputEncoding=New-Object System.Text.UTF8Encoding $false}catch{}; " + ps
    return _sp_run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                   capture_output=True, encoding="utf-8", errors="replace", timeout=timeout,
                   creationflags=CREATE_NO_WINDOW).stdout or ""


def _sp_popen(*args, **kwargs):
    if _shutting_down():
        raise OSError("Windows faehrt herunter")
    return subprocess.Popen(*args, **kwargs)


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", ctypes.c_uint32),
        ("cntUsage", ctypes.c_uint32),
        ("th32ProcessID", ctypes.c_uint32),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", ctypes.c_uint32),
        ("cntThreads", ctypes.c_uint32),
        ("th32ParentProcessID", ctypes.c_uint32),
        ("pcPriClassBase", ctypes.c_int32),
        ("dwFlags", ctypes.c_uint32),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


_proc_api_box = []


def _proc_api():
    """Eigene kernel32-Instanz: die Prototypen kollidieren so nicht mit ctypes.windll.kernel32 (Tray)."""
    if not _proc_api_box:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateToolhelp32Snapshot.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
        k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
        for fn in (k32.Process32FirstW, k32.Process32NextW):
            fn.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PROCESSENTRY32W)]
            fn.restype = ctypes.c_int
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.CloseHandle.restype = ctypes.c_int
        _proc_api_box.append(k32)
    return _proc_api_box[0]


def _proc_table():
    """{exe-name in kleinbuchstaben: {pid, ...}} aller Prozesse (alle Sitzungen, wie tasklist) ueber
    CreateToolhelp32Snapshot - startet keinen Prozess. None = Abfrage fehlgeschlagen."""
    if os.name != "nt":
        return None
    try:
        k32 = _proc_api()
        snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)          # TH32CS_SNAPPROCESS
        if not snap or snap == ctypes.c_void_p(-1).value:           # INVALID_HANDLE_VALUE
            return None
        try:
            entry = _PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
            table = {}
            ok = k32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                table.setdefault(entry.szExeFile.lower(), set()).add(int(entry.th32ProcessID))
                ok = k32.Process32NextW(snap, ctypes.byref(entry))
            return table
        finally:
            k32.CloseHandle(snap)
    except Exception:
        return None


def _tasklist_pids(name):
    """Rueckfall, falls die Windows-API keine Liste liefert (bis 2.6.7 der einzige Weg)."""
    try:
        out = _sp_run(["tasklist", "/FI", "IMAGENAME eq %s" % name, "/FO", "CSV", "/NH"],
                      capture_output=True, text=True, errors="replace", timeout=10,
                      creationflags=CREATE_NO_WINDOW).stdout or ""
    except Exception:
        return None
    pids = set()
    for line in out.splitlines():
        m = re.match(r'\s*"([^"]*)","(\d+)"', line)
        if m and m.group(1).lower() == name.lower():
            pids.add(int(m.group(2)))
    return frozenset(pids)


def _image_pids(name):
    """PIDs eines Prozessnamens. None = Abfrage fehlgeschlagen."""
    table = _proc_table()
    if table is None:
        return _tasklist_pids(name)
    return frozenset(table.get(name.lower(), ()))


def vry_pids():
    """PIDs aller laufenden vry.exe — Grundlage fuer 'es darf nur eine geben'."""
    pids = _image_pids("vry.exe")
    return sorted(pids) if pids else []


def vry_running():
    return bool(vry_pids())


def _kill_pids(pids):
    for pid in pids:
        try:
            _sp_run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           capture_output=True, creationflags=CREATE_NO_WINDOW)
        except Exception:
            pass


def _kill_all_vry():
    try:
        _sp_run(["taskkill", "/F", "/T", "/IM", "vry.exe"],
                       capture_output=True, creationflags=CREATE_NO_WINDOW)
    except Exception:
        pass


def _kill_other_log_servers():
    """Killt jede ANDERE pythonw.exe/python.exe-Instanz, die vry_log_server.py
    ausfuehrt - nicht die eigene (self.PID wird ausgenommen). Ein Update killt
    bisher nur den eigenen, gerade laufenden Prozess und wartet, bis GENAU
    DER weg ist - eine zweite, unabhaengige Instanz aus einer frueheren, nie
    sauber beendeten Sitzung wuerde davon nie beruehrt und ueberlebt jedes
    Update unbemerkt. Das faengt genau diesen Fall zusaetzlich ab."""
    my_pid = os.getpid()
    ps = (
        "Get-CimInstance Win32_Process | Where-Object { "
        "($_.Name -eq 'pythonw.exe' -or $_.Name -eq 'python.exe') "
        "-and $_.CommandLine -like '*vry_log_server.py*' -and $_.ProcessId -ne %d "
        "} | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
    ) % my_pid
    try:
        _sp_run(["powershell", "-NoProfile", "-Command", ps],
                       capture_output=True, creationflags=CREATE_NO_WINDOW, timeout=15)
    except Exception:
        pass


# ---- Läuft VALORANT überhaupt? ----
# vry.exe direkt beim Programmstart hochzufahren, während weder Riot Client
# noch VALORANT laufen, endet in "Connection error, retrying" — und aus dieser
# Schleife findet vry.exe nicht zuverlässig wieder heraus. Darum wird ein
# Startwunsch nur gemerkt und erst ausgeführt, wenn das Spiel erreichbar ist.

VALORANT_PROC = "VALORANT-Win64-Shipping.exe"   # das Spiel selbst
VALORANT_LAUNCHER = "VALORANT.exe"              # kleiner Starter, laeuft daneben
_task_cache = {}          # Prozessname -> (Zeitpunkt, laeuft?)
TASK_TTL = 2.0            # tasklist ist teuer, 2 Sekunden Gedaechtnis reichen


def _image_running(name):
    now = time.time()
    hit = _task_cache.get(name)
    if hit and now - hit[0] < TASK_TTL:
        return hit[1]
    pids = _image_pids(name)
    if pids is None:
        return False
    running = bool(pids)
    _task_cache[name] = (now, running)
    return running


def game_ready():
    """VALORANT laeuft UND der Riot Client haelt ein Lockfile bereit.

    Genau das braucht vry.exe. Ist eines von beidem nicht da, wird nichts
    gestartet — weder von Hand noch vom Watchdog.
    """
    return _image_running(VALORANT_PROC) and os.path.exists(LOCKFILE)


def valorant_present():
    """Ist VALORANT ueberhaupt offen? Der Starter VALORANT.exe erscheint zuerst
    und bleibt danebenliegen — beides zaehlt, damit waehrend des Ladens nichts
    voreilig beendet wird."""
    return _image_running(VALORANT_PROC) or _image_running(VALORANT_LAUNCHER)


# ---- Steht die Region schon im Spiel-Log? ----
# Direkt nach "opened lockfile" liest vry.exe die glz-URL aus ShooterGame.log.
# VALORANT legt diese Datei bei jedem Spielstart NEU an (die alte wandert nach
# ShooterGame-backup-*.log). Startet vry.exe in genau diesem Moment, liest es
# ein noch leeres Log — und kommt aus der Lese-Schleife nicht mehr heraus.
# Darum wird vorher geprüft, ob die Region überhaupt schon dasteht.
#
# Das Log wird dabei nur einmal vorwärts durchgelesen: gemerkt wird die
# Leseposition, danach kommen nur noch die neu angehängten Bytes dran. Sonst
# wäre die Prüfung bei einer 27-MB-Datei zu teuer für den Sekundentakt.

_shooter_lock = threading.Lock()
_shooter_scan = {"key": None, "pos": 0, "ok": False}
SCAN_OVERLAP = 200        # Ueberlappung, damit keine URL an der Nahtstelle zerfaellt


def region_ready():
    """Enthaelt ShooterGame.log der LAUFENDEN Sitzung bereits eine glz-URL?"""
    try:
        st = os.stat(SHOOTER_LOG)
    except OSError:
        return False
    # Neue Datei (anderer Erstellzeitpunkt) oder geschrumpft -> neue Sitzung,
    # alles Gemerkte ist damit hinfällig.
    key = (st.st_ctime, )
    with _shooter_lock:
        s = _shooter_scan
        if s["key"] != key or st.st_size < s["pos"]:
            s.update({"key": key, "pos": 0, "ok": False})
        if s["ok"] or st.st_size <= s["pos"]:
            return s["ok"]
        pos = s["pos"]
    try:
        with open(SHOOTER_LOG, "rb") as fh:
            fh.seek(pos)
            chunk = fh.read()
    except OSError:
        return False
    found = bool(RE_GLZ.search(chunk.decode("utf-8", "replace")))
    with _shooter_lock:
        s = _shooter_scan
        # Hat inzwischen eine neue Sitzung angefangen, ist das Gelesene wertlos
        # — dann lieber einmal "noch nicht" melden und beim nächsten Mal frisch
        # nachsehen, statt eine alte Region gelten zu lassen.
        if s["key"] != key:
            return False
        s["pos"] = max(pos, pos + len(chunk) - SCAN_OVERLAP)
        s["ok"] = s["ok"] or found
        return s["ok"]


def vry_ready():
    """Alles da, was vry.exe zum Start braucht: Spiel, Lockfile UND Region.

    game_ready() allein reicht nicht: Das Lockfile liegt schon, bevor das Spiel
    seine Region ins Log geschrieben hat. Wer in diesem Fenster startet, haengt
    hinterher stumm nach 'opened lockfile' fest.
    """
    return game_ready() and region_ready()


# ---- Prozess-Zustand: genau EINE vry.exe, egal wie oft geklickt wird ----

_proc_lock = threading.RLock()
_proc = {
    "desired": False,        # soll vry.exe laufen? (nur Start setzt das)
    "pid": None,             # von uns gestartete Instanz
    "last_start": 0.0,       # Zeitpunkt des letzten Startbefehls
    "last_stop": 0.0,
    "misses": 0,             # wie oft der Prozess in Folge fehlte
    "restarts": 0,           # Auto-Neustarts nach einem Absturz
    "last_restart": 0.0,
    "note": "",              # letzte Meldung fuer die Oberflaeche
    "giveup": False,         # zu viele Abstuerze -> nicht weiter neu starten
    "armed": False,          # Start vorgemerkt, wartet auf VALORANT
    "auto": True,            # vry.exe folgt VALORANT (an und aus)
    "gone": 0,               # wie oft VALORANT in Folge fehlte
}
GONE_TICKS = 2               # so oft muss VALORANT fehlen, bevor vRY zugeht
START_GRACE = 8.0            # so lange gilt ein Startbefehl als "unterwegs"
STOP_GRACE = 2.0             # Spam-Schutz fuer Stop
WATCH_INTERVAL = 3.0
MAX_RESTARTS = 5             # innerhalb von RESTART_WINDOW
RESTART_WINDOW = 900.0


def _enforce_single(pids=None):
    """Mehr als eine vry.exe? Alle ueberzaehligen beenden.

    Bevorzugt bleibt die Instanz am Leben, die wir selbst gestartet haben —
    sonst die mit der kleinsten PID (stabile, reproduzierbare Wahl).
    """
    pids = vry_pids() if pids is None else pids
    if len(pids) < 2:
        return 0
    keep = _proc.get("pid") if _proc.get("pid") in pids else min(pids)
    extra = [p for p in pids if p != keep]
    _kill_pids(extra)
    _proc["pid"] = keep
    _proc["note"] = "%d doppelte RankYoinker-Instanz(en) beendet." % len(extra)
    return len(extra)


def start_vry(force=False):
    """Startet vry.exe — mehrfaches Klicken erzeugt keine zweite Instanz."""
    with _proc_lock:
        now = time.time()
        _proc["desired"] = True
        _proc["giveup"] = False
        _proc["auto"] = True     # ein Start hebt einen frueheren Hart-Stopp auf
        _proc["gone"] = 0
        # Ein Startbefehl ist noch unterwegs: der Prozess taucht in tasklist
        # erst nach ein paar hundert Millisekunden auf — bis dahin ignorieren,
        # sonst startet jeder weitere Klick eine weitere Instanz.
        if not force and now - _proc["last_start"] < START_GRACE:
            return {"ok": True, "started": False, "reason": "pending",
                    "running": True}
        pids = vry_pids()
        if pids:
            _proc["armed"] = False
            killed = _enforce_single(pids)
            _proc["last_start"] = now
            return {"ok": True, "started": False, "reason": "already_running",
                    "running": True, "killedDuplicates": killed}
        # Kein VALORANT (oder Region noch nicht im Spiel-Log) -> Start nur
        # vormerken. Der Watchdog holt ihn nach, sobald alles bereit ist; so
        # läuft vry.exe nie ins Leere und hängt sich auch nicht auf.
        if not vry_ready():
            _proc["armed"] = True
            _proc["note"] = ("VALORANT laeuft noch nicht — RankYoinker startet automatisch, "
                             "sobald das Spiel erreichbar ist."
                             if not game_ready() else
                             "VALORANT startet noch — RankYoinker wartet auf die Region "
                             "im Spiel-Log und startet dann von selbst.")
            return {"ok": True, "started": False, "reason": "waiting_game",
                    "waiting": True, "running": False}
        _proc["armed"] = False
        try:
            proc = _sp_popen([os.path.join(BASE, "vry.exe")], cwd=BASE,
                                    creationflags=CREATE_NO_WINDOW)
        except Exception as e:
            _proc["note"] = "Start fehlgeschlagen: %s" % e
            return {"ok": False, "error": str(e), "running": False}
        _proc["pid"] = proc.pid
        _proc["last_start"] = now
        _proc["misses"] = 0
        _proc["note"] = ""
        return {"ok": True, "started": True, "running": True, "pid": proc.pid}


def _kill_other_servers():
    """Doppelte Log-Server-Instanzen beenden — diese hier bleibt am Leben."""
    ps = (
        "Get-CimInstance Win32_Process -Filter \"Name='pythonw.exe' OR Name='python.exe'\" | "
        "Where-Object { $_.CommandLine -like '*vry_log_server*' -and "
        "$_.ProcessId -ne %d } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
        % os.getpid()
    )
    try:
        _sp_run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                       capture_output=True, timeout=20, creationflags=CREATE_NO_WINDOW)
    except Exception:
        pass


def stop_vry_only():
    """Beendet vry.exe samt Kindprozessen und doppelte Log-Server (Teil von
    stop_everything(); der Prozess selbst beendet sich erst danach).

    Mehrfacher Aufruf ist harmlos: Der Stopp-Wunsch wird gemerkt, der
    Watchdog startet danach nichts mehr von selbst.
    """
    with _proc_lock:
        now = time.time()
        _proc["desired"] = False
        _proc["pid"] = None
        _proc["misses"] = 0
        _proc["armed"] = False       # vorgemerkter Start ist damit hinfaellig
        # Ein ausdrücklicher Stopp (stop_vry.bat) hält auch die Automatik an,
        # sonst würde der Watchdog vry.exe sofort wieder hochziehen.
        _proc["auto"] = False
        # Kurz hintereinander geklickt -> der Kill läuft schon, nichts doppelt tun
        if now - _proc["last_stop"] < STOP_GRACE:
            return {"ok": True, "running": vry_running(), "reason": "pending"}
        _proc["last_stop"] = now
    _kill_all_vry()
    _kill_other_servers()
    return {"ok": True, "running": vry_running()}


def stop_everything():
    """Wirklich alles beenden, inklusive dieses Prozesses (fuer stop_vry.bat)."""
    stop_vry_only()
    threading.Timer(0.8, lambda: os._exit(0)).start()


def _follow_valorant():
    """Koppelt vry.exe an VALORANT: geht mit an und wieder aus.

    Es gibt bewusst keine Start/Stop-Knoepfe mehr — VALORANT starten reicht.
    Das Beenden wird zwei Runden lang gegengeprueft, damit ein kurzer
    Aussetzer von tasklist waehrend eines Map-Ladens nichts abwuergt.
    """
    with _proc_lock:
        if not _proc["auto"]:
            return
        if valorant_present():
            _proc["gone"] = 0
            if not _proc["desired"]:
                # Erst starten, wenn das Spiel auch wirklich erreichbar ist —
                # sonst landet vry.exe wieder in "Connection error, retrying"
                # oder hängt sich beim Lesen der Region auf.
                if not vry_ready():
                    return
                _proc.update({"desired": True, "armed": True, "giveup": False,
                              "misses": 0, "restarts": 0,
                              "note": "VALORANT gestartet — RankYoinker laeuft automatisch mit."})
            return

        # VALORANT ist weg — erst nach mehreren Runden glauben
        _proc["gone"] += 1
        if _proc["gone"] < GONE_TICKS or not (_proc["desired"] or _proc["armed"]):
            return
        _proc.update({"desired": False, "armed": False, "pid": None, "misses": 0,
                      "note": "VALORANT beendet — RankYoinker wurde automatisch mitgeschlossen."})
    if vry_running():
        _kill_all_vry()


# ============================ RankYoinker-Erweiterung ============================
# Sendet alle 60s einen anonymen "Ping" an rankyoinker.de, nur damit die Website
# anzeigen kann, wie viele Leute das Tool gerade aktiv nutzen, und das Team per
# Discord /stats grobe Versions-/Sprachverteilung sehen kann - nur die zufaellige,
# pro Installation einmalig erzeugte Client-ID plus App-Version und UI-Sprache.
# Alle 5 Minuten kommt zusaetzlich ein zweiter, selteneren Bericht dazu (siehe
# _client_report_loop() weiter unten) mit dem verknuepften Riot-Account (Puuid +
# Anzeigename) und lokalen Feature-Nutzungszaehlern, fuers interne, admin-only
# Dashboard - siehe die Datenschutzerklaerung (Abschnitt "RankYoinker-Anwendung")
# fuer die Offenlegung dieser zusaetzlichen Kategorie.
# Von Hand mit CURRENT_VERSION (index.html) und MyAppVersion (RankYoinker.iss)
# synchron halten - bei jedem Release alle drei zusammen hochzaehlen.
APP_VERSION = "2.9.4-dev1"
HEARTBEAT_URL = "https://rankyoinker.de/api/heartbeat"
HEARTBEAT_INTERVAL = 60
_CLIENT_ID_PATH = os.path.join(DATA_DIR, ".rankyoinker_client_id")
_HEARTBEAT_ERR_PATH = os.path.join(DATA_DIR, "rankyoinker-heartbeat-error.txt")

# Anonymer "ein Match wurde getrackt"-Zaehler fuers oeffentliche Live-Stats-
# Embed im Discord (siehe _game_watcher()/_lol_watcher() weiter unten, wo das
# jeweils einmal pro Match ausgeloest wird) - nur "valorant" oder "league",
# sonst nichts, kein Match-/Account-Bezug.
MATCH_TRACKED_NOTIFY_URL = "https://rankyoinker.de/api/notify-match-tracked"


def _notify_match_tracked(game):
    def _send():
        try:
            body = json.dumps({"game": game}).encode("utf-8")
            req = urllib.request.Request(
                MATCH_TRACKED_NOTIFY_URL,
                data=body,
                headers={"Content-Type": "application/json", "User-Agent": "RankYoinker-MatchTracked"},
                method="POST",
            )
            _urlopen_public(req, timeout=10).close()
        except Exception:
            pass
    threading.Thread(target=_send, daemon=True).start()


# Welches Match je Spiel zuletzt gemeldet wurde - AUF DISK, nicht nur im
# Prozessspeicher: der Log-Server startet oft neu (Updates, Abstuerze), und
# eine rein prozessinterne Merkliste haette dasselbe, laengst gemeldete Match
# nach so einem Neustart nochmal als "neu" gesehen und doppelt gezaehlt.
# Nur die letzten MATCHES_TRACKED_SEEN_MAX IDs je Spiel - waechst dadurch
# nicht unbegrenzt (Match-IDs kommen ohnehin nie wieder vor, mehr als 1-2
# braeuchte es dafuer eigentlich nicht, aber ein kleiner Puffer schadet nicht).
MATCHES_TRACKED_SEEN_FILE = os.path.join(DATA_DIR, ".rankyoinker_matches_tracked_seen.json")
MATCHES_TRACKED_SEEN_MAX = 10
_matches_tracked_seen_cache = None


def _notify_match_tracked_once(game, match_id):
    """Meldet ein Match hoechstens EINMAL als getrackt (siehe MATCHES_TRACKED_SEEN_FILE
    oben fuer den Grund, warum das nicht einfach ein Dict im Speicher ist)."""
    global _matches_tracked_seen_cache
    if not match_id:
        return
    match_id = str(match_id)
    if _matches_tracked_seen_cache is None:
        data = _load_json(MATCHES_TRACKED_SEEN_FILE)
        _matches_tracked_seen_cache = data if isinstance(data, dict) else {}
    recent = _matches_tracked_seen_cache.get(game)
    if not isinstance(recent, list):
        recent = []
    if match_id in recent:
        return
    recent.append(match_id)
    _matches_tracked_seen_cache[game] = recent[-MATCHES_TRACKED_SEEN_MAX:]
    _save_json(MATCHES_TRACKED_SEEN_FILE, _matches_tracked_seen_cache)
    record_feature("match_" + game)      # matches played per installation (match_valorant / match_league)
    _notify_match_tracked(game)


# HTTPS-Requests an das ECHTE INTERNET (rankyoinker.de) - nicht zu verwechseln
# mit _SSL oben, das bewusst unverifiziert nur für die lokale LCU-API auf
# 127.0.0.1 ist. Manche (v.a. eingebettete) Python-Distributionen auf Windows
# finden das System-Zertifikatsdepot nicht zuverlässig, wodurch JEDE
# urllib-HTTPS-Anfrage mit einem Zertifikatsfehler scheitert, obwohl ein
# normaler Browser auf demselben PC (eigener, unabhängiger Zertifikats-Stack)
# klaglos funktioniert. Das blieb bisher unbemerkt, weil Fehler beim
# Heartbeat/Update-Download stillschweigend verschluckt wurden. Fix: beim
# Standardkontext bleiben, aber bei einem Zertifikatsfehler einmal mit dem
# mitgelieferten certifi-Bundle (lib/certifi/cacert.pem) erneut versuchen.
#
# 2.6.6: "import certifi" klappte im Dienst NIE - das python310._pth aus dem
# python.org-Embed-Paket (CI) bindet lib/ nicht ein, _CERTIFI_CTX war immer
# None und der Fallback tot. Folge: auf PCs, deren Windows-Zertifikatsdepot die
# Root von pvp.net (IdenTrust Commercial Root CA 1) noch nicht hat (Windows
# laedt Roots erst bei Bedarf nach - Browser/Riot Client loesen das aus,
# Pythons OpenSSL nicht), scheiterte jede pd-/glz-Anfrage des Dienstes mit
# "unable to get local issuer certificate" (Dashboard 2026-11: tausende Fehler
# bei /api/premades, /api/shop, /api/lobby ..., fast nur KR). Jetzt wird
# cacert.pem direkt aus lib/ gelesen (Ordner oder library.zip, je nachdem wie
# cx_Freeze es ablegt), ohne lib/ in sys.path zu haengen.
def _load_certifi_ctx():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        pass
    lib = os.path.join(BASE, "lib")
    try:
        pem = os.path.join(lib, "certifi", "cacert.pem")
        if os.path.isfile(pem):
            return ssl.create_default_context(cafile=pem)
    except Exception:
        pass
    try:
        import zipfile
        with zipfile.ZipFile(os.path.join(lib, "library.zip")) as z:
            text = z.read("certifi/cacert.pem").decode("utf-8", "replace")
        # cadata als str muss reines ASCII sein - die Kommentarzeilen der
        # Datei enthalten Umlaute, darum nur die PEM-Bloecke uebernehmen.
        blocks = re.findall(r"-----BEGIN CERTIFICATE-----[A-Za-z0-9+/=\s]+?-----END CERTIFICATE-----", text)
        if blocks:
            return ssl.create_default_context(cadata="\n".join(blocks))
    except Exception:
        pass
    return None


_CERTIFI_CTX = _load_certifi_ctx()
# Einmal "System scheitert, certifi klappt" gesehen -> danach certifi zuerst
# (spart pro Anfrage einen vergeblichen TLS-Handshake; verifiziert weiter voll).
_TLS_PREFER_CERTIFI = {"on": False}


def _tls_ctx_first():
    return _CERTIFI_CTX if (_CERTIFI_CTX and _TLS_PREFER_CERTIFI["on"]) else None


def _urlopen_public(req, timeout):
    first = _tls_ctx_first()
    if first is not None:
        return urllib.request.urlopen(req, timeout=timeout, context=first)
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.URLError as e:
        # urlopen wirft bei einem TLS-Zertifikatsfehler NICHT direkt
        # ssl.SSLCertVerificationError - http.client fängt jeden OSError
        # (SSLError ist eine Unterklasse davon) während des Verbindungsaufbaus
        # ab und urllib wickelt ihn in URLError ein (e.reason trägt den
        # eigentlichen Fehler). Der erste Versuch dieses Fixes hat genau
        # deswegen nie gegriffen - der Fallback-Zweig war totes Code.
        if _CERTIFI_CTX and isinstance(e.reason, ssl.SSLError):
            r = urllib.request.urlopen(req, timeout=timeout, context=_CERTIFI_CTX)
            _TLS_PREFER_CERTIFI["on"] = True
            return r
        raise


_client_id_lock = threading.Lock()
_client_id_cache = None


def _get_client_id():
    # Heartbeat- und Report-Thread starten direkt nacheinander und fragen beide
    # sofort nach der ID. Ohne Sperre fanden beim allerersten Start beide noch
    # keine Datei und erzeugten je eine EIGENE ID - eine Installation meldete
    # sich dann bis zum nächsten Neustart unter zwei IDs (doppelt gezählt,
    # Heartbeat und Report im Dashboard nie zusammengeführt).
    global _client_id_cache
    with _client_id_lock:
        if _client_id_cache:
            return _client_id_cache
        try:
            with open(_CLIENT_ID_PATH, "r", encoding="utf-8") as f:
                existing = f.read().strip()
                if existing:
                    _client_id_cache = existing
                    return existing
        except OSError:
            pass
        new_id = secrets.token_hex(16)
        try:
            with open(_CLIENT_ID_PATH, "w", encoding="utf-8") as f:
                f.write(new_id)
        except OSError:
            pass
        _client_id_cache = new_id
        return new_id


# Primary Language ID = niedrigstes Byte einer Windows-LCID, stabile Win32-
# Konstanten (siehe "Language Identifier Constants and Strings" bei MS).
_WIN_PRIMARY_LANG = {0x07: "de", 0x09: "en", 0x15: "pl", 0x0c: "fr", 0x0a: "es", 0x1f: "tr", 0x12: "ko",
                     0x16: "pt", 0x19: "ru", 0x11: "ja"}


def _detect_system_lang():
    """Windows-Anzeigesprache als Fallback, wenn config.json noch kein "lang"
    hat - z.B. weil die Overlay-Seite noch nie im Browser geoeffnet wurde
    (das ist der einzige Weg, wie "lang" ueberhaupt hineingeschrieben wird,
    siehe notifyBackendLang() in index.html). Ohne diesen Fallback fiel das
    bisher hart auf "de" zurueck, VOELLIG unabhaengig von der tatsaechlichen
    Systemsprache - deshalb sah die Sprachverteilung in /stats verzerrt
    Richtung Deutsch aus, sobald jemand die Overlay-Seite gar nicht oder erst
    spaeter im Browser aufruft (z.B. weil nur Discord Rich Presence oder die
    Konsole genutzt wird)."""
    try:
        lcid = ctypes.windll.kernel32.GetUserDefaultUILanguage()
        return _WIN_PRIMARY_LANG.get(lcid & 0xFF, "en")
    except Exception:
        return "en"


def _heartbeat_lang():
    """Wie rpc.py._current_lang(), aber eigenstaendig - kein Cross-Import
    zwischen vry_log_server.py und lib/src/rpc.py noetig fuer ein Feld."""
    try:
        data = _load_json(CONFIG_JSON_FILE) or {}
        raw = data.get("lang")
        if raw:
            code = str(raw).lower()
            if code in RPC_LANGS:
                return code
    except Exception:
        pass
    return _detect_system_lang()


def _active_user_heartbeat():
    client_id = _get_client_id()
    while True:
        try:
            # Erst hier gebaut statt einmalig vor der Schleife, damit ein
            # Sprachwechsel waehrend der Laufzeit (Einstellungen-Dropdown) im
            # naechsten Ping sofort ankommt statt erst nach einem Neustart.
            body = json.dumps({
                "clientId": client_id,
                "version": APP_VERSION,
                "lang": _heartbeat_lang(),
            }).encode("utf-8")
            req = urllib.request.Request(
                HEARTBEAT_URL,
                data=body,
                # Ohne eigenen User-Agent fällt urllib auf "Python-urllib/x.y"
                # zurück - das blockt Cloudflare mit 403 (siehe get_auth()
                # weiter unten für denselben, dort schon gelösten Fall bei
                # der VALORANT-API).
                headers={"Content-Type": "application/json", "User-Agent": "RankYoinker-Heartbeat"},
                method="POST",
            )
            _urlopen_public(req, timeout=5).close()
            try:
                os.remove(_HEARTBEAT_ERR_PATH)
            except OSError:
                pass
        except Exception as e:
            report_error("heartbeat", e)
            # Früher komplett verschluckt - ohne das war "warum zeigt die
            # Website 0 an, obwohl das Tool läuft" nicht diagnostizierbar.
            # Nur der letzte Fehler wird gehalten (überschrieben), damit die
            # Datei nicht unbegrenzt wächst.
            try:
                with open(_HEARTBEAT_ERR_PATH, "w", encoding="utf-8") as f:
                    f.write("%s: %s: %s\n" % (
                        time.strftime("%Y-%m-%d %H:%M:%S"), type(e).__name__, e))
            except OSError:
                pass
        time.sleep(HEARTBEAT_INTERVAL)


# ---- Feature-Nutzung + Account-Bericht alle 5 Minuten ----
# Getrennt vom 60s-Heartbeat oben, weil hier tatsaechlich der verknuepfte
# Riot-Account mitgeschickt wird (Puuid + Anzeigename) - das gehoert nicht in
# den haeufigen, bewusst minimalen Heartbeat. Nur fuers interne, admin-only
# Dashboard (rankyoinker.de/dashboard) gedacht, nicht oeffentlich einsehbar.
FEATURE_COUNTS_PATH = os.path.join(DATA_DIR, ".rankyoinker_feature_counts.json")
CLIENT_REPORT_URL = "https://rankyoinker.de/api/client-report"
CLIENT_REPORT_INTERVAL = 300
_LAST_REPORT_PATH = os.path.join(DATA_DIR, ".rankyoinker_last_report.json")
_feature_lock = threading.Lock()
_feature_counts = None


def _load_feature_counts():
    global _feature_counts
    if _feature_counts is None:
        data = _load_json(FEATURE_COUNTS_PATH)
        _feature_counts = data if isinstance(data, dict) else {}
    return _feature_counts


def record_feature(name):
    """Zaehlt lokal, wie oft ein Feature benutzt wurde - reiner Zaehler pro
    Name, kein Zeitpunkt, kein Zusammenhang mit einem bestimmten Match. Wird
    NICHT bei jeder Nutzung einzeln verschickt, sondern gesammelt und alle
    5 Minuten als Momentaufnahme mitgeschickt (siehe _client_report_loop)."""
    try:
        with _feature_lock:
            counts = _load_feature_counts()
            counts[name] = counts.get(name, 0) + 1
            _save_json(FEATURE_COUNTS_PATH, counts)
    except Exception:
        pass


def _riot_client_account():
    """Puuid + Riot-ID direkt aus dem lokalen Riot Client (Chat-Sitzung) -
    funktioniert, sobald man im Riot-Launcher eingeloggt ist, unabhaengig
    davon, ob VALORANT oder League laufen. None, wenn nicht ermittelbar."""
    try:
        if not os.path.exists(LOCKFILE):
            return None
        with open(LOCKFILE, "r", encoding="utf-8", errors="replace") as fh:
            parts = fh.read().strip().split(":")
        if len(parts) < 5:
            return None
        basic = base64.b64encode(("riot:" + parts[3]).encode()).decode()
        status, j = _http("https://127.0.0.1:%s/chat/v1/session" % parts[2],
                          {"Authorization": "Basic " + basic}, local_unverified=True)
        if status != 200 or not isinstance(j, dict):
            return None
        puuid = j.get("puuid")
        if not _is_puuid(puuid or ""):
            return None
        gn, tag = j.get("game_name"), j.get("game_tag")
        return {"puuid": puuid, "name": "%s#%s" % (gn, tag) if gn and tag else (gn or None)}
    except Exception:
        return None


def _current_riot_account():
    """Bestmoegliches Wissen ueber den gerade eingeloggten Riot-Account - nur
    Puuid und Anzeigename, sonst nichts. Versucht zuerst VALORANT (get_auth()),
    das aber zwingend ShooterGame.log braucht (siehe dortigen RiotError) - ein
    Account, der ausschliesslich League spielt und VALORANT nie gestartet hat,
    kam darueber nie durch und wurde im Dashboard faelschlich als "kein Account
    verknuepft" gefuehrt. Faellt deshalb seit 2026-09-29 auf den League Client
    (lol_current_summoner(), voellig unabhaengig von VALORANT/ShooterGame.log)
    zurueck, wenn der VALORANT-Weg nichts liefert. None, wenn ueber KEINEN der
    beiden Wege ein Login erkennbar ist."""
    try:
        auth = get_auth()
        puuid = auth.get("puuid")
        if puuid:
            name = None
            try:
                name = names_for([puuid]).get(puuid)
            except Exception:
                pass
            if not name:
                rc = _riot_client_account()
                if rc and rc["puuid"] == puuid:
                    name = rc["name"]
            return {"puuid": puuid, "name": name}
    except Exception:
        pass
    # Riot Client allein reicht: eingeloggt im Launcher, aber (noch) kein
    # Spiel gestartet bzw. VALORANT nie gestartet (get_auth() braucht
    # ShooterGame.log fuer die Region). Vorher landeten solche Installationen
    # im Dashboard als "kein Account".
    rc = _riot_client_account()
    if rc:
        return rc
    try:
        summoner = lol_current_summoner()
        puuid = summoner.get("puuid")
        if puuid:
            game_name = summoner.get("gameName") or summoner.get("displayName")
            tag_line = summoner.get("tagLine")
            name = "%s#%s" % (game_name, tag_line) if game_name and tag_line else game_name
            return {"puuid": puuid, "name": name}
    except Exception:
        pass
    return None


# ---- Fehler-Telemetrie fürs Admin-Dashboard ----
# Unerwartete Fehler (kaputte LCU-Verbindung, abgestürzte Automatik,
# fehlgeschlagenes Update, Ausnahmen in Endpunkten) gehen still mit dem
# Client-Report an rankyoinker.de, damit Ausfälle wie "League komplett tot
# nach 2.3.14" im Dashboard auffallen statt erst durch Zufall. Erwartete
# Zustände ("Riot Client läuft nicht") werden bewusst NICHT gemeldet.
# Nur im Speicher, je App-Start eigene Sitzungs-ID; Windows-Benutzernamen in
# Pfaden werden vor dem Senden entfernt.
TELEMETRY_MAX = 20
_telemetry_lock = threading.Lock()
_telemetry = {}
_TELEMETRY_SESSION = secrets.token_hex(6)
_USER_PATH_RE = re.compile(r"([A-Za-z]:[\\/]+Users[\\/]+)[^\\/'\"\r\n]+", re.IGNORECASE)


def _scrub(text):
    return _USER_PATH_RE.sub(r"\1<user>", str(text))[:300]


# 2.8.2: Netz-Aussetzer zu einem fernen Server (Riot glz/pd, rankyoinker.de, Google) - Zeitueberschreitung,
# TLS-Handshake haengt, Verbindung abgelehnt/Host nicht erreichbar, Verbindung mitten im TLS gekappt. Sagen
# nichts ueber einen Fehler in RankYoinker (Telemetrie 2.8.1: "api /api/lobby", "auto-update", "chattr" und
# 1466 Mal "game-overlay" bei zwei Installationen, deren Leitung zu Riot gestoert war). Zertifikatsfehler
# (CERTIFICATE_VERIFY_FAILED) zaehlen bewusst NICHT dazu - die zeigten 2.6.6 einen echten Fehler.
_NET_WINERR = frozenset((10050, 10051, 10060, 10061, 10064, 10065))


def _net_hiccup(err):
    reason = getattr(err, "reason", None) if isinstance(err, urllib.error.URLError) else None
    if isinstance(err, urllib.error.HTTPError):
        return False
    for x in (err, reason):
        if isinstance(x, (socket.timeout, TimeoutError, ConnectionRefusedError, ssl.SSLEOFError)):
            return True
        if isinstance(x, ssl.SSLCertVerificationError):
            return False
        if isinstance(x, OSError) and getattr(x, "winerror", None) in _NET_WINERR:
            return True
        if isinstance(x, (OSError, ssl.SSLError)):
            low = str(x).lower()
            if ("timed out" in low or "eof occurred in violation of protocol" in low) and "certificate" not in low:
                return True
    if isinstance(err, urllib.error.URLError) and isinstance(reason, str):
        low = reason.lower()
        return "timed out" in low or "eof occurred" in low
    return False


def _telemetry_noise(source, err):
    """Erwartbare Netz-Aussetzer, die nichts über einen Fehler in RankYoinker
    aussagen und das Dashboard nur zumüllen (Stand 2026-10-11 die Mehrheit
    aller Einträge):
    * Browser/Handy hat die Verbindung geschlossen, bevor die Antwort raus
      war (WinError 10053/10054, Broken Pipe) - z. B. Tab gewechselt.
    * Heartbeat erreicht rankyoinker.de kurz nicht (Timeout, 5xx, DNS) -
      fehlende Heartbeats sieht man im Dashboard ohnehin.
    * League Client lehnt die Verbindung ab (WinError 10061) - passiert beim
      Schliessen/Neustarten des Clients, bevor das Lockfile weg ist.
    * 2.6.6: dieselben Abbrüche, wenn urllib sie als URLError verpackt
      (steckt dann in .reason), PC offline/DNS weg (getaddrinfo, 11001) und
      der lokale Riot Client lehnt ab (10061 bei /api/..., beim Beenden)."""
    reason = getattr(err, "reason", None)
    for x in (err, reason):
        if isinstance(x, (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, socket.gaierror)):
            return True
    if str(source).startswith("api ") and isinstance(reason, ConnectionRefusedError):
        return True
    if _net_hiccup(err):
        return True
    if source == "heartbeat":
        if isinstance(err, urllib.error.HTTPError):
            return err.code >= 500
        return isinstance(err, (urllib.error.URLError, TimeoutError, socket.timeout, ConnectionError, OSError))
    if source == "lcu":
        return isinstance(err, ConnectionRefusedError) or isinstance(reason, ConnectionRefusedError)
    return False


def report_error(source, err):
    try:
        if _telemetry_noise(source, err):
            return
        etype = type(err).__name__ if isinstance(err, BaseException) else "Error"
        msg = _scrub(err)
        key = "%s|%s|%s" % (source, etype, msg[:120])
        now = int(time.time() * 1000)
        with _telemetry_lock:
            e = _telemetry.get(key)
            if e:
                e["count"] += 1
                e["lastAt"] = now
                return
            if len(_telemetry) >= TELEMETRY_MAX:
                del _telemetry[min(_telemetry, key=lambda k: _telemetry[k]["lastAt"])]
            _telemetry[key] = {"source": str(source)[:40], "type": etype[:60], "message": msg,
                               "count": 1, "firstAt": now, "lastAt": now}
    except Exception:
        pass


def _telemetry_snapshot():
    with _telemetry_lock:
        return sorted((dict(v) for v in _telemetry.values()), key=lambda e: -e["lastAt"])


# ---- Usage statistics: anonymous, can be turned off (2.5.12) ----
# Until 2.5.11 the client report carried the Riot ID and puuid next to the feature counters, so the
# server held a list of "this Riot account used Instalock". Now the account only leaves the PC as an
# HMAC with a random salt that never leaves this PC (DATA_DIR/.account-salt): the server can count
# accounts per installation, but can neither reverse the value nor check whether a known puuid is in
# it. Settings -> About -> "Anonymous usage statistics" (config.json "usageStats", default on) stops
# the client report (feature counters, account count, error reports) and asks the server to delete
# this installation's entry. The heartbeat (clientId, version, language) is always sent.
_ACCOUNT_SALT_PATH = os.path.join(DATA_DIR, ".account-salt")
_account_salt_cache = None


def _account_salt():
    global _account_salt_cache
    if _account_salt_cache is None:
        salt = None
        try:
            with open(_ACCOUNT_SALT_PATH, "r", encoding="utf-8") as f:
                salt = f.read().strip()
        except OSError:
            pass
        if not salt or not re.fullmatch(r"[0-9a-f]{64}", salt):
            salt = secrets.token_hex(32)
            try:
                with open(_ACCOUNT_SALT_PATH, "w", encoding="utf-8") as f:
                    f.write(salt)
            except OSError:
                pass
        _account_salt_cache = salt
    return _account_salt_cache


def _account_hash(puuid):
    if not puuid:
        return None
    return hmac.new(_account_salt().encode("ascii"), str(puuid).lower().encode("utf-8"),
                    hashlib.sha256).hexdigest()[:32]


def usage_stats_enabled():
    try:
        return (_load_json(CONFIG_JSON_FILE) or {}).get("usageStats") is not False
    except Exception:
        return True


def set_usage_stats(on, local=True):
    """Settings -> About -> "Anonymous usage statistics". Only from the PC itself."""
    if not local:
        return {"ok": True, "ignored": True}
    on = on is True
    with _config_lock:
        try:
            data = _load_json(CONFIG_JSON_FILE, for_update=True)
        except _FileBusy:
            return _config_busy()
        if data.get("usageStats", True) is on:
            return {"ok": True}
        data["usageStats"] = on
        _save_json(CONFIG_JSON_FILE, data)
    _client_report_wake.set()
    return {"ok": True}


def set_update_channel(channel, local=True):
    """Settings -> About -> "Get dev versions" (2.7.2-dev2). Before, "updateChannel" could only be
    set by hand in config.json. Only from the PC itself."""
    if not local:
        return {"ok": True, "ignored": True}
    channel = "dev" if str(channel or "").lower() == "dev" else "stable"
    with _config_lock:
        try:
            data = _load_json(CONFIG_JSON_FILE, for_update=True)
        except _FileBusy:
            return _config_busy()
        if str(data.get("updateChannel", "stable")).lower() == channel:
            return {"ok": True, "updateChannel": channel}
        data["updateChannel"] = channel
        _save_json(CONFIG_JSON_FILE, data)
    if channel == "dev":
        record_feature("update_channel_dev")
    return {"ok": True, "updateChannel": channel}


_client_report_wake = threading.Event()


def _client_report_post(payload):
    req = urllib.request.Request(
        CLIENT_REPORT_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "RankYoinker-ClientReport"},
        method="POST",
    )
    _urlopen_public(req, timeout=10).close()


def _client_report_loop():
    client_id = _get_client_id()
    while True:
        try:
            if not usage_stats_enabled():
                # turned off: ask the server once to delete this installation's entry, then stay quiet
                last = _load_json(_LAST_REPORT_PATH) or {}
                if not (isinstance(last, dict) and last.get("_optedOut")):
                    _client_report_post({"clientId": client_id, "version": APP_VERSION, "optOut": True})
                    _save_json(_LAST_REPORT_PATH, {"_optedOut": True})
                _client_report_wake.wait(CLIENT_REPORT_INTERVAL)
                _client_report_wake.clear()
                continue
            acc = _current_riot_account()
            account = _account_hash(acc.get("puuid")) if isinstance(acc, dict) else None
            with _feature_lock:
                features = dict(_load_feature_counts())
            errors = _telemetry_snapshot()
            snapshot = {"account": account, "features": features, "errors": errors}
            last = _load_json(_LAST_REPORT_PATH) or {}
            if not isinstance(last, dict) or not isinstance(last.get("account"), (str, type(None))):
                last = {}       # snapshot from <= 2.5.11 (account was {puuid, name}) or after opting out
            sent_at = last.pop("_sentAt", 0)
            # Nur senden, wenn sich seit dem letzten Mal wirklich etwas
            # geaendert hat (neuer Account, neue Feature-Nutzung) - ein
            # unveraenderter Stand alle 5 Minuten erneut zu verschicken,
            # waere reine Serverlast ohne neue Information. Spaetestens alle
            # 6 h aber trotzdem: Ging der Eintrag auf dem Server verloren
            # (Aufraeumen, abgelehnter Report), haette die App sonst nie
            # wieder etwas geschickt und der Account fehlte dauerhaft.
            # Einen schon bekannten Account nicht durch "gerade kein Riot
            # Client offen" (None) ersetzen - das ist keine Aenderung.
            if account is None and last.get("account"):
                account = last["account"]
                snapshot["account"] = account
            if snapshot != last or time.time() - sent_at > 6 * 3600:
                _client_report_post({
                    "clientId": client_id,
                    "version": APP_VERSION,
                    "lang": _heartbeat_lang(),
                    "account": account,          # HMAC, see _account_hash() - never puuid or Riot ID
                    "features": features,
                    "session": _TELEMETRY_SESSION,
                    "errors": errors,
                })
                _save_json(_LAST_REPORT_PATH, dict(snapshot, _sentAt=time.time()))
        except Exception:
            pass
        _client_report_wake.wait(CLIENT_REPORT_INTERVAL)
        _client_report_wake.clear()


# ---- Automatisches Update (mit Pflicht-Hash-Prüfung) ----
# Das Overlay (index.html) fragt rankyoinker.de/api/version ab und zeigt ein
# zentriertes Popup, sobald der Spieler nicht im Match ist. Klickt der Nutzer
# auf "Jetzt installieren", ruft der Browser diesen Endpunkt LOKAL auf
# (siehe _local_only()) und schickt dabei den SHA256-Hash mit, den die
# Website für die aktuelle Version angibt.
#
# SICHERHEIT: Die heruntergeladene Datei wird NUR ausgeführt, wenn ihr
# SHA256-Hash exakt mit dem von der Website gemeldeten Hash übereinstimmt.
# Ohne passenden Hash wird nichts gestartet und die Datei sofort gelöscht.
# Das verhindert, dass eine manipulierte/beschädigte Datei (kompromittierter
# Server, DNS-Hijack, Übertragungsfehler) je ausgeführt wird.
# BASE statt %TEMP% - genau wie schon bei _HEARTBEAT_ERR_PATH (das
# zuverlässig funktioniert hat). %TEMP% kann sich je nach Aufrufkontext
# (z.B. innerhalb der elevierten Installer-Kette) anders auflösen als das
# %TEMP%, das man selbst im Explorer nachschaut - die Datei existierte
# dadurch scheinbar nie, obwohl der Code lief.
_UPDATE_LOG_PATH = os.path.join(DATA_DIR, "rankyoinker-update-log.txt")


def _ulog(msg):
    """Haengt eine Zeile ans Update-Log an. Wird ab dem allerersten Schritt
    genutzt (nicht erst ab dem Installer-Start) - vorher gab es keine Spur,
    wenn schon Download oder Hash-Pruefung scheiterten, und "die Log-Datei
    fehlt komplett" liess sich nicht von "der Klick kam nie an" unterscheiden."""
    try:
        with open(_UPDATE_LOG_PATH, "a", encoding="utf-8") as f:
            f.write("%s: %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except OSError:
        pass


VERSION_CHECK_URL = "https://rankyoinker.de/api/version"
GITHUB_RELEASE_BASE = "https://github.com/zdruqz-js/rankyoinker/releases/download"


def _update_channel():
    try:
        cfg = _load_json(CONFIG_JSON_FILE)
        if str((cfg or {}).get("updateChannel", "stable")).lower() == "dev":
            return "dev"
    except Exception:
        pass
    return "stable"


def _fetch_version_info():
    """(Kanal, Antwort von rankyoinker.de/api/version) - Antwort None bei Fehler."""
    channel = _update_channel()
    url = VERSION_CHECK_URL + ("?channel=dev" if channel == "dev" else "")
    status, j = _http(url, {"User-Agent": "RankYoinker-Updater"})
    return channel, (j if status == 200 and isinstance(j, dict) else None)


def _resolve_official_update():
    """Ermittelt downloadUrl + Hash SELBST per eigenem, echtem HTTPS-Aufruf an
    rankyoinker.de - nimmt sie NICHT mehr vom Aufrufer entgegen (der frueher
    einfach body.get("downloadUrl")/body.get("sha256") direkt an
    trigger_self_update() durchgereicht hat). Das war die eigentliche Luecke:
    selbst mit _origin_ok_silent() als zusaetzlicher Absicherung waere es
    unsauber, dem Browser hier weiter zu vertrauen - der Hash-Vergleich
    unten ist nur noch sinnvoll, wenn beide Seiten (Soll UND Ist) wirklich
    vom Server kommen, nicht wenn der Aufrufer beide frei waehlen kann
    (Community-Sicherheitsbericht, 2026-09-28).
    Zusaetzlich: downloadUrl wird nicht aus der JSON-Antwort uebernommen,
    sondern selbst aus dem bekannten GitHub-Release-Muster gebaut (genau wie
    server.js es fuer /download tut) - selbst wenn rankyoinker.de kompromittiert
    waere und einen falschen Hash ausliefert, muesste ein Angreifer zusaetzlich
    eine passende, signierte Datei tatsaechlich unter genau dieser GitHub-
    Release-URL veroeffentlichen (siehe Sigstore-Attestation im Repo), statt
    nur irgendeine beliebige URL angeben zu koennen.
    """
    j = _fetch_version_info()[1]
    if not j or not j.get("version") or not j.get("sha256"):
        return None
    version = str(j["version"])
    filename = "RankYoinker-SetupV%s.exe" % version
    download_url = "%s/v%s/%s" % (GITHUB_RELEASE_BASE, version, filename)
    return download_url, str(j["sha256"]).lower(), version


def _ps_quote(value):
    """String als PowerShell-Literal in einfachen Anfuehrungszeichen."""
    return "'" + str(value).replace("'", "''") + "'"


UPDATE_PENDING_PATH = os.path.join(DATA_DIR, "rankyoinker-update-pending.json")


def _write_update_pending(version):
    """Merkt sich das Update-Ziel - der naechste Start prueft, ob es geklappt hat."""
    try:
        _save_json(UPDATE_PENDING_PATH, {"target": str(version), "from": APP_VERSION, "at": int(time.time()),
                                         "auto": bool(_auto_upd.get("firing")), "sim": bool(_auto_upd.get("sim"))})
    except Exception:
        pass


def check_pending_update():
    """Beim Start: lief das letzte Update wirklich durch? Sonst als Fehler
    melden (Dashboard-Telemetrie), statt dass es lautlos verschwindet."""
    # Rest des alten Batch-Warteskripts (bis 2.4.5-dev5): der neue Installer
    # beendet dessen cmd.exe, bevor es sich selbst loeschen kann
    try:
        os.remove(os.path.join(DATA_DIR, "rankyoinker-update-wait.bat"))
    except OSError:
        pass
    try:
        if not os.path.exists(UPDATE_PENDING_PATH):
            return
        info = _load_json(UPDATE_PENDING_PATH) or {}
        os.remove(UPDATE_PENDING_PATH)
    except Exception:
        return
    target = str(info.get("target") or "")
    via = ""
    try:
        with open(UPDATE_VIA_PATH, "r", encoding="ascii", errors="replace") as f:
            via = f.read().strip()[:60]
        os.remove(UPDATE_VIA_PATH)
    except OSError:
        pass
    if via:
        # 2.7.3-dev1: lief das Update ueber die Windows-Aufgabe (ohne UAC) oder fiel es zurueck?
        if via != "task":
            record_feature("update_uac_fallback")
        elif target == APP_VERSION:
            record_feature("update_silent")
        if via == "uac":
            # Warteskript bis 2.8.1 schrieb keinen Grund - jetzt selbst nachsehen (Stand nach dem Update)
            try:
                ready = _update_task_ready()
            except Exception:
                ready = None
            why = _update_task_why.get("why") or ""
            if why and "uac:" + why in UPDATE_TASK_EXPECTED:
                via = "uac:" + why
            else:
                via = "uac (jetzt: %s)" % ("Aufgabe da" if ready else (why or "?"))
        if via != "task" and via not in UPDATE_TASK_EXPECTED:
            report_error("update-task", "Update-Aufgabe nicht genutzt: %s (Ziel %s)" % (via, target))
    if info.get("auto") and target:
        # 2.7.7: Auto-Update bei grossem Rueckstand - Overlay zeigt einmal "automatisch aktualisiert"
        record_feature("update_auto_ok" if target == APP_VERSION else "update_auto_failed")
        if target == APP_VERSION:
            _auto_upd["done"] = {"from": str(info.get("from") or ""), "to": target, "at": time.time(),
                                 "sim": bool(info.get("sim"))}
    if not target or target == APP_VERSION:
        if target:
            _ulog("Update auf %s erfolgreich (laeuft jetzt, Weg: %s)." % (target, via or "uac"))
        return
    if time.time() - float(info.get("at") or 0) > 6 * 3600:
        return                                # uralt, nicht mehr aussagekraeftig
    msg = "Update auf %s fehlgeschlagen, es laeuft weiter %s (Weg: %s)" % (target, APP_VERSION, via or "uac")
    _ulog(msg + " (siehe rankyoinker-setup.log).")
    report_error("self-update", msg)


UPDATE_TASK_NAME = "RankYoinker Updater"
UPDATE_VIA_PATH = os.path.join(DATA_DIR, "rankyoinker-update-via.txt")


def _update_task_ready():
    """Gibt es die Windows-Aufgabe "RankYoinker Updater" (seit 2.7.3-dev1, siehe setup/update_task.ps1)?
    Dann installiert sie das Update als SYSTEM - ohne UAC-Abfrage. Sie sucht den Installer unter
    <Profil>/AppData/Local/RankYoinker - bei umgeleitetem LOCALAPPDATA fände sie ihn nicht."""
    # 2.8.2: Grund in _update_task_why (landet als "uac:<grund>" in der Telemetrie - bis 2.8.1 stand dort
    # nur "uac", vier Installationen fielen bei jedem Update ohne erkennbaren Grund auf UAC zurueck)
    _update_task_why["why"] = ""
    if os.name != "nt":
        _update_task_why["why"] = "nont"
        return False
    try:
        prof = os.environ.get("USERPROFILE", "")
        want = os.path.normcase(os.path.join(prof, "AppData", "Local", "RankYoinker"))
        if not prof or os.path.normcase(os.path.abspath(DATA_DIR)) != want:
            _ulog("Update-Aufgabe nicht nutzbar: Datenordner %s liegt nicht im Profil." % DATA_DIR)
            _update_task_why["why"] = "datadir"
            return False
        if not _under_program_files(BASE):
            # so gewollt: der Installer richtet die Aufgabe ausserhalb von Program Files nicht ein
            _ulog("Update-Aufgabe nicht nutzbar: Programmordner liegt nicht unter Program Files.")
            _update_task_why["why"] = "notpf"
            return False
        if not os.path.exists(os.path.join(BASE, "setup", "update_task.ps1")):
            _update_task_why["why"] = "noscript"
            return False
        r = _sp_run(["schtasks", "/Query", "/TN", UPDATE_TASK_NAME], capture_output=True, timeout=10,
                    creationflags=CREATE_NO_WINDOW)
        if r.returncode != 0:
            _update_task_why["why"] = "notask"
        return r.returncode == 0
    except Exception as e:
        _ulog("Update-Aufgabe nicht pruefbar: %s: %s" % (type(e).__name__, e))
        _update_task_why["why"] = "query"
        return False


_update_task_why = {"why": ""}
# Gruende, aus denen die Aufgabe absichtlich fehlt - Rueckfall auf UAC ist dann kein Fehler
UPDATE_TASK_EXPECTED = frozenset(("uac:notpf", "uac:datadir", "uac:nont"))


def _under_program_files(path):
    """Wie install_all.py: nur unter Program Files richtet der Installer die Aufgabe ein."""
    p = os.path.normcase(os.path.abspath(path)).rstrip("\\") + "\\"
    for var in ("ProgramW6432", "ProgramFiles"):
        base = os.environ.get(var, "")
        if base and p.startswith(os.path.normcase(os.path.abspath(base)).rstrip("\\") + "\\"):
            return True
    return False


def _update_waiter_ps1(pid, installer, target, log_path, setup_log, pythonw, script, appdir, sha256="",
                       use_task=False, task_name=UPDATE_TASK_NAME, state_path="", via_path="", uac_why=""):
    """PowerShell-Warteskript fuer das Selbst-Update (siehe _trigger_self_update).

    Seit 2.7.3-dev1 zuerst ueber die Windows-Aufgabe (SYSTEM, keine UAC-Abfrage): Aufgabe starten,
    auf setup/update-state.json warten, danach den Dienst SELBST als Nutzer starten (der Installer
    laeuft als SYSTEM und startet ihn absichtlich nicht). Startet die Aufgabe nicht oder lehnt sie ab,
    bevor sie installiert hat -> wie bisher Installer mit UAC. Ergebnis ("task"/"uac:<grund>") in
    via_path, check_pending_update meldet es.

    Laeuft unter Windows PowerShell 5.1 - also keine PS7-Syntax (kein ?:, ??, &&).
    """
    q = _ps_quote
    restart = "if ((Test-Path -LiteralPath %s) -and (Test-Path -LiteralPath %s)) { Start-Process -FilePath %s -ArgumentList ('\"' + %s + '\"') -WorkingDirectory %s }" % (
        q(pythonw), q(script), q(pythonw), q(script), q(appdir))
    return "\r\n".join([
        "$ErrorActionPreference = 'SilentlyContinue'",
        "$log = %s" % q(log_path),
        "function L([string]$m) { Add-Content -LiteralPath $log -Value ('[' + (Get-Date -Format 'yyyy-MM-dd HH:mm:ss.ff') + '] ' + $m) -Encoding UTF8 }",
        "function Get-Status { try { return Invoke-RestMethod -Uri 'http://127.0.0.1:1101/status' -TimeoutSec 3 -UseBasicParsing } catch { return $null } }",
        "function Test-Installer { return [bool](Get-Process -Name 'rankyoinker-update*' -ErrorAction SilentlyContinue) }",
        "function Read-State { try { return (Get-Content -LiteralPath %s -Raw -ErrorAction Stop | ConvertFrom-Json) } catch { return $null } }" % q(state_path or "-"),
        "$target = %s" % q(target),
        "L ('Update gestartet, warte auf PID %d...')" % int(pid),
        "try { Wait-Process -Id %d -Timeout 30 -ErrorAction Stop } catch { }" % int(pid),
        "if (Get-Process -Id %d -ErrorAction SilentlyContinue) { L 'Alter Prozess laeuft nach 30 s noch - beende ihn hart.'; Stop-Process -Id %d -Force }" % (int(pid), int(pid)),
        # Seit 2.5.3: Hash DIREKT vor dem Start noch einmal pruefen - die Datei liegt in einem
        # Ordner, den jedes Programm des Nutzers beschreiben darf, und der Installer laeuft
        # danach mit Admin-Rechten. Passt er nicht mehr: nichts starten, Dienst wieder hoch.
        "$want = %s" % q(str(sha256 or "").lower()),
        "if ($want) {",
        "  $have = ''",
        "  try { $have = (Get-FileHash -LiteralPath %s -Algorithm SHA256).Hash.ToLower() } catch { }" % q(installer),
        "  if ($have -ne $want) {",
        "    L ('ABBRUCH: Installer nach der Pruefung veraendert (' + $have + ') - nichts gestartet.')",
        "    Remove-Item -LiteralPath %s -Force -ErrorAction SilentlyContinue" % q(installer),
        "    " + restart,
        "    Remove-Item -LiteralPath $MyInvocation.MyCommand.Path -Force -ErrorAction SilentlyContinue",
        "    exit",
        "  }",
        "  L 'Hash direkt vor dem Start erneut geprueft - passt.'",
        "}",
        # --- 2.7.3-dev1: erst die Windows-Aufgabe (ohne UAC) ---
        "$via = %s" % q("uac:" + uac_why if (uac_why and not use_task) else "uac"),
        "if (%s) {" % ("$true" if use_task else "$false"),
        "  $t0 = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()",
        "  L 'Starte die Update-Aufgabe (ohne UAC-Abfrage)...'",
        "  $out = & schtasks.exe /Run /TN %s 2>&1" % q(task_name),
        "  $rc = $LASTEXITCODE",
        "  if ($rc -ne 0) {",
        "    L ('Aufgabe liess sich nicht starten (rc ' + $rc + ': ' + ($out -join ' ') + ') - Installer mit UAC.')",
        "    $via = 'uac:run'",
        "  } else {",
        "    $res = $null; $seen = $false; $begun = $false",
        "    $deadline = (Get-Date).AddSeconds(30)",
        "    while ((Get-Date) -lt $deadline) {",
        "      $st = Read-State",
        "      if ($st -and ([int64]$st.at -ge $t0)) { $seen = $true; break }",
        "      Start-Sleep -Milliseconds 500",
        "    }",
        "    if (-not $seen) {",
        "      L 'Aufgabe hat nach 30 s nicht angefangen - Installer mit UAC.'",
        "      $via = 'uac:nostart'",
        "    } else {",
        "      $deadline = (Get-Date).AddSeconds(900)",
        "      while ((Get-Date) -lt $deadline) {",
        "        $st = Read-State",
        "        if ($st -and ([int64]$st.at -ge $t0)) {",
        "          if ([string]$st.phase -eq 'install') { if (-not $begun) { L ('Aufgabe installiert ' + [string]$st.version + ' ...') }; $begun = $true }",
        "          if (@('done', 'error', 'rejected') -contains [string]$st.phase) { $res = $st; break }",
        "        }",
        "        Start-Sleep -Milliseconds 700",
        "      }",
        "      if (-not $res) {",
        "        L 'Aufgabe nach 15 Min. nicht fertig - kein zweiter Installer, nur Sicherheitsnetz.'",
        "        $via = 'task:timeout'",
        "      } elseif ([string]$res.phase -eq 'done') {",
        "        L ('Aufgabe fertig: Installer-Exit ' + [string]$res.code + ' (Version ' + [string]$res.version + ').')",
        "        $via = 'task'",
        "      } elseif ($begun -or ([int]$res.started -eq 1)) {",
        "        L ('Aufgabe brach waehrend der Installation ab (' + [string]$res.why + ') - kein zweiter Installer.')",
        "        $via = 'task:' + [string]$res.why",
        "      } else {",
        "        L ('Aufgabe lehnt ab (' + [string]$res.phase + '/' + [string]$res.why + ') - Installer mit UAC.')",
        "        $via = 'uac:' + [string]$res.phase + '-' + [string]$res.why",
        "      }",
        "    }",
        "  }",
        "}",
        "try { Set-Content -LiteralPath %s -Value $via -Encoding ASCII } catch { }" % q(via_path or "-"),
        "if ($via -like 'task*') {",
        # Der Installer lief als SYSTEM und startet den Dienst absichtlich nicht - das machen wir als Nutzer
        "  if (-not (Get-Status)) { L 'Starte den Dienst als Nutzer...'; " + restart + " }",
        "  $ok = $false",
        "  $start = Get-Date",
        "  while (((Get-Date) - $start).TotalSeconds -lt 90) {",
        "    $s = Get-Status",
        "    if ($s -and ([string]$s.appVersion -eq $target)) { $ok = $true; break }",
        "    if ((((Get-Date) - $start).TotalSeconds -gt 25) -and -not $s) { L 'Dienst antwortet nicht - zweiter Startversuch.'; " + restart + "; Start-Sleep -Seconds 10 }",
        "    Start-Sleep -Seconds 1",
        "  }",
        "  if ($ok) { L ('Update erfolgreich (ohne UAC): Version ' + $target + ' laeuft.') }",
        "  else { $s = Get-Status; L ('UPDATE FEHLGESCHLAGEN (Aufgabe): es laeuft ' + [string]$s.appVersion + ' statt ' + $target + '. Installer-Log: ' + %s) }" % q(os.path.join(appdir, "setup", "update-setup.log")),
        "  Remove-Item -LiteralPath $MyInvocation.MyCommand.Path -Force -ErrorAction SilentlyContinue",
        "  exit",
        "}",
        "L ('Alter Prozess beendet, starte Installer (' + %s + ')...')" % q(installer),
        # /CLOSEAPPLICATIONS: der Restart Manager schliesst auch fremde Prozesse,
        # die Dateien in {app} offen halten (still sonst: Abbruch ohne Meldung)
        "$setupArgs = @('/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/SP-', '/CLOSEAPPLICATIONS', ('/LOG=\"' + %s + '\"'))" % q(setup_log),
        "try { Start-Process -FilePath %s -ArgumentList $setupArgs } catch { L ('Installer konnte nicht gestartet werden: ' + $_.Exception.Message) }" % q(installer),
        "$start = Get-Date",
        "$ok = $false",
        "while (((Get-Date) - $start).TotalSeconds -lt 240) {",
        "  $s = Get-Status",
        "  if ($s -and ([string]$s.appVersion -eq $target)) { $ok = $true; break }",
        "  if ((((Get-Date) - $start).TotalSeconds -gt 20) -and -not (Test-Installer)) {",
        "    Start-Sleep -Seconds 10",
        "    $s = Get-Status",
        "    if ($s -and ([string]$s.appVersion -eq $target)) { $ok = $true }",
        "    break",
        "  }",
        "  Start-Sleep -Seconds 1",
        "}",
        "if ($ok) {",
        "  L ('Update erfolgreich: Version ' + $target + ' laeuft.')",
        "} else {",
        "  $s = Get-Status",
        "  if ($s) {",
        "    L ('UPDATE FEHLGESCHLAGEN: es laeuft weiter Version ' + [string]$s.appVersion + ' statt ' + $target + '. Installer-Log: ' + %s)" % q(setup_log),
        "  } elseif (Test-Installer) {",
        "    L 'Installer laeuft nach 240 s noch - kein Sicherheitsnetz, um ihn nicht zu stoeren.'",
        "  } else {",
        "    L 'Log-Server laeuft nicht und kein Installer mehr aktiv - starte Sicherheitsnetz direkt...'",
        "    " + restart,
        "  }",
        "}",
        "Remove-Item -LiteralPath $MyInvocation.MyCommand.Path -Force -ErrorAction SilentlyContinue",
        "",
    ])


# Fortschritt fuers Update-Fenster der Seite (2.5.8): /api/rankyoinker/self-update laeuft bis nach
# Download + Pruefung; die Seite fragt nebenbei /api/rankyoinker/self-update/progress ab.
_upd_prog = {"phase": "idle", "done": 0, "total": 0, "version": None, "at": 0.0, "silent": False}


def self_update_progress():
    p = dict(_upd_prog)
    p["ok"] = True
    return p


def trigger_self_update():
    _upd_prog.update(phase="resolve", done=0, total=0, version=None, at=time.time(), silent=False)
    res = _trigger_self_update()
    if isinstance(res, dict) and not res.get("ok"):
        _upd_prog.update(phase="error", at=time.time())
    if isinstance(res, dict) and not res.get("ok"):
        report_error("self-update", res.get("error") or "unbekannt")
    return res


def _trigger_self_update():
    resolved = _resolve_official_update()
    if not resolved:
        _ulog("Abgebrochen: konnte Versionsinfo nicht von rankyoinker.de laden.")
        return {"ok": False, "error": "Konnte aktuelle Version nicht ermitteln."}
    download_url, expected_sha256, version = resolved
    _ulog(f"Update ausgeloest. version={version!r} downloadUrl={download_url!r} sha256={expected_sha256!r}")
    # 2.7.3-dev1: mit der Windows-Aufgabe "RankYoinker Updater" ohne UAC-Abfrage (die Seite blendet
    # dann den UAC-Hinweis aus; lehnt die Aufgabe ab, faellt das Warteskript auf UAC zurueck)
    silent = _update_task_ready()
    _ulog("Update-Aufgabe vorhanden: %s" % silent)
    _upd_prog.update(phase="download", version=version, at=time.time(), silent=silent)

    tmp_path = os.path.join(DATA_DIR, "rankyoinker-update.exe")

    try:
        req = urllib.request.Request(download_url, headers={"User-Agent": "RankYoinker-Updater"})
        with _urlopen_public(req, timeout=60) as resp, open(tmp_path, "wb") as out:
            try:
                _upd_prog["total"] = int(resp.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                _upd_prog["total"] = 0
            # in Stuecken statt resp.read() auf einmal - so sieht die Seite den Fortschritt
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                _upd_prog["done"] += len(chunk)
        _ulog(f"Download erfolgreich -> {tmp_path}")
    except Exception as e:
        _ulog(f"Download fehlgeschlagen: {type(e).__name__}: {e}")
        return {"ok": False, "error": f"Download fehlgeschlagen: {e}"}

    # --- Pflicht-Integritätsprüfung, bevor irgendetwas ausgeführt wird ---
    _upd_prog.update(phase="verify", at=time.time())
    digest = hashlib.sha256()
    try:
        with open(tmp_path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                digest.update(chunk)
    except Exception as e:
        _ulog(f"Datei konnte nicht geprueft werden: {type(e).__name__}: {e}")
        return {"ok": False, "error": f"Datei konnte nicht geprueft werden: {e}"}

    actual = digest.hexdigest().lower()
    if not hmac.compare_digest(actual, str(expected_sha256).lower()):
        _ulog(f"Hash-Mismatch: erwartet={expected_sha256} tatsaechlich={actual}")
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        return {"ok": False, "error": "Hash stimmt nicht ueberein - Update abgebrochen, nichts wurde ausgefuehrt."}
    # --- Ab hier ist die Datei verifiziert ---
    _ulog("Hash passt, verifiziert.")
    _upd_prog.update(phase="install", at=time.time())

    _kill_all_vry()  # vry.exe blockiert sonst das Ueberschreiben seiner eigenen Datei
    _ulog("_kill_all_vry() aufgerufen.")
    _kill_other_log_servers()  # Ueberbleibsel-Instanzen aus frueheren Sitzungen mit erledigen
    _ulog("_kill_other_log_servers() aufgerufen.")

    # WICHTIG: dieser Python-Prozess selbst hält python310.dll aus {app}
    # offen (er läuft ja gerade daraus). Den Installer einfach sofort zu
    # starten und "kurz danach" (per festem Sleep) hart zu beenden war ein
    # Wettlauf: /VERYSILENT kopiert seine Dateien so schnell wie möglich
    # und erreichte python310.dll oft schon, WAEHREND der alte Prozess sie
    # noch offen hatte - die Kopie scheiterte dann lautlos (SUPPRESSMSGBOXES
    # unterdrückt genau die Meldung, die das gezeigt hätte), das Update
    # sah aus wie "läuft", passierte aber nie richtig.
    #
    # Fix: ein winziges Batch-Skript wartet aktiv (per tasklist-Polling), bis
    # DIESE PID wirklich weg ist, und startet den Installer erst danach.
    my_pid = os.getpid()
    # Protokolliert die Schritte NACH diesem Python-Prozess (der sich ja
    # gleich selbst beendet und darum ab hier nichts mehr sehen kann) -
    # insbesondere den Exit-Code des Installers. Ohne das war "es sieht aus
    # als würde nur der Dienst neu starten, aber nichts installiert sich"
    # nicht nachvollziehbar: Windows zeigt bei einem admin-pflichtigen
    # Installer IMMER eine UAC-Bestätigung (auch bei /VERYSILENT - das
    # unterdrückt nur die Installer-eigene Oberfläche, nicht den
    # UAC-Dialog von Windows selbst) - wird die übersehen/abgelehnt/verpasst
    # das Zeitlimit, installiert sich nichts, obwohl install_all.py über
    # den ALTEN Autostart-Eintrag den Log-Server trotzdem wieder hochbringt.
    log_path = _UPDATE_LOG_PATH  # dasselbe Log wie oben - eine durchgehende Spur
    # WICHTIG (aus einem echten Hänger gelernt): "find" mit der reinen PID
    # als Text kann mit ANDEREN Zahlen in der tasklist-Ausgabe kollidieren
    # (Arbeitsspeicher-Wert, Sitzungsnummer, eine andere PID, ...) - dann
    # denkt die Schleife für immer, der alte Prozess liefe noch, obwohl er
    # längst weg ist. "pythonw.exe" als Suchtext kann mit sowas nicht
    # kollidieren. Zusätzlich zur Sicherheit auf 30 Versuche (~30s) gedeckelt,
    # damit das Skript nie wieder unbegrenzt hängen bleiben kann - notfalls
    # startet der Installer trotzdem und der Dateikonflikt wird sichtbar,
    # statt lautlos ewig zu warten.
    # WICHTIG (aus einem echten Vorfall gelernt): "start /wait" auf einen
    # admin-pflichtigen Installer haengt UNBEGRENZT, wenn die UAC-Abfrage
    # (Benutzerkontensteuerung) nie beantwortet wird, z. B. weil niemand am
    # PC sitzt. Bis dahin war der alte Prozess schon beendet, der neue kam
    # aber nie hoch - das Tool blieb bis zum naechsten Neustart komplett
    # tot. Fix: kein /wait mehr, stattdessen selbst mit Zeitlimit pollen.
    #
    # WICHTIG (aus einem zweiten echten Vorfall gelernt): Ein erster Versuch
    # hat hier per "tasklist /fi IMAGENAME eq rankyoinker-update.exe"
    # gewartet, bis der Installer-PROZESSNAME verschwindet. Weil der
    # Installer erhoeht laufen muss (PrivilegesRequired=admin), startet
    # Inno Setup dafuer aber intern eine ELEVIERTE KOPIE unter einem
    # ANDEREN Namen/Pfad (ein is-XXXXX.tmp-Ordner) und der urspruenglich
    # gestartete "rankyoinker-update.exe"-Prozess beendet sich dabei fast
    # sofort selbst, nachdem er das ausgeloest hat. Die Schleife dachte
    # darum "fertig" nach unter einer Sekunde, WEIT bevor die eigentliche
    # (erhoehte) Installation inkl. install_all.py ueberhaupt fertig war -
    # das Sicherheitsnetz unten griff dadurch praktisch immer sofort,
    # statt install_all.py eine echte Chance zu geben.
    #
    # Fix: statt auf einen Prozessnamen zu warten, direkt auf das Ergebnis
    # warten, das wirklich zaehlt - antwortet /status wieder? Das gibt dem
    # echten Installationsweg (inkl. install_all.py) bis zu ~2 Minuten
    # Zeit, bevor das Sicherheitsnetz unten ueberhaupt in Erwaegung
    # gezogen wird.
    #
    # WICHTIG (dritter Vorfall, 2026-10-13, Live-Analyse der Session "Ladezeit
    # der letzten 5 Matches"): Das Batch-Warteskript bis 2.4.5-dev5 hat NIE
    # gewartet. In "tasklist ... 2^>nul ^| find" innerhalb eines ( )-Blocks
    # machen die ^ Umleitung und Pipe zu Text - tasklist bekam ungueltige
    # Argumente, die Schleife brach nach 20 ms ab. Der Installer startete,
    # waehrend der alte Dienst noch lief; dessen /status beantwortete die
    # Fertig-Pruefung, und ~3 s spaeter startete das Sicherheitsnetz den ALTEN
    # Dienst mitten in die Installation. Lief der Dienst erhoeht (kein UAC),
    # brach der unsichtbare Installer dann lautlos ab ("Datei in Benutzung").
    #
    # Jetzt ein PowerShell-Skript statt Batch:
    #   1. Wait-Process auf die eigene PID (kein Text-Matching mehr),
    #   2. Installer mit /LOG starten (Abbrueche nachvollziehbar),
    #   3. fertig erst, wenn /status die NEUE appVersion meldet,
    #   4. Sicherheitsnetz nur, wenn KEIN Installer mehr laeuft und gar kein
    #      Dienst antwortet - nie waehrend einer laufenden Installation.
    # Der neue Installer raeumt zusaetzlich selbst auf (RankYoinker.iss:
    # altes Warteskript beenden, laufende Dienste vor dem Kopieren stoppen) -
    # das schuetzt auch Updates, die noch vom alten Batch-Skript kommen.
    pythonw_path = os.path.join(BASE, "pythonw.exe")
    script_path = os.path.join(BASE, "vry_log_server.py")
    setup_log = os.path.join(DATA_DIR, "rankyoinker-setup.log")
    waiter_path = os.path.join(DATA_DIR, "rankyoinker-update-wait.ps1")
    use_task = bool(_upd_prog.get("silent"))
    _write_update_pending(version)
    try:
        os.remove(UPDATE_VIA_PATH)
    except OSError:
        pass
    waiter_script = _update_waiter_ps1(my_pid, tmp_path, version, log_path, setup_log,
                                       pythonw_path, script_path, BASE, sha256=actual,
                                       use_task=use_task, state_path=os.path.join(BASE, "setup", "update-state.json"),
                                       via_path=UPDATE_VIA_PATH, uac_why=_update_task_why.get("why") or "")

    try:
        # utf-8-sig: Windows PowerShell 5.1 liest .ps1 ohne BOM als ANSI -
        # Pfade mit z. B. koreanischem Benutzernamen gingen sonst kaputt
        with open(waiter_path, "w", encoding="utf-8-sig") as f:
            f.write(waiter_script)
        _sp_popen(
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-WindowStyle", "Hidden", "-File", waiter_path],
            creationflags=CREATE_NO_WINDOW | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200),
            close_fds=True,
        )
        _ulog(f"Warte-Skript gestartet ({waiter_path}), beende mich selbst gleich.")
    except Exception as e:
        _ulog(f"Warte-Skript/Installer konnte nicht gestartet werden: {type(e).__name__}: {e}")
        return {"ok": False, "error": f"Installer konnte nicht gestartet werden: {e}"}

    # Kurz warten, damit diese HTTP-Antwort noch rausgeht, dann hart beenden -
    # das Batch-Skript oben wartet ab hier auf das wirkliche Prozessende und
    # startet den Installer danach. Der startet die App automatisch neu
    # (siehe RankYoinker.iss).
    def _delayed_exit():
        time.sleep(0.5)
        os._exit(0)

    threading.Thread(target=_delayed_exit, daemon=True).start()
    return {"ok": True, "silent": use_task}

# ---- Auto-Update bei grossem Rueckstand (2.7.7-dev1, Nutzerwunsch) ----
# Wer mindestens AUTO_UPDATE_MIN_BEHIND stabile Versionen hinterher ist, wird ohne Klick aktualisiert:
# - die Liste der stabilen Versionen kommt von rankyoinker.de (/api/version -> stableHistory),
#   dort auch der Notschalter autoUpdate {enabled, minBehind} (fehlt er -> aus)
# - nur ueber die Windows-Aufgabe (ohne UAC, siehe _update_task_ready) - nie ein ueberraschendes UAC-Fenster
# - nie in Agentenauswahl/Match (VALORANT) bzw. Champ Select/Partie (League), erst AUTO_UPDATE_QUIET s danach
# - AUTO_UPDATE_NOTICE s Vorwarnung, das Overlay zeigt einen Countdown mit "Jetzt"
# - Test: POST /api/rankyoinker/auto-update {"action": "simulate", "behind": 6} tut so, als waere man
#   6 Versionen hinterher (nur im Speicher). Gibt es keine neuere Version -> Probelauf ohne Installation.
AUTO_UPDATE_MIN_BEHIND = 5
AUTO_UPDATE_FIRST = 90          # s nach dem Start bis zur ersten Pruefung
AUTO_UPDATE_EVERY = 30 * 60     # s zwischen zwei Pruefungen
AUTO_UPDATE_POLL = 15           # s, solange gewartet/gezaehlt wird
AUTO_UPDATE_NOTICE = 60         # s Vorwarnung
AUTO_UPDATE_QUIET = 120         # s Ruhe nach einem Zustandswechsel im Spiel
_LOL_BUSY_PHASES = ("ReadyCheck", "ChampSelect", "GameStart", "InProgress", "Reconnect", "WaitingForStats")
_auto_upd = {"state": "idle", "behind": 0, "min": AUTO_UPDATE_MIN_BEHIND, "target": None, "why": "", "due": 0.0,
             "checked": 0.0, "sim": 0, "dry": False, "firing": False, "done": None, "enabled": None}
_auto_upd_wake = threading.Event()


def _ver_parse(v):
    m = re.match(r"^([0-9.]+)(?:-dev(\d*))?", str(v or "0").strip())
    if not m:
        return ((0,), float("inf"))
    nums = tuple(int(x) if x.isdigit() else 0 for x in m.group(1).split("."))
    dev = float("inf") if m.group(2) is None else float(int(m.group(2) or 0))
    return nums, dev


def _ver_newer(remote, local):
    """Wie isNewer() im Overlay: Zahlen, dann -devN < stable."""
    (rn, rd), (ln, ld) = _ver_parse(remote), _ver_parse(local)
    n = max(len(rn), len(ln))
    rn, ln = rn + (0,) * (n - len(rn)), ln + (0,) * (n - len(ln))
    if rn != ln:
        return rn > ln
    return rd > ld


def _auto_update_blocker(now):
    """Grund, gerade NICHT zu aktualisieren ("" = jetzt waere ok)."""
    if _upd_prog.get("phase") in ("resolve", "download", "verify", "install") and now - _upd_prog.get("at", 0) < 600:
        return "update-running"
    st = _game.get("state")
    if st in ("PREGAME", "INGAME"):
        return "valorant-" + st.lower()
    if st not in ("offline", "unknown") and now - (_game.get("since") or 0) < AUTO_UPDATE_QUIET:
        return "valorant-settling"
    if _image_running(LOL_GAME_PROC):
        return "lol-game"
    if _image_running("LeagueClientUx.exe"):
        try:
            status, phase = lcu_get("/lol-gameflow/v1/gameflow-phase")
            if status == 200 and str(phase) in _LOL_BUSY_PHASES:
                return "lol-" + str(phase).lower()
        except Exception:
            pass
    return ""


def _auto_update_tick():
    a, now = _auto_upd, time.time()
    if a["state"] in ("idle", "ok", "off", "nouac", "dry-done", "error") and now - a["checked"] < AUTO_UPDATE_EVERY:
        return
    if a["state"] not in ("wait", "notice") or now - a["checked"] >= AUTO_UPDATE_EVERY:
        a["checked"] = now
        channel, j = _fetch_version_info()
        if not j:
            a.update(state="error", why="version-info")
            return
        cfg = j.get("autoUpdate") if isinstance(j.get("autoUpdate"), dict) else {}
        hist = [str(v) for v in (j.get("stableHistory") or []) if isinstance(v, str)][:60]
        a["enabled"] = bool(cfg.get("enabled"))
        try:
            a["min"] = max(3, int(cfg.get("minBehind", AUTO_UPDATE_MIN_BEHIND)))
        except (TypeError, ValueError):
            a["min"] = AUTO_UPDATE_MIN_BEHIND
        behind = sum(1 for v in hist if _ver_newer(v, APP_VERSION))
        a["behind"] = max(behind, a["sim"])
        target = str(j.get("version") or "")
        a["target"] = target if target and _ver_newer(target, APP_VERSION) else None
        a["dry"] = bool(a["sim"]) and not a["target"]
        if a["dry"]:
            a["target"] = target or None
    if not a["enabled"] and not a["sim"]:
        a.update(state="off", why="server")
        return
    if a["behind"] < a["min"]:
        a.update(state="ok", why="")
        return
    if not a["target"]:
        a.update(state="ok", why="no-target")
        return
    why = _auto_update_blocker(now)
    if why:
        if a["state"] != "wait":
            _ulog("Auto-Update wartet (%s), %d Versionen hinterher." % (why, a["behind"]))
        a.update(state="wait", why=why, due=0.0)
        return
    if not a["dry"] and not _update_task_ready():
        if a["state"] != "nouac":
            record_feature("update_auto_nouac")
            _ulog("Auto-Update ausgelassen: keine Update-Aufgabe (wuerde UAC brauchen).")
        a.update(state="nouac", why="no-task")
        return
    if a["state"] != "notice":
        a.update(state="notice", why="", due=now + AUTO_UPDATE_NOTICE)
        _ulog("Auto-Update angekuendigt: %s -> %s in %d s (%d hinterher%s)." % (
            APP_VERSION, a["target"], AUTO_UPDATE_NOTICE, a["behind"], ", Simulation" if a["sim"] else ""))
        return
    if now < a["due"]:
        return
    if a["dry"]:
        record_feature("update_auto_sim")
        _ulog("Auto-Update-Probelauf fertig: haette jetzt auf %s aktualisiert (keine neuere Version)." % a["target"])
        a.update(state="dry-done", why="", sim=0, done={"from": APP_VERSION, "to": a["target"], "at": now,
                                                        "sim": True, "dry": True})
        return
    record_feature("update_auto")
    a.update(state="updating", firing=True)
    _ulog("Auto-Update startet: %s -> %s." % (APP_VERSION, a["target"]))
    res = trigger_self_update()
    if not (isinstance(res, dict) and res.get("ok")):
        a.update(state="error", why=str((res or {}).get("error") or "start")[:80], firing=False)
        report_error("auto-update", a["why"])


def _auto_update_loop():
    time.sleep(AUTO_UPDATE_FIRST)
    while True:
        try:
            _auto_update_tick()
        except Exception as e:
            _auto_upd.update(state="error", why=type(e).__name__)
            report_error("auto-update", e)
        busy = _auto_upd["state"] in ("wait", "notice")
        _auto_upd_wake.wait(AUTO_UPDATE_POLL if busy else AUTO_UPDATE_EVERY)
        _auto_upd_wake.clear()


def auto_update_state():
    a = dict(_auto_upd)
    a.pop("firing", None)
    a.update(ok=True, version=APP_VERSION, left=max(0, int(a["due"] - time.time())) if a["state"] == "notice" else 0)
    return a


def auto_update_action(body):
    act = str((body or {}).get("action") or "")
    if act == "simulate":
        try:
            n = int((body or {}).get("behind", 6))
        except (TypeError, ValueError):
            n = 6
        _auto_upd.update(sim=max(0, min(n, 50)), state="idle", checked=0.0, due=0.0, done=None)
        _ulog("Auto-Update-Simulation: %d Versionen Rueckstand." % _auto_upd["sim"])
    elif act == "stop":
        _auto_upd.update(sim=0, state="idle", checked=0.0, due=0.0)
    elif act == "now" and _auto_upd["state"] == "notice":
        _auto_upd["due"] = time.time()
    elif act == "seen":
        _auto_upd["done"] = None
    else:
        return {"ok": False, "error": "action"}
    _auto_upd_wake.set()
    return auto_update_state()
# ===================================================================================


def _watchdog():
    """Haelt genau eine vry.exe am Leben, solange VALORANT laeuft.

    * VALORANT an/aus    -> vry.exe folgt automatisch (siehe _follow_valorant)
    * mehrere Instanzen  -> ueberzaehlige beenden
    * abgestuerzt        -> Reste sicher wegraeumen und neu starten
    * VALORANT fehlt     -> warten statt starten, Start bleibt vorgemerkt
    """
    while True:
        time.sleep(WATCH_INTERVAL)
        try:
            _follow_valorant()
            with _proc_lock:
                if not _proc["desired"] or _proc["giveup"]:
                    _proc["misses"] = 0
                    # Von aussen gestartet (Verknüpfung, alte Sitzung)? Dann
                    # übernehmen wir die Aufsicht — aber nur solange VALORANT
                    # läuft und nie direkt nach einem bewussten Stopp.
                    if (not _proc["giveup"] and not _proc["desired"]
                            and time.time() - _proc["last_stop"] > 10
                            and valorant_present() and vry_running()):
                        _proc["desired"] = True
                    continue
                # Startbefehl noch unterwegs -> Prozess darf fehlen
                if time.time() - _proc["last_start"] < START_GRACE:
                    continue
                pids = vry_pids()
                if pids:
                    _proc["misses"] = 0
                    _proc["armed"] = False
                    if _proc.get("pid") not in pids and len(pids) == 1:
                        _proc["pid"] = pids[0]
                    _enforce_single(pids)
                    continue

                # ---- ab hier läuft keine vry.exe ----

                # Ohne VALORANT bringt ein Start nichts: vry.exe landet nur in
                # der Retry-Schleife. Und solange die Region fehlt, würde es
                # sich beim Start aufhängen. Also vormerken und warten.
                if not vry_ready():
                    _proc["misses"] = 0
                    if not _proc["armed"]:
                        _proc["armed"] = True
                        _proc["note"] = ("Warte auf VALORANT — RankYoinker startet "
                                         "automatisch, sobald das Spiel laeuft."
                                         if not game_ready() else
                                         "VALORANT startet noch — RankYoinker wartet auf die "
                                         "Region im Spiel-Log.")
                    continue

                # VALORANT ist jetzt da und ein Start war vorgemerkt -> nachholen.
                # Das zählt bewusst NICHT als Absturz-Neustart.
                if _proc["armed"]:
                    _proc["armed"] = False
                    _proc["misses"] = 0
                    res = start_vry(force=True)
                    _proc["note"] = ("VALORANT erkannt — RankYoinker wurde automatisch gestartet."
                                     if res.get("ok")
                                     else "Start fehlgeschlagen: %s"
                                          % res.get("error", "unbekannt"))
                    continue

                # Prozess fehlt — erst beim zweiten Mal glauben (tasklist zickt
                # gelegentlich während des Startens).
                _proc["misses"] += 1
                if _proc["misses"] < 2:
                    continue

                now = time.time()
                if now - _proc["last_restart"] > RESTART_WINDOW:
                    _proc["restarts"] = 0
                if _proc["restarts"] >= MAX_RESTARTS:
                    _proc["giveup"] = True
                    _proc["desired"] = False
                    _proc["note"] = ("RankYoinker ist %d Mal hintereinander abgestuerzt — "
                                     "automatischer Neustart pausiert." % MAX_RESTARTS)
                    continue

                # Sicherstellen, dass wirklich nichts Altes mehr hängt
                _kill_all_vry()
                _proc["restarts"] += 1
                _proc["last_restart"] = now
                _proc["misses"] = 0
                res = start_vry(force=True)
                _proc["note"] = ("RankYoinker war beendet — automatisch neu gestartet "
                                 "(%d/%d)." % (_proc["restarts"], MAX_RESTARTS)) \
                    if res.get("ok") else ("Neustart fehlgeschlagen: %s"
                                           % res.get("error", "unbekannt"))
        except Exception:
            pass


def proc_state():
    """Prozess-Infos fuer die Oberflaeche (Start/Stop-Buttons, Absturz-Hinweis)."""
    # Bewusst vor dem Lock: das sind tasklist-Aufrufe, die soll der Watchdog
    # nicht ausbremsen.
    running = vry_running()
    valorant = valorant_present()
    ready = game_ready()
    with _proc_lock:
        return {
            "running": running,
            "desired": bool(_proc["desired"]),
            "restarts": _proc["restarts"],
            "lastRestart": int(_proc["last_restart"]),
            "note": _proc["note"],
            "giveup": bool(_proc["giveup"]),
            "auto": bool(_proc["auto"]),
            "valorant": valorant,
            "gameReady": ready,
            # vRY läuft nicht, kommt aber von selbst, sobald VALORANT da ist
            "waiting": bool(not running and not _proc["giveup"]
                            and (_proc["armed"] or _proc["auto"])),
        }


# ============================ Riot-Auth + Requests ============================

class RiotError(Exception):
    pass


_auth_lock = threading.Lock()
_auth = {"ts": 0.0, "data": None}


def _unzip(raw, headers):
    """Riot-Antworten kommen mit "Accept-Encoding: gzip" gepackt (Match-Details
    ~40 statt ~420 KB - weniger Datenverkehr neben dem laufenden Spiel)."""
    if raw and headers is not None and (headers.get("Content-Encoding") or "").lower() == "gzip":
        try:
            return gzip.decompress(raw)
        except (OSError, EOFError):
            return raw
    return raw


def _http(url, headers=None, method="GET", body=None, timeout=12, local_unverified=False, info=None):
    """local_unverified=True NUR fuer Riot-APIs auf 127.0.0.1 mit
    selbstsigniertem Zertifikat (Verifikation dort schlicht nicht moeglich):
    die Riot-Client-API (get_auth()/_peek_subject()), die League-Client-API
    (lcu_req()) und die League Live Client Data API auf Port 2999
    (_live_get()). Die beiden League-Aufrufer hatten die Flag beim
    Sicherheitsfix vom 2026-09-28 zunaechst nicht bekommen - dadurch schlug
    JEDER LoL-Endpunkt mit CERTIFICATE_VERIFY_FAILED fehl (behoben
    2026-10-04). Jeder andere Aufruf (valorant-api.com, pd./glz.*.a.pvp.net
    ueber riot_get/riot_post/riot_put, rankyoinker.de) verifiziert das
    Zertifikat normal - frueher liefen ALLE Anfragen ueber denselben
    unverifizierten Kontext (_SSL), was echte Man-in-the-Middle-Angriffe auf
    JEDE Verbindung erlaubt haette, nicht nur auf die lokale (siehe
    Community-Sicherheitsbericht 2026-09-28). Gleiches Certifi-Fallback-Muster
    wie _urlopen_public(): Standard-Systemkontext zuerst, bei einem echten
    TLS-Fehler einmal mit dem mitgelieferten certifi-Bundle erneut versuchen
    (bestimmte eingebettete Python-Distributionen auf Windows finden das
    Systemdepot nicht zuverlaessig) - beides verifiziert weiterhin voll,
    nur die CA-Quelle unterscheidet sich.
    """
    # info (optional, dict): bekommt bei Fehlerantworten "raw" (Anfang des
    # Rohtexts) und "retry_after" - damit riot_get() eine Cloudflare-Sperre
    # (HTML statt JSON) von einem normalen Riot-Rate-Limit unterscheiden kann.
    req = urllib.request.Request(url, method=method,
                                 data=(body.encode("utf-8") if body else None))
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    ctx = _SSL if local_unverified else _tls_ctx_first()
    try:
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
                raw = _unzip(r.read(), r.headers)
                return r.status, (json.loads(raw) if raw else None)
        except urllib.error.URLError as e:
            if (not local_unverified) and ctx is None and _CERTIFI_CTX and isinstance(e.reason, ssl.SSLError):
                try:
                    r = urllib.request.urlopen(req, timeout=timeout, context=_CERTIFI_CTX)
                except urllib.error.HTTPError:
                    # auch 404/429 & Co. heissen: TLS mit certifi ging
                    _TLS_PREFER_CERTIFI["on"] = True
                    raise
                _TLS_PREFER_CERTIFI["on"] = True
                with r:
                    raw = _unzip(r.read(), r.headers)
                    return r.status, (json.loads(raw) if raw else None)
            raise
    except urllib.error.HTTPError as e:
        raw = _unzip(e.read(), e.headers)
        if info is not None:
            info["raw"] = (raw or b"")[:600]
            info["retry_after"] = e.headers.get("Retry-After") if e.headers else None
        try:
            return e.code, json.loads(raw) if raw else None
        except Exception:
            return e.code, None


RE_GLZ = re.compile(r"https://glz-([a-z0-9-]+)\.([a-z0-9]+)\.a\.pvp\.net")
RE_VERSION = re.compile(r"CI server version: (\S+)")


def _read_shooter_log():
    try:
        with open(SHOOTER_LOG, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except Exception:
        return ""


def _client_version(shooter_text=None):
    """Client-Version MUSS zur installierten Version passen, sonst antwortet
    Riot mit 403. valorant-api.com hinkt oft hinterher -> erst das Spiel-Log."""
    text = _read_shooter_log() if shooter_text is None else shooter_text
    hits = RE_VERSION.findall(text or "")
    if hits:
        return hits[-1]
    try:
        _, j = _http("https://valorant-api.com/v1/version")
        return (j or {}).get("data", {}).get("riotClientVersion")
    except Exception:
        return None


def _region_from_logs(shooter_text=None):
    """Region/Shard so ermitteln, wie vry.exe es auch macht: aus ShooterGame.log."""
    text = _read_shooter_log() if shooter_text is None else shooter_text
    hits = RE_GLZ.findall(text or "")
    if hits:
        pod, shard = hits[-1]
        return pod, shard
    return None, None


def _major(version):
    """'release-13.02-shipping-15-5253245' -> '13' (fuer den User-Agent)."""
    m = re.search(r"release-(\d+)", version or "")
    return m.group(1) if m else "13"


def get_auth(force=False):
    """Token + Hosts aus dem lokalen Riot Client. Ergebnis wird kurz gecacht."""
    with _auth_lock:
        if not force and _auth["data"] and time.time() - _auth["ts"] < 240:
            return _auth["data"]

        if not os.path.exists(LOCKFILE):
            raise RiotError("Riot Client laeuft nicht (kein Lockfile gefunden).")
        with open(LOCKFILE, "r", encoding="utf-8", errors="replace") as fh:
            parts = fh.read().strip().split(":")
        if len(parts) < 5:
            raise RiotError("Lockfile unlesbar.")
        local_port, local_pw = parts[2], parts[3]

        basic = base64.b64encode(("riot:" + local_pw).encode()).decode()
        status, ent = _http("https://127.0.0.1:%s/entitlements/v1/token" % local_port,
                            {"Authorization": "Basic " + basic}, local_unverified=True)
        if status != 200 or not ent or not ent.get("accessToken"):
            raise RiotError("Konnte keine Riot-Token holen (Status %s)." % status)

        shooter = _read_shooter_log()          # nur einmal lesen (Datei ist gross)
        pod, shard = _region_from_logs(shooter)
        if not shard:
            raise RiotError("Region nicht ermittelbar — VALORANT einmal gestartet haben.")
        version = _client_version(shooter)

        data = {
            "puuid": ent.get("subject"),
            "shard": shard,
            "pod": pod,
            "version": version,
            "pd": "https://pd.%s.a.pvp.net" % shard,
            "glz": "https://glz-%s.%s.a.pvp.net" % (pod, shard),
            "headers": {
                "Authorization": "Bearer " + ent["accessToken"],
                "X-Riot-Entitlements-JWT": ent.get("token", ""),
                "X-Riot-ClientPlatform": CLIENT_PLATFORM,
                "X-Riot-ClientVersion": version or "",
                # Ohne passenden User-Agent antwortet Cloudflare mit "error code: 1010"
                # (Python-urllib wird geblockt). Gleiche Kennung wie der Spiel-Client.
                "User-Agent": "ShooterGame/%s Windows/10.0.19043.1.256.64bit" % _major(version),
                "Content-Type": "application/json",
                "Accept-Encoding": "gzip",           # siehe _unzip()
            },
        }
        _auth["data"] = data
        _auth["ts"] = time.time()
    note_account(data["puuid"])
    return data


# ---- Bremse fuer pd.*.a.pvp.net ----
# Beim Matchstart fragten vry.exe, die Spielerkarten (letzte 5 Matches), die
# Party-Erkennung und "meistgespielter Agent" denselben Riot-Server parallel ab
# - weit ueber 100 Anfragen in kurzer Zeit. Riot antwortete mit 429, danach
# sperrte Cloudflare die IP kurzzeitig ganz ("Access denied | pd.eu.a.pvp.net
# used Cloudflare to restrict access", Nutzer-Log 2026-10-13). Jedes weitere
# Anklopfen verlaengert so eine Sperre nur. Darum laufen alle pd-Anfragen
# hier durch: mit Mindestabstand (wird nach einem 429 groesser und erholt sich
# langsam wieder) und mit einer echten Pause, solange eine Sperre gilt - in der
# Zeit kommt sofort 429 zurueck, ohne Riot zu fragen.
#
# Seit 2.4.9 GEMEINSAM mit vry.exe (src/requestsV.py, gleiche Logik, gleiche
# Datei): Bis dahin hatte jeder Prozess seine eigene Bremse, zusammen gingen
# beim Matchstart ueber 7 Anfragen/s raus, und waehrend der eine pausierte,
# fragte der andere weiter (Telemetrie 2026-10-14: alle gemeldeten Sperren
# waren Cloudflare, eine Installation 38-mal). Takt, Pause und Sperrzaehler
# liegen jetzt in DATA_DIR/pd-gate.json, geschuetzt durch eine Sperrdatei
# (pd-gate.lock, per O_EXCL angelegt - unter Windows und Linux gleich). Klappt
# das einmal nicht, bremst jeder Prozess wieder fuer sich (wie vor 2.4.9).
# Pause nach einer Cloudflare-Sperre erst 20 s, dann EINE Testanfrage; ist die
# Sperre noch da, 45 s, dann 90 s. 10 Minuten ohne Sperre setzen das zurueck.
PD_MIN_INTERVAL = 0.3          # Grundabstand: hoechstens ~3 Anfragen pro Sekunde, beide Prozesse zusammen
PD_MAX_INTERVAL = 1.5
PD_RATE_PAUSE = 12.0           # Pause nach einem normalen Riot-429
PD_BLOCK_PAUSES = (20.0, 45.0, 90.0)   # nach der 1./2./3. Cloudflare-Sperre in Folge
# kr (2.8.2): Telemetrie 2.8.1 - nach fast jeder ersten Sperre scheiterte auch die Testanfrage nach 20 s
# (zweite Sperre, dann 45 s); die Sperre dort haelt offenbar laenger. 20 s + Testanfrage verlaengert sie nur.
PD_BLOCK_PAUSES_KR = (45.0, 90.0, 120.0)


def _pd_block_pause(shard, strikes):
    seq = PD_BLOCK_PAUSES_KR if shard == "kr" else PD_BLOCK_PAUSES
    return seq[min(strikes, len(seq)) - 1]
PD_STRIKE_RESET = 600.0        # so lange ohne Sperre -> wieder bei 20 s anfangen
PD_PROBE_TIMEOUT = 15.0        # Testanfrage ohne Antwort gilt danach als verloren
PD_GATE_FILE = os.path.join(DATA_DIR, "pd-gate.json")
PD_GATE_LOCKFILE = os.path.join(DATA_DIR, "pd-gate.lock")
# hi_until (seit 2.5.0-dev17): bis wann vry.exe gerade Namen/Raenge laedt - so
# lange halten sich die "Letzte 5"-Abfragen des Dienstes zurueck (_pd_bulk_wait)
PD_HI_HOLD = 3.0
_pd_gate = {"next": 0.0, "interval": PD_MIN_INTERVAL, "blocked_until": 0.0, "reason": "",
            "strikes": 0, "last_block": 0.0, "need_probe": False, "probe_until": 0.0, "hi_until": 0.0,
            # Kontext fuer Sperren-Meldungen (seit 2.5.2, beide Prozesse gleich halten): pd-Anfragen
            # der letzten 60 s je Prozess und die letzte Sperre, die vry.exe ausgeloest hat
            # (vry.exe schickt selbst keine Fehlerberichte - der Dienst meldet sie mit)
            "svc60": 0, "svc60_at": 0.0, "vry60": 0, "vry60_at": 0.0, "vry_blk_at": 0.0, "vry_blk_msg": "",
            # Budget fuer /mmr/v1/... (seit 2.6.7, beide Prozesse gleich halten): Zeitpunkte der letzten
            # Anfragen als Text, gelernte Obergrenze (0 = Standard) und wann sie zuletzt angepasst wurde
            "mmr_ts": "", "mmr_cap": 0, "mmr_cap_at": 0.0}
_pd_gate_lock = threading.Lock()

# ---- Budget fuer /mmr/v1/... (2.6.7) ----
# Telemetrie 2.6.6.1 (2026-11-15/16): 123 Cloudflare-Sperren in 27 h, 115 davon auf kr. Die erste Sperre
# kam dort recht eng bei ~27 Anfragen/60 s auf /mmr/v1/... (Raenge + competitiveupdates, meist 23-34),
# waehrend die Zahl der match-details dabei zwischen 1 und 21 schwankte - das Limit haengt offenbar am
# Pfad, nicht an der Gesamtzahl. Darum zaehlen /mmr/-Anfragen beider Prozesse zusaetzlich in ein
# gleitendes Fenster; ist es voll, wartet die Anfrage. Nach einer Sperre sinkt die Obergrenze unter den
# Stand bei der Sperre (gelernt, in pd-gate.json) und erholt sich langsam wieder.
PD_MMR_WINDOW = 60.0
PD_MMR_CAP = 30                 # je Fenster, beide Prozesse zusammen
# kr 20 -> 15 (2.8.2): Telemetrie 2.8.1 (14.-17.12.) - 18 erste Sperren, alle auf kr, die meisten 4-11 s nach
# Matchbeginn bei genau 20/20 (Verlaeufe der Gegner + Raenge auf einmal), keine einzige unter 10.
PD_MMR_CAP_KR = 15
# Mindestabstand zwischen zwei /mmr/-Anfragen auf kr (2.8.2): die Sperren kamen in einem Schwall von
# ~2-3 Anfragen/s. Mit Abstand verteilt sich derselbe Schwall auf mehr als 15 s.
PD_MMR_GAP_KR = 1.0
PD_MMR_CAP_MIN = 12
PD_MMR_RESERVE = 5              # bleibt Raengen vorbehalten - Verlaeufe ("Letzte 5", Party) warten frueher
PD_MMR_RELAX = 1800.0           # so lange ohne Sperre -> Obergrenze wieder um 1 hoch
PD_MMR_WAIT = 20.0              # so lange wartet eine Rang-Anfrage hoechstens auf Budget
PD_MMR_WAIT_PATIENT = 35.0      # und so lange "Letzte 5"/Party
PD_MMR_RACE_WAIT = 3.0          # in _pd_acquire selbst nur noch so lange (mehrere wollten den letzten Platz)
_PD_SHARD_RE = re.compile(r"//pd\.([a-z0-9]+)\.")


def _pd_shard(url):
    m = _PD_SHARD_RE.search(str(url or ""))
    return m.group(1) if m else ""


def _pd_is_mmr(path):
    return "/mmr/v1/" in str(path or "")


def _pd_mmr_times(g, now):
    out = []
    for part in str(g.get("mmr_ts") or "").split(","):
        try:
            t = float(part)
        except ValueError:
            continue
        # auch knapp in der Zukunft: reservierte Plaetze (Takt) und die Rundung beim Speichern
        if -PD_MMR_WINDOW < now - t < PD_MMR_WINDOW:
            out.append(t)
    out.sort()
    return out


def _pd_mmr_cap(g, shard):
    base = PD_MMR_CAP_KR if shard == "kr" else PD_MMR_CAP
    try:
        cap = int(g.get("mmr_cap") or 0)
    except (TypeError, ValueError):
        cap = 0
    return max(PD_MMR_CAP_MIN, min(cap, base)) if cap > 0 else base


def _pd_mmr_note(g, times, at):
    g["mmr_ts"] = ",".join("%.2f" % t for t in sorted(times + [at])[-60:])


def _pd_mmr_slot(g, times, now, shard):
    """Naechster Platz fuer eine /mmr/-Anfrage (kr: mit Mindestabstand zur letzten, auch reservierten).
    Liegt er spaeter als der allgemeine Takt, ruecken andere pd-Anfragen solange vor (g["next"] bleibt)."""
    base = max(now, g["next"])
    slot = base
    if shard == "kr" and times:
        slot = max(slot, times[-1] + PD_MMR_GAP_KR)
    if slot <= base:
        g["next"] = slot + g["interval"]
    return slot


def _pd_mmr_recent(g, now, secs=10.0):
    """/mmr/-Anfragen der letzten secs Sekunden (fuer die Sperren-Meldung)."""
    return sum(1 for t in _pd_mmr_times(g, now) if now - secs <= t <= now + 0.5)


def _pd_mmr_learn(g, now, shard):
    """Cloudflare-Sperre: Obergrenze unter den Stand bei der Sperre legen."""
    n = len(_pd_mmr_times(g, now))
    if n >= PD_MMR_CAP_MIN:
        g["mmr_cap"] = max(PD_MMR_CAP_MIN, min(_pd_mmr_cap(g, shard), n) - 3)
        g["mmr_cap_at"] = now
    return n


def _pd_mmr_relax(g, now, shard):
    if (g.get("mmr_cap") and now - float(g.get("mmr_cap_at") or 0) > PD_MMR_RELAX
            and now - float(g.get("last_block") or 0) > PD_MMR_RELAX):
        cap = int(g["mmr_cap"]) + 1
        g["mmr_cap"] = 0 if cap >= (PD_MMR_CAP_KR if shard == "kr" else PD_MMR_CAP) else cap
        g["mmr_cap_at"] = now


_pd_shared_off = {"until": 0.0}


def _pd_file_lock():
    # Liess sich die Sperrdatei zuletzt gar nicht bekommen (z. B. haelt ein
    # Virenscanner sie fest), nicht jede Anfrage erneut 1 s warten lassen.
    if time.time() < _pd_shared_off["until"]:
        return False
    deadline = time.time() + 1.0
    while True:
        try:
            os.close(os.open(PD_GATE_LOCKFILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            return True
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(PD_GATE_LOCKFILE) > 3.0:
                    os.remove(PD_GATE_LOCKFILE)   # Halter ist abgestuerzt
                    continue
            except OSError:
                pass
            if time.time() > deadline:
                _pd_shared_off["until"] = time.time() + 30.0
                return False
            time.sleep(0.003)
        except OSError:
            return False


class _PdState:
    """with _PdState() as g: gemeinsamer Zustand beider Prozesse, wird beim Verlassen gespeichert."""

    def __enter__(self):
        _pd_gate_lock.acquire()
        self.shared = _pd_file_lock()
        if self.shared:
            try:
                with open(PD_GATE_FILE, encoding="utf-8") as f:
                    data = json.load(f)
                for k, v in (data.items() if isinstance(data, dict) else ()):
                    if k in _pd_gate and isinstance(v, (int, float, str)):
                        _pd_gate[k] = v
            except (OSError, ValueError):
                pass
        return _pd_gate

    def __exit__(self, exc_type, exc, tb):
        try:
            if self.shared:
                if exc_type is None:
                    try:
                        with open(PD_GATE_FILE, "w", encoding="utf-8") as f:
                            json.dump(_pd_gate, f)
                    except OSError:
                        pass
                try:
                    os.remove(PD_GATE_LOCKFILE)
                except OSError:
                    pass
        finally:
            _pd_gate_lock.release()
        return False


def _pd_mmr_prewait(shard, patient):
    """Vor einer /mmr/-Anfrage: warten, bis im Budget Platz ist (nur nachsehen, nichts belegen).
    Laeuft, BEVOR die Anfrage als wartend zaehlt (_pd_high/_pd_low): sonst hielte eine Anfrage, die
    bis zu einer Minute auf Budget wartet, alle niedrigeren Stufen auf - auch match-details, die gar
    kein Budget brauchen (im Test dauerten die Karten dadurch Minuten). False = keine Zeit mehr."""
    deadline = time.time() + (PD_MMR_WAIT_PATIENT if patient else PD_MMR_WAIT)
    while True:
        g = _pd_gate_read()
        now = time.time()
        if now < g["blocked_until"]:
            return True                         # Riot-Pause: das meldet _pd_acquire sofort selbst
        times = _pd_mmr_times(g, now)
        cap = _pd_mmr_cap(g, shard) - (PD_MMR_RESERVE if patient else 0)
        if len(times) < cap:
            return True
        if now >= deadline:
            _tl.budget_denied = True
            return False
        with _pd_count_lock:
            _pd_budget_wait["n"] += 1
        try:
            time.sleep(max(0.1, min(1.0, times[len(times) - cap] + PD_MMR_WINDOW - now)))
        finally:
            with _pd_count_lock:
                _pd_budget_wait["n"] -= 1


def _pd_acquire(mmr=False, shard="", patient=False):
    """Wartet auf den naechsten freien Platz. False = gerade gesperrt (oder kein /mmr/-Budget in
    vertretbarer Zeit), nicht anfragen; "probe" = die eine Testanfrage nach einer Pause; sonst True.
    mmr=True: die Anfrage geht an /mmr/v1/... und zaehlt ins Budget (patient = "Letzte 5"/Party).
    Das lange Warten auf Budget passiert vorher in _pd_mmr_prewait - hier nur noch kurz, falls
    mehrere Anfragen gleichzeitig den letzten Platz wollten."""
    slot, waited = None, 0.0
    budget_deadline = time.time() + PD_MMR_RACE_WAIT
    while True:
        budget_wait = 0.0
        with _PdState() as g:
            now = time.time()
            if now < g["blocked_until"]:
                return False                    # auch wenn die Sperre waehrend des Wartens kam
            if now < g["probe_until"]:
                pass                            # Testanfrage laeuft gerade - kurz abwarten
            elif g["need_probe"]:
                g["need_probe"] = False
                g["probe_until"] = now + PD_PROBE_TIMEOUT
                g["next"] = max(g["next"], now + g["interval"])
                if mmr:
                    _pd_mmr_note(g, _pd_mmr_times(g, now), now)
                return "probe"
            elif slot is not None and slot <= now:
                return True
            elif slot is None:
                times = _pd_mmr_times(g, now) if mmr else None
                cap = (_pd_mmr_cap(g, shard) - (PD_MMR_RESERVE if patient else 0)) if mmr else 0
                if mmr and len(times) >= cap:
                    if now >= budget_deadline:
                        _tl.budget_denied = True
                        return False
                    budget_wait = max(0.1, min(1.0, times[len(times) - cap] + PD_MMR_WINDOW - now))
                else:
                    if mmr:
                        slot = _pd_mmr_slot(g, times, now, shard)
                        _pd_mmr_note(g, times, slot)
                    else:
                        slot = max(now, g["next"])
                        g["next"] = slot + g["interval"]
                    if slot <= now:
                        return True             # Platz ist sofort frei
        if budget_wait:
            time.sleep(budget_wait)
            continue
        if slot is None or time.time() >= slot:
            if waited >= 5.0:
                return False
            time.sleep(0.2)
            waited += 0.2
        else:
            time.sleep(max(0.0, slot - time.time()))


def _is_cloudflare_block(info):
    raw = (info or {}).get("raw") or b""
    low = raw.lower()
    # "error code: 1015" ist Cloudflares Ratenlimit - Klartext, kein HTML. Bis
    # 2026-10-13 galt es als normales 429: 12 s Pause, dann wieder anklopfen,
    # waehrend die Sperre noch lief (beim Matchstart im vry-Log gesehen).
    return (b"cloudflare" in low or b"access denied" in low or b"<html" in low
            or b"error code:" in low)


# ---- Kontext fuer Sperren-Meldungen (2.5.2) ----
# Live 2026-10-16: Sperren fast nur bei koreanischen Installationen, teils mit 9-10
# Riot-Accounts (PC-Bang mit geteilter IP?). Die Meldung allein sagte nicht, wann und
# bei welcher Last - jetzt mit Spielphase, Region und Anfragen der letzten 60 s.
PD_CTX_WINDOW = 60.0
_pd_recent = collections.deque()           # (Zeitpunkt, Art) der eigenen pd-Anfragen
_pd_recent_lock = threading.Lock()
_game_hist = collections.deque(maxlen=12)  # (seit, Zustand) - fuer "PREGAME seit 12 s"
_vry_blk_seen = {"at": time.time()}        # Sperren von vry.exe vor dem Start nicht nachmelden


def _pd_recent_note(kind, now):
    with _pd_recent_lock:
        _pd_recent.append((now, kind or "other"))
        while _pd_recent and now - _pd_recent[0][0] > PD_CTX_WINDOW:
            _pd_recent.popleft()
        return len(_pd_recent)


def _pd_recent_kinds(t):
    """Eigene pd-Anfragen der 60 s vor t, je Art."""
    with _pd_recent_lock:
        return collections.Counter(k for ts, k in _pd_recent if t - PD_CTX_WINDOW <= ts <= t + 0.5)


def _kinds_txt(c):
    return ", ".join("%s %d" % (k, n) for k, n in c.most_common(5))


def _state_at(t):
    state, since = None, 0.0
    for ts, st in list(_game_hist):
        if ts <= t:
            state, since = st, ts
    return (state or _game.get("state") or "?"), (int(t - since) if since else None)


def _pd_block_context(t, kind, own_label, own_kinds, other_label, other_n):
    state, secs = _state_at(t)
    shard = ((_auth.get("data") or {}).get("shard")) or "?"
    own_n = sum(own_kinds.values())
    parts = ["%s%s" % (state, " seit %d s" % secs if secs is not None else ""), shard]
    if kind:
        parts.append("bei %s" % kind)
    parts.append("60 s: %s %d%s, %s %d" % (own_label, own_n, " (%s)" % _kinds_txt(own_kinds) if own_n else "",
                                          other_label, other_n))
    return " | " + " | ".join(parts)


def _pd_vry_blocks_tick():
    """Sperre, die vry.exe ausgeloest hat (steht in pd-gate.json), als Fehler mitmelden."""
    g = _pd_gate_read()
    at = float(g.get("vry_blk_at") or 0)
    if at <= _vry_blk_seen["at"]:
        return
    _vry_blk_seen["at"] = at
    try:
        d = json.loads(g.get("vry_blk_msg") or "{}")
    except ValueError:
        d = {}
    kinds = collections.Counter({str(k)[:12]: int(v) for k, v in (d.get("kinds") or {}).items() if isinstance(v, int)})
    msg = "vry.exe: Cloudflare-Sperre auf pd (Status %s) - %ss Pause (%s. in Folge)" % (
        d.get("st", "?"), d.get("p", "?"), d.get("k", "?"))
    mmr_txt = " | mmr %s/%s" % (d.get("mm"), d.get("mc")) if isinstance(d.get("mm"), int) else ""
    if mmr_txt and isinstance(d.get("m10"), int):
        mmr_txt += ", 10 s: %d" % d["m10"]
    report_error("riot-ratelimit", msg + _pd_block_context(at, str(d.get("ep") or "")[:12], "vry.exe", kinds,
                                                           "Dienst", sum(_pd_recent_kinds(at).values())) + mmr_txt)


def _pd_feedback(status, info, probe=False):
    """Ergebnis einer pd-Anfrage zurueckmelden: Sperre setzen bzw. Tempo anpassen."""
    blocked_msg, mmr_txt = None, ""
    kind = (info or {}).get("kind")
    shard = (info or {}).get("shard") or ""
    n60 = _pd_recent_note(kind, time.time())
    with _PdState() as g:
        now = time.time()
        g["svc60"], g["svc60_at"] = n60, now
        vry_n = int(g.get("vry60") or 0) if now - float(g.get("vry60_at") or 0) <= PD_CTX_WINDOW else 0
        if probe:
            g["probe_until"] = 0.0
        if status in (403, 429) and _is_cloudflare_block(info):
            # Mehrere gleichzeitig laufende Anfragen melden dieselbe Sperre -
            # nur die erste (bzw. die Testanfrage danach) zaehlt.
            if now >= g["blocked_until"]:
                strikes = g["strikes"] + 1 if now - g["last_block"] < PD_STRIKE_RESET else 1
                pause = _pd_block_pause(shard, strikes)
                mmr_cap = _pd_mmr_cap(g, shard)
                mmr_10 = _pd_mmr_recent(g, now)
                mmr_n = _pd_mmr_learn(g, now, shard)
                g.update(strikes=strikes, last_block=now, blocked_until=now + pause,
                         need_probe=True, interval=PD_MAX_INTERVAL, reason="cloudflare")
                blocked_msg = "Cloudflare-Sperre auf pd (Status %s) - %ds Pause (%d. in Folge)" % (status, pause, strikes)
                mmr_txt = " | mmr %d/%d, 10 s: %d" % (mmr_n, mmr_cap, mmr_10)
        elif status == 429:
            try:
                wait = float((info or {}).get("retry_after") or 0)
            except (TypeError, ValueError):
                wait = 0
            g["blocked_until"] = max(g["blocked_until"], now + max(PD_RATE_PAUSE, min(wait, 120)))
            g["interval"] = min(PD_MAX_INTERVAL, g["interval"] * 1.6)
            g["reason"] = "ratelimit"
            if probe:
                g["need_probe"] = True
        elif status and status < 400:
            # langsam wieder schneller werden
            g["interval"] = max(PD_MIN_INTERVAL, g["interval"] * 0.97)
            _pd_mmr_relax(g, now, shard)
            if probe:
                # Diese Pause hat gereicht: die naechste Sperre faengt wieder bei ihr an
                g["strikes"] = max(0, g["strikes"] - 1)
        elif probe:
            g["need_probe"] = True              # Testanfrage ohne verwertbare Antwort -> naechste testet
    if blocked_msg:
        report_error("riot-ratelimit", blocked_msg + _pd_block_context(now, kind, "Dienst", _pd_recent_kinds(now),
                                                                       "vry.exe", vry_n) + mmr_txt)


def _pd_gate_read():
    """Gemeinsamer Stand ohne Sperrdatei (nur lesen)."""
    g = _pd_gate
    try:
        with open(PD_GATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            g = dict(_pd_gate, **{k: v for k, v in data.items() if k in _pd_gate})
    except (OSError, ValueError):
        pass
    return g


def pd_gate_state(g=None):
    """Fuer die Oberflaeche: laeuft gerade eine Riot-Pause, und warum? Liest den
    gemeinsamen Stand, zeigt also auch eine Pause, die vry.exe ausgeloest hat."""
    g = g or _pd_gate_read()
    left = g["blocked_until"] - time.time()
    return {"paused": left > 0, "seconds": max(0, int(left + 0.5)), "reason": g["reason"] if left > 0 else ""}


# Vorrang innerhalb des Dienstes (2.4.9): Die Party-Erkennung braucht beim
# Matchstart viele pd-Anfragen und lief bisher gleichberechtigt neben den
# Kacheln "Letzte 5" - beide wurden dadurch spaet fertig. Jetzt warten ihre
# Anfragen (markiert per _low_priority, eigener Pool), solange Kachel- und
# andere Abfragen anstehen, hoechstens PD_LOW_MAX_WAIT.
PD_LOW_MAX_WAIT = 25.0
PD_LOW_HI_MAX_WAIT = 8.0                # so lange hoechstens auf vry.exe (hi_until)
# Seit 2.5.0-dev17 eine dritte, unterste Stufe: "Letzte 5" (Kacheln, meistgespielter
# Agent; markiert per _bulk_priority). Live 2026-10-15: 49 von 62 pd-Anfragen eines
# Matches waren Letzte 5, die Cloudflare-Sperre kam mitten darin, und vry.exe wartete
# danach 27 s auf die Namen. Nutzerwunsch: Letzte 5 ganz zuletzt. Sie warten jetzt,
# solange Namen/Raenge (auch aus vry.exe, siehe hi_until) oder die Party-Erkennung
# anstehen, gehen hoechstens alle PD_BULK_INTERVAL raus und pausieren nach einer
# Sperre ab deren Beginn PD_BULK_AFTER_BLOCK - die Grunddaten fragen als Erste wieder.
PD_BULK_INTERVAL = 1.2
PD_BULK_AFTER_BLOCK = 90.0
PD_BULK_MAX_WAIT = 45.0
_tl = threading.local()
_pd_high = {"n": 0}
_pd_low = {"n": 0}                      # Party-Erkennung: wartend oder laufend
# Party-Erkennung insgesamt (seit 2.5.0-dev18): _pd_low zaehlt nur gerade laufende
# Anfragen - zwischen ihren Schritten (Historie -> Match-Details) und vor der ersten
# rutschten sonst "Letzte 5" dazwischen
_pd_party = {"n": 0}
_pd_budget_wait = {"n": 0}              # Anfragen, die gerade auf /mmr/-Budget warten (_pd_mmr_prewait)
_pd_bulk = {"next": 0.0}
_pd_bulk_lock = threading.Lock()
_pd_counts = collections.Counter()      # pd-Anfragen im laufenden Match, je Art (fuer /api/gamestate)
_pd_count_lock = threading.Lock()


def _low_priority(fn):
    def wrapper(*a, **k):
        _tl.low = True
        try:
            return fn(*a, **k)
        finally:
            _tl.low = False
    return wrapper


def _bulk_priority(fn):
    def wrapper(*a, **k):
        prev = getattr(_tl, "bulk", False)
        _tl.bulk = True
        try:
            return fn(*a, **k)
        finally:
            _tl.bulk = prev
    return wrapper


def _pd_bulk_paused(g=None):
    """Riot-Pause oder kurz danach: "Letzte 5" fragen dann noch nicht wieder."""
    g = g or _pd_gate_read()
    now = time.time()
    return now < g["blocked_until"] or (g["last_block"] > 0 and now - g["last_block"] < PD_BULK_AFTER_BLOCK)


def _pd_bulk_wait():
    """Platz fuer eine "Letzte 5"-Anfrage. False = wegen einer Riot-Sperre (noch)
    nicht - der Aufrufer zeigt dann "Riot-Pause" und versucht es spaeter erneut."""
    deadline = time.time() + PD_BULK_MAX_WAIT
    while True:
        g = _pd_gate_read()
        now = time.time()
        paused = _pd_bulk_paused(g)
        urgent = any(sl.get("urgent") for sl in (getattr(_tl, "slots", None) or ()))
        # Party-Erkennung, die gerade nur auf /mmr/-Budget wartet (2.6.7), haelt "Letzte 5" nicht auf
        party = _pd_party["n"] > 0 and _pd_budget_wait["n"] == 0
        busy = paused or (not urgent and (_pd_high["n"] > 0 or _pd_low["n"] > 0 or party
                                          or now < g.get("hi_until", 0)))
        if paused and now >= deadline:
            return False
        if not busy or now >= deadline:     # wichtige Abfragen ohne Ende: im Bulk-Takt trotzdem weiter
            with _pd_bulk_lock:
                if now >= _pd_bulk["next"]:
                    _pd_bulk["next"] = now + PD_BULK_INTERVAL
                    return True
        time.sleep(0.2)


def _pd_kind(path):
    if "/match-details/" in path:
        return "details"
    if "/competitiveupdates" in path or "/match-history/" in path:
        return "history"
    if path.startswith("/mmr/"):
        return "mmr"
    if "/name-service/" in path:
        return "names"
    return "other"


def _riot_send(base_key, auth, path, method="GET", body=None):
    if base_key != "pd":
        return _http(auth[base_key] + path, auth["headers"], method=method, body=body)
    low = getattr(_tl, "low", False)
    bulk = getattr(_tl, "bulk", False) and not low
    mmr, shard = _pd_is_mmr(path), _pd_shard(auth[base_key])
    if bulk:
        if not _pd_bulk_wait():
            _tl.bulk_denied = True
            return 429, None
    if mmr and not _pd_mmr_prewait(shard, bulk or low):
        return 429, None
    if bulk:
        pass
    elif low:
        with _pd_count_lock:
            _pd_low["n"] += 1
        # seit dev18 auch auf vry.exe (hi_until): Namen/Raenge in dessen Tabelle zuerst
        now = time.time()
        deadline, hi_deadline = now + PD_LOW_MAX_WAIT, now + PD_LOW_HI_MAX_WAIT
        while time.time() < deadline and (
                _pd_high["n"] > 0
                or (time.time() < hi_deadline and time.time() < _pd_gate_read().get("hi_until", 0))):
            time.sleep(0.15)
    else:
        with _pd_count_lock:
            _pd_high["n"] += 1
    try:
        ticket = _pd_acquire(mmr=mmr, shard=shard, patient=bulk or low)
        if not ticket:
            return 429, None
        info = {"kind": _pd_kind(path), "shard": shard}
        try:
            status, j = _http(auth[base_key] + path, auth["headers"], method=method, body=body, info=info)
        except Exception:
            _pd_feedback(None, info, probe=(ticket == "probe"))
            raise
        _pd_feedback(status, info, probe=(ticket == "probe"))
        with _pd_count_lock:
            _pd_counts[_pd_kind(path)] += 1
        return status, j
    finally:
        if low:
            with _pd_count_lock:
                _pd_low["n"] -= 1
        elif not bulk:
            with _pd_count_lock:
                _pd_high["n"] -= 1


def riot_get(base_key, path):
    auth = get_auth()
    status, j = _riot_send(base_key, auth, path)
    if status in (400, 401, 403) and not (base_key == "pd" and time.time() < _pd_gate["blocked_until"]):
        auth = get_auth(force=True)          # Token abgelaufen -> einmal erneuern
        status, j = _riot_send(base_key, auth, path)
    if status == 429 and base_key != "pd":
        # glz: kurz warten und bis zu zweimal neu versuchen. pd wartet nicht
        # hier, sondern ueber die gemeinsame Sperre in _pd_feedback() - sonst
        # wuerden mehrere Threads gleichzeitig weiter anklopfen.
        for wait in (2, 4):
            time.sleep(wait)
            status, j = _riot_send(base_key, auth, path)
            if status != 429:
                break
    return status, j


def riot_post(base_key, path, body="{}"):
    return _riot_write("POST", base_key, path, body)


def riot_put(base_key, path, body="{}"):
    return _riot_write("PUT", base_key, path, body)


def _riot_write(method, base_key, path, body):
    auth = get_auth()
    status, j = _riot_send(base_key, auth, path, method=method, body=body)
    if status in (400, 401, 403):
        auth = get_auth(force=True)
        status, j = _riot_send(base_key, auth, path, method=method, body=body)
    return status, j


AGENT_ITEM_TYPE = "01bb38e1-da47-4e6a-9b3d-945fe4655707"
ITEM_TYPES = {
    "skins": "e7c63390-eda7-46e0-bb7a-a6abdacd2433",    # liefert Skin-LEVEL-IDs
    "chromas": "3ad1b2b2-acdb-4524-852f-954a76ddae0a",  # Farbvarianten
    "buddies": "dd3bf334-87f3-40bd-b043-682a57a8dc3a",
    "sprays": "d5f120f8-ff8c-4aac-92ea-f2b5acbe9475",
    "cards": "3f296c07-64c3-494c-923b-fe692a4fa1bd",
    "titles": "de7caa6b-adf7-4588-bbd1-143831e786c6",
    "flex": "03a572de-4234-31ed-d344-ababa488f981",       # Flex-Items (2.9.0-dev13, fuers Spray-Rad)
}
# ---- Je Account gemerkt: Besitz, Shop, Loadout, Agenten (2.5.4) ----
# Skins- und Shop-Reiter luden erst beim Anklicken. Lag gerade eine Riot-Sperre an,
# kam eine Fehlermeldung - beim Besitz sogar ok mit leeren Listen, die Seite und
# Dienst dann 10 Minuten als "besitzt nichts" behielten. Und die Zwischenspeicher
# galten nicht je Account. Jetzt: _account_warmup() holt alles im Hintergrund,
# sobald ein Account erkannt ist, der Stand liegt je Account in
# DATA_DIR/account-cache.json (gilt auch nach einem Neustart), und schlaegt eine
# Abfrage fehl, kommt der letzte Stand (stale) statt eines Fehlers.
ACCOUNT_CACHE_FILE = os.path.join(DATA_DIR, "account-cache.json")
ACCOUNT_CACHE_MAX = 20          # so viele Accounts merken (bis 2.5.6: 6)
ENT_TTL = 600                   # Besitz: so lange ohne neue Abfrage
WARM_ENT_MAX_AGE = 1800         # Vorladen: Besitz nur holen, wenn aelter
_acct = {"data": None}
_acct_lock = threading.Lock()


def _acct_data():
    if _acct["data"] is None:
        _acct["data"] = _load_json(ACCOUNT_CACHE_FILE)
    return _acct["data"]


def acct_cached(puuid, kind):
    """(Zeitpunkt, Daten) des gemerkten Stands eines Accounts, sonst (0, None)."""
    with _acct_lock:
        e = (_acct_data().get(puuid) or {}).get(kind)
    if isinstance(e, list) and len(e) == 2 and isinstance(e[1], dict):
        return e[0], e[1]
    return 0.0, None


def acct_store(puuid, kind, data):
    with _acct_lock:
        d = _acct_data()
        entry = d.get(puuid) if isinstance(d.get(puuid), dict) else {}
        entry[kind] = [time.time(), data]
        entry["seen"] = time.time()
        d[puuid] = entry
        for old in sorted(d, key=lambda k: (d[k] or {}).get("seen", 0) if isinstance(d[k], dict) else 0)[
                :max(0, len(d) - ACCOUNT_CACHE_MAX)]:
            d.pop(old, None)
        try:
            _save_json(ACCOUNT_CACHE_FILE, d)
        except Exception:
            pass


def entitlements(force=False):
    """Was der Account besitzt — Grundlage fuer die Skin-Auswahl und "schon gekauft"."""
    puuid = get_auth()["puuid"]
    ts, old = acct_cached(puuid, "ent")
    # Fehlt ein Schluessel (neuer Typ wie "flex" in 2.9.0-dev13, Cache von davor), neu holen
    if old and not force and time.time() - ts < ENT_TTL and all(k in old for k in ITEM_TYPES):
        return old
    out, status, partial = {}, 200, False
    for key, type_id in ITEM_TYPES.items():
        st, j = riot_get("pd", "/store/v1/entitlements/%s/%s" % (puuid, type_id))
        if st == 200 and isinstance(j, dict):
            out[key] = [e.get("ItemID") for e in (j.get("Entitlements") or []) if e.get("ItemID")]
        elif key == "skins":
            status = st                  # ohne Skins taugt der Rest nichts
            break
        else:
            if not (old or {}).get(key):
                partial = True           # z. B. Chromas per 429 abgewiesen und kein alter Stand
            out[key] = (old or {}).get(key) or []
    if status == 200:
        out["ok"] = True
        if partial:
            # Nicht als frischen Stand merken (bis 2.5.7: 10 Min. "besitzt keine Chromas/Buddies",
            # und das Vorladen galt als fertig) - der naechste Aufruf fragt erneut
            return dict(out, stale=True)
        acct_store(puuid, "ent", out)
        return out
    if old:
        return dict(old, stale=True)
    return {"ok": False, "error": "Besitz nicht lesbar (Status %s)." % status}


def owned_agents_state():
    """Freigeschaltete Agenten MIT Herkunft fuer /api/agents/owned.
    Bis 2.7.0-dev3 kam bei einem Fehlschlag ohne gemerkten Stand ok mit leerer Liste -
    das Overlay las "leer" als "unbekannt, alles frei", und nach einem Kontowechsel
    (pd gerade mit dem Vorladen des neuen Kontos beschaeftigt) wirkten so alle Agenten
    freigeschaltet: hovern ging, sperren nicht. Jetzt: unbekannt = ok False (Overlay
    fragt erneut), und gehoert die Antwort nicht mehr zum eingeloggten Konto, ebenso."""
    puuid = get_auth()["puuid"]
    status, j = riot_get("pd", "/store/v1/entitlements/%s/%s" % (puuid, AGENT_ITEM_TYPE))
    if get_auth()["puuid"] != puuid:
        return {"ok": False, "error": "account-switch", "puuid": get_auth()["puuid"]}
    if status == 200 and isinstance(j, dict):
        ids = [e.get("ItemID") for e in (j.get("Entitlements") or []) if e.get("ItemID")]
        acct_store(puuid, "agents", {"ids": ids})
        return {"ok": True, "agents": ids, "puuid": puuid}
    old = acct_cached(puuid, "agents")[1]
    if old and isinstance(old.get("ids"), list):
        return {"ok": True, "agents": old["ids"], "puuid": puuid, "stale": True}
    return {"ok": False, "error": "Agenten nicht lesbar (Status %s)." % status, "puuid": puuid}


def owned_agents():
    """UUIDs der freigeschalteten Agenten (Zufalls-Instalock, Vorladen).
    Immer frisch (ein gerade freigeschalteter Agent soll sofort waehlbar sein),
    bei einem Fehlschlag der letzte bekannte Stand, sonst leer (= nur Grund-Agenten)."""
    st = owned_agents_state()
    return (st.get("agents") or []) if st.get("ok") else []


# Namen aendern sich waehrend einer Sitzung praktisch nie. Bis 2.4.9-dev2 fragte
# names_for() bei JEDEM Aufruf Riot (pd) - /api/pregame tat das jede Sekunde,
# sogar zweimal (Verbuendete und Gegner). Jede dieser Abfragen musste sich in
# die gemeinsame pd-Warteschlange stellen; zu Beginn der Agentenauswahl, wenn
# gerade alle Spielerdaten laden, dauerte /api/pregame so mehrere Sekunden, die
# Seite hatte alle Browser-Verbindungen belegt, und Hovern/Sperren wartete mit
# (Nutzer-Rueckmeldung beim Live-Test 2026-10-14).
NAME_TTL = 3600
# Verborgene Namen (Streamer-Modus, "Hide my name") liefert Riot ohne GameName.
# Bis 2.4.9-dev4 kamen sie nie in den Cache und wurden bei JEDEM Poll erneut
# abgefragt (Live-Test: 64 statt 2 Namens-Anfragen in einer Agentenauswahl).
# Jetzt gemerkt, nur kuerzer; "" = Riot kennt die puuid nicht (kein Eintrag).
NAME_TTL_HIDDEN = 600
_name_cache = {}            # puuid -> (Zeitpunkt, "Name#Tag" bzw. "")
_bg_pending = set()         # ("names"|"mmr", puuid) - laeuft schon im Hintergrund
_bg_pending_lock = threading.Lock()


def _name_hidden(name):
    return not name or name.startswith("#") or name.startswith("None#")


def _names_cached(ids, now):
    out, missing = {}, []
    with _cache_lock:
        for p in ids:
            hit = _name_cache.get(p)
            if hit and now - hit[0] < (NAME_TTL_HIDDEN if _name_hidden(hit[1]) else NAME_TTL):
                if hit[1]:
                    out[p] = hit[1]
            else:
                missing.append(p)
    return out, missing


def names_for(puuids, retry_unknown=False):
    """puuid -> 'Name#Tag' (eine Anfrage fuer alle noch unbekannten).

    retry_unknown: auch gemerkte leere/verborgene Namen neu fragen (Match-Analyse,
    einmal pro Match) - sonst sperrte so ein Eintrag NAME_TTL_HIDDEN lang."""
    ids = [p for p in puuids if p]
    if not ids:
        return {}
    now = time.time()
    out, missing = _names_cached(ids, now)
    if retry_unknown:
        again = [p for p in ids if p not in missing and _name_hidden(out.get(p))]
        for p in again:
            out.pop(p, None)
        missing += again
    if missing:
        status, j = riot_put("pd", "/name-service/v2/players", json.dumps(missing))
        if status == 200 and isinstance(j, list):
            with _cache_lock:
                for e in j:
                    sub = e.get("Subject")
                    out[sub] = "%s#%s" % (e.get("GameName"), e.get("TagLine"))
                    if sub:
                        _cache_put(_name_cache, sub, (now, out[sub]))
                for p in missing:
                    if p not in out:                # von Riot gar nicht beantwortet
                        _cache_put(_name_cache, p, (now, ""))
    return out


def _in_background(kind, keys, work):
    """work(keys) einmal im Hintergrund fuer die Schluessel starten, die nicht schon laufen."""
    with _bg_pending_lock:
        todo = [k for k in keys if (kind, k) not in _bg_pending]
        _bg_pending.update((kind, k) for k in todo)
    if not todo:
        return

    def _run():
        try:
            work(todo)
        except Exception:
            pass
        finally:
            with _bg_pending_lock:
                _bg_pending.difference_update((kind, k) for k in todo)

    threading.Thread(target=_run, daemon=True).start()


def names_for_nonblocking(puuids):
    """Fuer /api/pregame: sofort die bekannten Namen, fehlende kommen im
    Hintergrund (eine Anfrage) und stehen beim naechsten 1-s-Poll da."""
    ids = [p for p in puuids if p]
    out, missing = _names_cached(ids, time.time())
    if missing:
        _in_background("names", missing, names_for)
    return out


# ============================ Match-Statistiken ============================

# Abgeschlossene Matches aendern sich nie. Statt der kompletten Match-Details
# (mehrere hundert KB je Match) wird eine Kurzfassung gecacht: die fertig
# ausgewertete Zeile jedes Spielers (siehe _extract) plus seine partyId. Damit
# teilen sich Spielerkarten, Party-Erkennung und "meistgespielter Agent"
# dieselben Matches, und der Cache kann viele davon halten. Frueher wurde er bei
# 60 Eintraegen komplett geleert - beim Matchstart (10 Spieler x 5 Matches +
# Party-Erkennung) also mitten im Laden, und alles kam ein zweites Mal von Riot.
MATCH_CACHE_MAX = 800
CACHE_MAX = 300                 # fuer die kleineren Caches unten
_match_cache = collections.OrderedDict()   # match_id -> {"rows": {puuid: row}, "party": {puuid: partyId}}
_stats_cache = {}        # puuid -> (timestamp, result)
_cache_lock = threading.Lock()
_pool = ThreadPoolExecutor(max_workers=3)   # Riot mag keine Anfrage-Lawine
# Party-Erkennung mit eigenem Pool: ihre Anfragen warten ggf. auf die Kacheln
# (siehe _low_priority) und duerfen dabei keine Plaetze in _pool blockieren.
_premade_pool = ThreadPoolExecutor(max_workers=3)
STATS_TTL = 300


def _cache_put(cache, key, value, limit=CACHE_MAX):
    """Eintrag setzen und bei Ueberlauf nur die aeltesten entfernen (nie alles)."""
    cache[key] = value
    while len(cache) > limit:
        cache.pop(next(iter(cache)))


_style_err = {"n": 0}


def _digest_match(match):
    rows, party = {}, {}
    # Spielstil (2.7.0): Rundenablauf einmal je Match, dann je Spieler - ein Fehler darin kostet nur "sy"
    try:
        sctx = _style_match(match)
    except Exception as e:
        sctx = None
        _style_err["n"] += 1
        if _style_err["n"] <= 2:
            report_error("style-extract", e)
    for p in match.get("players") or []:
        sub = p.get("subject")
        if not sub:
            continue
        party[sub] = p.get("partyId")
        row = _extract(match, sub)
        if row:
            if sctx:
                try:
                    sy = _style_row(sctx, sub)
                    if sy:
                        row["sy"] = sy
                except Exception as e:
                    _style_err["n"] += 1
                    if _style_err["n"] <= 2:
                        report_error("style-extract", e)
            rows[sub] = row
    _style_state["gen"] += 1
    return {"rows": rows, "party": party}


# Abgeschlossene Matches aendern sich nie - seit 2.4.9 ueberleben ihre
# Kurzfassungen auch einen Neustart und das naechste Match:
# DATA_DIR/match-digests.json (die juengsten MATCH_DIGEST_KEEP). Die eigenen
# letzten Matches und die der Party tauchen in jedem Spiel wieder auf und kamen
# bisher jedes Mal neu von Riot. Aendern sich _digest_match()/_extract(),
# DIGEST_VERSION erhoehen - sonst kaemen alte Kurzfassungen ohne neue Felder.
DIGEST_VERSION = 2      # 2: wk/wb/pr fuer den Waffen-Crutch (2.6.5). "sy" (Spielstil, 2.7.0) bewusst OHNE Sprung,
                        # siehe _style_match - fehlt es, zaehlt das Match nur fuer den Spielstil nicht
MATCH_DIGEST_FILE = os.path.join(DATA_DIR, "match-digests.json")
MATCH_DIGEST_KEEP = 400
_digest_disk = {"dirty": False, "saved": 0.0}


def _digests_load():
    data = _load_json(MATCH_DIGEST_FILE)
    if data.get("v") != DIGEST_VERSION or not isinstance(data.get("matches"), dict):
        return 0
    n = 0
    with _cache_lock:
        for match_id, dg in data["matches"].items():
            if isinstance(dg, dict) and isinstance(dg.get("rows"), dict) and match_id not in _match_cache:
                _cache_put(_match_cache, match_id, dg, MATCH_CACHE_MAX)
                n += 1
    return n


def _digests_save(force=False):
    if not _digest_disk["dirty"] or (not force and time.time() - _digest_disk["saved"] < 30):
        return
    with _cache_lock:
        items = list(_match_cache.items())[-MATCH_DIGEST_KEEP:]
        _digest_disk["dirty"] = False
    try:
        tmp = MATCH_DIGEST_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"v": DIGEST_VERSION, "matches": dict(items)}, fh, separators=(",", ":"))
        os.replace(tmp, MATCH_DIGEST_FILE)
        _digest_disk["saved"] = time.time()
    except Exception as e:
        _digest_disk["dirty"] = True
        report_error("match-digests", e)


_inflight = {}                  # Schluessel -> {"ev": Event, "res": Ergebnis, "urgent": bool}
_inflight_lock = threading.Lock()


def _single_flight(key, fn):
    """fn() je Schluessel nur einmal gleichzeitig ausfuehren.

    Beim Matchstart wollten Spielerkarten, Vorladen, Party-Erkennung und
    "meistgespielter Agent" oft dieselben Daten im selben Moment - und jeder
    fragte Riot selbst, weil der Cache erst nach der ersten Antwort gefuellt
    war (Party-Mitglieder teilen sich ihre Matches). Wer jetzt zu spaet kommt,
    wartet auf das Ergebnis des ersten. None, wenn der erste gescheitert ist.

    Haelt eine "Letzte 5"-Abfrage den Platz und wartet eine wichtigere darauf
    (Party-Erkennung, Spieler-Fenster), wird der Platz "urgent": Die Abfrage
    stellt sich dann nicht mehr hinter Party-Erkennung/Namen an (_pd_bulk_wait),
    sonst warteten beide aufeinander, bis PD_BULK_MAX_WAIT ablief.
    """
    with _inflight_lock:
        slot = _inflight.get(key)
        owner = slot is None
        if owner:
            slot = _inflight[key] = {"ev": threading.Event(), "res": None, "urgent": False}
        elif not getattr(_tl, "bulk", False) or getattr(_tl, "low", False):
            slot["urgent"] = True
    if not owner:
        slot["ev"].wait(60)
        return slot["res"]
    held = getattr(_tl, "slots", None)
    if held is None:
        held = _tl.slots = []
    held.append(slot)
    try:
        slot["res"] = fn()
        return slot["res"]
    finally:
        held.pop()
        with _inflight_lock:
            _inflight.pop(key, None)
        slot["ev"].set()


def _match_details(match_id):
    """Kurzfassung eines abgeschlossenen Matches (siehe oben), gecacht."""
    with _cache_lock:
        hit = _match_cache.get(match_id)
        if hit is not None:
            _match_cache.move_to_end(match_id)
            return hit
    return _single_flight(("match", match_id), lambda: _match_details_fetch(match_id))


def _match_details_fetch(match_id, force=False):
    """force (2.7.0): Kurzfassung neu bauen, obwohl eine da ist - fuer alte ohne Spielstil ("sy")."""
    with _cache_lock:
        hit = _match_cache.get(match_id)   # kam evtl. gerade erst herein
    if hit is not None and not force:
        return hit
    status, j = riot_get("pd", "/match-details/v1/matches/" + match_id)
    if status == 404:
        with _cache_lock:
            _cache_put(_match_404, match_id, time.time(), 600)
    if status != 200 or not j:
        return None
    digest = _digest_match(j)
    with _cache_lock:
        _cache_put(_match_cache, match_id, digest, MATCH_CACHE_MAX)
        _digest_disk["dirty"] = True
    return digest


# ---- Ein Match-Verlauf je Spieler (2.6.7) ----
# Bis 2.6.6 fragte der Dienst je Spieler ZWEIMAL competitiveupdates: einmal mit queue=competitive fuer
# "Letzte 5" und einmal ohne Filter fuer die Party-Erkennung - dazu den Rang (Dienst) und noch einmal den
# Rang (vry.exe). Das waren ~40 /mmr/-Anfragen je Matchstart, auf kr sperrt Cloudflare bei ~27 (siehe
# PD_MMR_*). Jetzt EINE ungefilterte Abfrage (HIST_FETCH Eintraege, alle Modi) fuer beides.
# Welche Eintraege Competitive sind, sagt das Feld QueueID der Antwort (live nachgemessen am 2026-11-16:
# "competitive", "swiftplay", "deathmatch", "abilitydraftarena" ...). Die SeasonID taugt dafuer NICHT - sie
# ist auch bei Swiftplay/Deathmatch gesetzt (der Rueckfall darauf in 2.6.7-dev1 war falsch). Fehlt QueueID
# einmal oder widerspricht sie der Match-Kurzfassung, schaltet _hist_flags["split"] fuer diese Sitzung auf
# die alten zwei Abfragen zurueck und meldet das (history-classify).
# Nach einem Match werden die Verlaeufe aller Spieler dieses Matches lokal fortgeschrieben
# (_hist_after_match) statt neu geholt: das Match steht bei allen vorn. Eigene Party und Rematches
# kosten so im naechsten Match keine Verlaufs-Anfrage.
HIST_FETCH = 20
HIST_TTL = 300
HIST_ADV_TTL = 1200             # lokal fortgeschriebener Verlauf gilt so lange ...
HIST_REAL_MAX = 3 * 3600        # ... aber spaetestens nach dieser Zeit wieder echt von Riot
HIST_ADV_QUEUES = frozenset(("competitive", "unrated", "swiftplay", "spikerush", "deathmatch", "hurm",
                             "ggteam", "onefa", "snowball", "newmap"))
_hist_cache = {}                # puuid -> (Zeitpunkt, {"items": [...], "real": Zeitpunkt, "adv": bool})
_hist_comp_cache = {}           # puuid -> (Zeitpunkt, [ids]) - Nachschlag mit queue=competitive
_hist_flags = {"split": False, "reported": False, "real": 0, "adv": 0, "topup": 0, "gone": 0, "casual": 0,
               "why": ""}       # why: Grund fuers Umschalten auf zwei Abfragen (ohne IDs, fuer /api/gamestate)
# Alte Matches liefert Riot nicht mehr (match-details 404, gemessen: 07/2026 und aelter im 11/2026). Wer nur
# solche Competitive-Matches hat, bekam eine leere "Letzte 5"-Reihe - und kostete bei jedem Matchstart den
# Nachschlag plus 5 vergebliche Abrufe. _match_404 merkt sich die IDs, _hist_gone["before"] den Zeitpunkt,
# vor dem es nichts mehr gibt (nur aus Matches gelernt, die aelter als HIST_GONE_MIN_AGE sind - ein gerade
# beendetes Match antwortet auch kurz mit 404).
_match_404 = {}                 # match-id -> Zeitpunkt des 404
MATCH_404_TTL = 6 * 3600
HIST_GONE_MIN_AGE = 30 * 86400
_hist_gone = {"before": 0}      # MatchStartTime (ms): aelteres liefert Riot nicht mehr
_HIST_PLAIN_QUEUES = frozenset(("unrated", "swiftplay", "spikerush", "deathmatch", "hurm", "ggteam"))


def _hist_entry(m):
    mid = m.get("MatchID")
    if not mid:
        return None
    # Leere QueueID gibt es (live gesehen 2026-11-16, vermutlich Custom Games) - das ist nur "kein Competitive".
    # Unbekannt (None) ist ein Eintrag erst, wenn das Feld ganz fehlt.
    q = m.get("QueueID")
    comp = None if "QueueID" not in m else (1 if isinstance(q, str) and q.lower() == "competitive" else 0)
    # m/q seit 2.7.0: Karte und Modus - der Spielstil sucht damit Matches auf der aktuellen Karte (_style_map_ids)
    return {"id": mid, "t": m.get("MatchStartTime") or 0, "c": comp, "h": 1,
            "e": m.get("RankedRatingEarned"), "ta": m.get("TierAfterUpdate"),
            "tb": m.get("TierBeforeUpdate"), "ra": m.get("RankedRatingAfterUpdate"),
            "m": str(m.get("MapID") or "").lower(), "q": q.lower() if isinstance(q, str) else ""}


def _hist_valid(hit, now, max_age):
    if not hit or not isinstance(hit[1], dict):
        return False
    ts, val = hit
    if _match_current(ts):
        return True
    if now - float(val.get("real") or ts) > HIST_REAL_MAX:
        return False
    if val.get("adv") and now - ts < HIST_ADV_TTL:
        return True
    return now - ts < max_age


def _history(puuid, max_age=HIST_TTL):
    """Letzte Matches eines Spielers, alle Modi (neueste zuerst). None = Abfrage gescheitert."""
    now = time.time()
    with _cache_lock:
        hit = _hist_cache.get(puuid)
    if _hist_valid(hit, now, max_age):
        return hit[1]["items"]
    return _single_flight(("hist", puuid), lambda: _history_fetch(puuid, max_age))


def _history_fetch(puuid, max_age=HIST_TTL, force=False):
    now = time.time()
    if not force:
        with _cache_lock:
            hit = _hist_cache.get(puuid)       # kam evtl. gerade erst herein
        if _hist_valid(hit, now, max_age):
            return hit[1]["items"]
    status, j = riot_get("pd", "/mmr/v1/players/%s/competitiveupdates?startIndex=0&endIndex=%d"
                         % (puuid, HIST_FETCH))
    if status in (400, 404):
        j = {}                                 # endgueltig (kein solcher Spieler): als leer merken, nicht dauernd neu fragen
    elif status != 200 or not isinstance(j, dict):
        return None                            # voruebergehend (Pause, Budget, 5xx): Aufrufer versucht es spaeter erneut
    items = [e for e in (_hist_entry(m) for m in (j.get("Matches") or []) if isinstance(m, dict)) if e]
    if items and all(e["c"] is None for e in items):
        if not _hist_flags["split"]:
            _hist_flags["split"] = True        # Feld bei ALLEN weg (Riot hat das Format geaendert) -> zwei Abfragen wie bis 2.6.6
            _hist_flags["why"] = "QueueID fehlt bei allen %d Eintraegen" % len(items)
            if not _hist_flags["reported"]:
                _hist_flags["reported"] = True
                report_error("history-classify", "QueueID fehlt im Verlauf (%d Eintraege)" % len(items))
    for e in items:
        if e["c"] is None:
            e["c"] = 0
    with _cache_lock:
        _cache_put(_hist_cache, puuid, (now, {"items": items, "real": now, "adv": False}))
    _hist_flags["real"] += 1
    return items


def _hist_is_comp(puuid, e):
    """Competitive? Sicher aus der Match-Kurzfassung, sonst nach der QueueID des Eintrags."""
    with _cache_lock:
        dg = _match_cache.get(e["id"])
    row = ((dg or {}).get("rows") or {}).get(puuid) if isinstance(dg, dict) else None
    if not isinstance(row, dict) or not row.get("queue"):
        return bool(e.get("c"))
    comp = row["queue"] == "competitive"
    # Nur eindeutige Faelle zaehlen als Widerspruch
    clash = (comp and not e.get("c")) or (e.get("c") and row["queue"] in _HIST_PLAIN_QUEUES)
    if e.get("h") and clash and not _hist_flags["split"]:
        _hist_flags["split"] = True            # Annahme stimmt nicht -> wieder zwei Abfragen wie bis 2.6.6
        _hist_flags["why"] = "Eintrag c=%s, Match-Queue %s" % (e.get("c"), row["queue"])
        if not _hist_flags["reported"]:
            _hist_flags["reported"] = True
            report_error("history-classify", "QueueID passt nicht zur Queue: Eintrag c=%s, Match %s"
                         % (e.get("c"), row["queue"]))
    return comp


def _recent_match_ids_split(puuid, count):
    """Wie bis 2.6.6: erst Competitive (eigene Abfrage), sonst alle Modi. None = gescheitert."""
    status, j = riot_get(
        "pd", "/mmr/v1/players/%s/competitiveupdates?startIndex=0&endIndex=%d&queue=competitive"
        % (puuid, count))
    ids = []
    if status == 200 and j:
        # auch hier nur, was Riot noch liefert - sonst blieb "Letzte 5" bei uralten Ranked-Matches leer
        ids = _hist_still_there([(m.get("MatchID"), m.get("MatchStartTime") or 0)
                                 for m in (j.get("Matches") or []) if isinstance(m, dict) and m.get("MatchID")],
                                time.time())
    elif status != 200:
        return None
    if not ids:
        status, j = riot_get("pd", "/match-history/v1/history/%s?startIndex=0&endIndex=%d"
                             % (puuid, count))
        if status == 200 and j:
            ids = [m.get("MatchID") for m in (j.get("History") or []) if m.get("MatchID")]
    return ids[:count]


def _recent_match_ids(puuid, count):
    """Letzte Match-IDs eines Spielers - erst Competitive, sonst alle Modi. None = Abfrage gescheitert
    (Riot-Pause, kein Budget) - der Aufrufer darf dann nichts als "keine Matches" merken."""
    if _hist_flags["split"]:
        return _recent_match_ids_split(puuid, count)
    items = _history(puuid, STATS_TTL)
    if items is None:
        return None
    now = time.time()
    comp = _hist_still_there([(e["id"], e.get("t") or 0) for e in items if _hist_is_comp(puuid, e)], now)
    if _hist_flags["split"]:                   # gerade eben aufgefallen
        return _recent_match_ids_split(puuid, count)
    if len(comp) >= count or (comp and len(items) < HIST_FETCH):
        return comp[:count]
    if not items:
        # ganz leer (neues Konto oder Aussetzer): wie bisher ueber match-history nachsehen
        status, j = riot_get("pd", "/match-history/v1/history/%s?startIndex=0&endIndex=%d" % (puuid, count))
        if status == 200 and j:
            return [m.get("MatchID") for m in (j.get("History") or []) if m.get("MatchID")][:count]
        return []
    if not comp and len(items) >= HIST_FETCH:
        # 2.6.7-dev3 (Nutzer: ja): unter den letzten 20 Matches ist KEIN Competitive - dann die neuesten Matches
        # aller Modi zeigen statt per Nachschlag nach uralten Ranked-Matches zu suchen. Im Swiftplay-Live-Test
        # brauchten sonst 7 von 10 Spielern die zweite Anfrage (17 statt 10 /mmr/-Verlaeufe), und bei 3 davon
        # lieferte Riot die alten Matches gar nicht mehr.
        _hist_flags["casual"] += 1
    elif len(items) >= HIST_FETCH:
        # Die Seite ist voll und enthaelt 1-4 Competitive-Matches: aeltere gibt es evtl. noch -
        # nur dann die gefilterte Abfrage hinterher
        with _cache_lock:
            hit = _hist_comp_cache.get(puuid)
        if hit and (now - hit[0] < STATS_TTL or _match_current(hit[0])):
            more = hit[1]
        else:
            status, j = riot_get(
                "pd", "/mmr/v1/players/%s/competitiveupdates?startIndex=0&endIndex=%d&queue=competitive"
                % (puuid, max(count, 10)))
            if status != 200 or not isinstance(j, dict):
                return comp[:count] if comp else None
            more = [(m.get("MatchID"), m.get("MatchStartTime") or 0)
                    for m in (j.get("Matches") or []) if isinstance(m, dict) and m.get("MatchID")]
            _hist_flags["topup"] += 1
            with _cache_lock:
                _cache_put(_hist_comp_cache, puuid, (now, more))
        # neu fortgeschriebene Eintraege (comp) stehen vorn und fehlen in der aelteren Antwort evtl.
        merged = comp + [m for m in _hist_still_there(more, now) if m not in comp]
        if merged:
            return merged[:count]
    # alle Modi - ohne das, was Riot nicht mehr liefert (live: Fenster mit 4 frischen Matches, dahinter Monate altes)
    return (_hist_still_there([(e["id"], e.get("t") or 0) for e in items], now) or [e["id"] for e in items])[:count]


def _hist_still_there(pairs, now):
    """Aus Competitive-Eintraegen [(id, startMs)] nur, was Riot noch liefert. Lernt dabei aus den 404
    die Grenze, vor der es nichts mehr gibt - beim naechsten Spieler entfallen die vergeblichen Abrufe."""
    with _cache_lock:
        gone = {mid for mid, ts in _match_404.items() if now - ts < MATCH_404_TTL}
        have = {mid for mid, _ in pairs if mid in _match_cache}    # Kurzfassung liegt schon hier (auch von der Platte)
    for mid, t in pairs:
        if mid in gone and t and now * 1000 - t > HIST_GONE_MIN_AGE * 1000 and t > _hist_gone["before"]:
            _hist_gone["before"] = t
    # ein 404 zaehlt nur bei Matches, die aelter als einen Tag sind (frisch beendete brauchen kurz); was wir
    # schon als Kurzfassung haben, bleibt immer - dafuer muss Riot nichts mehr liefern
    return [mid for mid, t in pairs if mid in have or (
        not (mid in gone and (not t or now * 1000 - t > 86400000)) and not (t and t <= _hist_gone["before"]))]


def _hist_prepend(pu, mid, comp, now, start_ms=None, map_path="", queue=""):
    """Match vorn in den gemerkten Verlauf eines Spielers eintragen (False: keiner gemerkt)."""
    entry = {"id": mid, "t": int(start_ms or now * 1000), "c": 1 if comp else 0, "h": 0,
             "e": None, "ta": None, "tb": None, "ra": None, "m": str(map_path or "").lower(), "q": queue or ""}
    with _cache_lock:
        hit = _hist_cache.get(pu)
        if not hit or not isinstance(hit[1], dict):
            return False
        val = hit[1]
        items = [e for e in val.get("items") or [] if e.get("id") != mid]
        _hist_cache[pu] = (now, {"items": ([entry] + items)[:HIST_FETCH],
                                 "real": val.get("real") or hit[0], "adv": True})
    return True


def _hist_after_match(mid, now):
    """Match vorbei: es steht jetzt bei allen Spielern dieses Matches vorn im Verlauf - lokal
    eintragen statt neu holen. Unbekannte Queue (Custom, Uebungsplatz): Verlaeufe verwerfen."""
    roster = _game_roster if _game_roster.get("match") == mid else {}
    ids = {p.get("puuid") for p in (roster.get("players") or []) if p.get("puuid")}
    me = _account.get("puuid")
    if me:
        ids.add(me)
    queue = str(roster.get("queue") or "").lower()
    start_ms = int(float(_snapshot.get("since") or now) * 1000)
    for pu in ids:
        with _cache_lock:
            _hist_comp_cache.pop(pu, None)
            if queue not in HIST_ADV_QUEUES:
                _hist_cache.pop(pu, None)
                continue
        if _hist_prepend(pu, mid, queue == "competitive", now, start_ms, roster.get("map") or "", queue):
            _hist_flags["adv"] += 1


# Waffen-Crutch (2.6.5, Nutzerwunsch): wer auffaellig viel mit OP, Odin, Shotguns, Marshal, Outlaw oder
# Shorty spielt. _extract() zaehlt je Match Kills (finishingDamage.damageItem) und Kaufrunden
# (economy.weapon) dieser Gruppen, _crutch_summary() wertet die letzten Matches aus. UUIDs von
# valorant-api.com (aendern sich nie). Kaufrunden zaehlen nur gegen Runden mit Primaerwaffe - Eco-Runden
# mit Pistole verwaessern sonst alles; die Shorty ist selbst eine Pistole -> bei ihr nur die Kills.
CRUTCH_WEAPONS = {
    "a03b24d3-4319-996d-0f8c-94bbfba1dfc7": "op",        # Operator
    "63e6c2b6-4a8e-869c-3d4c-e38355226584": "odin",
    "ec845bf4-4f79-ddda-a3da-0db3774b2794": "shotgun",   # Judge
    "910be174-449b-c412-ab22-d0873436b21b": "shotgun",   # Bucky
    "c4883e50-4494-202c-3ec3-6b8a9284f00b": "marshal",
    "5f0aaf7a-4289-3998-d5ff-eb9a5cf7ef5c": "outlaw",
    "42da8ccc-40d5-affc-beec-15aa47b42eda": "shorty",
}
SIDEARM_UUIDS = frozenset((
    "29a0cfab-485b-f5d5-779a-b59f85e204a8",   # Classic
    "42da8ccc-40d5-affc-beec-15aa47b42eda",   # Shorty
    "44d4e95c-4157-0037-81b2-17841bf2e8e3",   # Frenzy
    "1baa85b4-4c70-1284-64bb-6481dfc3bb4e",   # Ghost
    "e336c6b8-418d-9340-d77f-7a9e4cfe0702",   # Sheriff
    "410b2e0b-4ceb-1321-1727-20858f7f3477",   # Bandit
    "2f59173c-4bed-b6c3-2191-dea9b58be9c7",   # Melee
))
# Gruppe -> (Mindestanteil Kills, Mindestanteil Kaufrunden; None = zaehlt nicht)
CRUTCH_LIMITS = {"op": (0.30, 0.35), "odin": (0.25, 0.30), "shotgun": (0.25, 0.30),
                 "marshal": (0.25, 0.30), "outlaw": (0.25, 0.30), "shorty": (0.15, None)}
CRUTCH_MIN_KILLS = 15      # so viele Kills mindestens fuer den Kill-Anteil
CRUTCH_MIN_ROUNDS = 20     # so viele Runden mit Primaerwaffe mindestens fuer den Kauf-Anteil
CRUTCH_MIN_HITS = 5        # und die Waffe selbst mindestens so oft (Kills bzw. Kaeufe)
# Nur Modi mit normalem Kaufen - Deathmatch, Team-Deathmatch, Escalation, Spike Rush & Co. geben Waffen vor
CRUTCH_QUEUES = frozenset(("competitive", "unrated", "swiftplay", "premier", "newmap", "onefa"))


def _crutch_summary(matches):
    """Waffen-Anteile ueber die Matches (nur Modi mit Kaufen). hits = die Gruppen ueber der Schwelle,
    staerkste zuerst. None, wenn keines der Matches dafuer taugt (auch alte Kurzfassungen ohne Felder)."""
    use = [m for m in matches or () if m.get("queue") in CRUTCH_QUEUES and "pr" in m]
    if not use:
        return None
    kills = sum(m.get("kills") or 0 for m in use)
    prim = sum(m.get("pr") or 0 for m in use)
    groups, hits = {}, []
    for g, (lk, lb) in CRUTCH_LIMITS.items():
        k = sum((m.get("wk") or {}).get(g, 0) for m in use)
        b = sum((m.get("wb") or {}).get(g, 0) for m in use)
        if not k and not b:
            continue
        kp = round(k / kills * 100) if kills else None
        bp = round(b / prim * 100) if prim and lb is not None else None
        groups[g] = {"k": k, "b": b, "kp": kp, "bp": bp}
        kill_hit = kills >= CRUTCH_MIN_KILLS and k >= CRUTCH_MIN_HITS and k / kills >= lk
        buy_hit = (lb is not None and prim >= CRUTCH_MIN_ROUNDS and b >= CRUTCH_MIN_HITS
                   and b / prim >= lb)
        if kill_hit or buy_hit:
            # Staerke: wie weit ueber der Schwelle (der hoehere der beiden Anteile)
            score = max(k / kills / lk if kills else 0, (b / prim / lb) if (prim and lb) else 0)
            hits.append((score, g))
    hits.sort(reverse=True)
    return {"games": len(use), "kills": kills, "rounds": prim, "groups": groups,
            "hits": [g for _, g in hits]}


# ============================ Spielstil (2.7.0) ============================
# Nutzerwunsch 2026-11-18: "wie spielen die Leute - aggressiv, on site, auf bestimmten Maps ... bevor das Match
# losgeht". Die Match-Details, die fuer "Letzte 5" und die Party-Erkennung ohnehin geladen werden, enthalten zu
# jedem Kill die Positionen der lebenden Spieler (playerLocations, der Getoetete steht in victimLocation), die
# Plant-Site, die Wirtschaft je Runde und die Faehigkeiten - bis 2.6.8 wurde das verworfen.
# _style_match() rechnet je Match EINMAL den Rundenablauf aus (wer greift an, alle Kills in zeitlicher Reihenfolge),
# _style_row() daraus je Spieler kompakte Zaehler plus grobe Positionen (Feld "sy" der Kurzfassung). DIGEST_VERSION
# bleibt 2: aeltere Kurzfassungen haben nur kein "sy" und zaehlen fuer den Spielstil nicht mit - ein Hochzaehlen
# haette alle 400 gespeicherten Matches verworfen und beim naechsten Matchstart neu von Riot geholt.
# Callouts (A/B/Mid, "A Main" ...) kommen erst beim Auswerten dazu (_style_summary, valorant-api.com /v1/maps):
# die Kurzfassung haengt so nicht davon ab, ob die Kartenliste beim Laden schon da war.
# Feldnamen gegen echte Antworten geprueft (valorant-api-docs, tests/endpoint-responses/match-details: Competitive,
# Swiftplay, Unrated). Die Schwellen der Merkmale (STYLE_TAGS) sind Schaetzwerte - nach Felddaten nachjustieren.
STYLE_QUEUES = frozenset(("competitive", "unrated", "swiftplay", "premier", "newmap"))
STYLE_HALF = {"swiftplay": 4}           # Runden je Haelfte, sonst 12
STYLE_POS_Q = 25                        # Positionen auf 25 Einheiten gerundet (Karten sind ~15000 breit)
STYLE_TRADE_MS = 3000                   # Tod gilt als getradet, wenn der Killer binnen 3 s selbst faellt
STYLE_LURK_DIST = 2200                  # beim ersten Kill der Runde so weit vom naechsten Mitspieler = allein
STYLE_OP = "a03b24d3-4319-996d-0f8c-94bbfba1dfc7"
STYLE_PISTOLS = {"29a0cfab-485b-f5d5-779a-b59f85e204a8": "classic", "42da8ccc-40d5-affc-beec-15aa47b42eda": "shorty",
                 "44d4e95c-4157-0037-81b2-17841bf2e8e3": "frenzy", "1baa85b4-4c70-1284-64bb-6481dfc3bb4e": "ghost",
                 "e336c6b8-418d-9340-d77f-7a9e4cfe0702": "sheriff", "410b2e0b-4ceb-1321-1727-20858f7f3477": "bandit"}


def _style_xy(loc):
    if not isinstance(loc, dict):
        return None
    x, y = loc.get("x"), loc.get("y")
    if not isinstance(x, (int, float)) or not isinstance(y, (int, float)) or (not x and not y):
        return None
    return (x, y)


def _style_match(match):
    """Rundenablauf eines Matches fuer _style_row (einmal je Match). None bei Modi ohne Seiten/Kaufen."""
    info = match.get("matchInfo") or {}
    queue = str(info.get("queueID") or info.get("queueId") or "").lower()
    if queue not in STYLE_QUEUES:
        return None
    team, casts = {}, {}
    for p in match.get("players") or []:
        sub = p.get("subject")
        if sub and p.get("teamId") and not p.get("isObserver"):
            team[sub] = p["teamId"]
            ac = (p.get("stats") or {}).get("abilityCasts")
            if isinstance(ac, dict):
                casts[sub] = [ac.get("grenadeCasts") or 0, ac.get("ability1Casts") or 0,
                              ac.get("ability2Casts") or 0, ac.get("ultimateCasts") or 0]
    teams = sorted(set(team.values()))
    if len(teams) != 2:
        return None
    other = {teams[0]: teams[1], teams[1]: teams[0]}
    half = STYLE_HALF.get(queue, 12)
    rounds = match.get("roundResults") or []

    def flipped(i):
        return (i // half) % 2 if i < 2 * half else (i - 2 * half) % 2   # Verlaengerung: Seite je Runde

    # Riot: "Red" greift in der ersten Haelfte an. Gegenprobe mit Planter/Defuser (wo vorhanden - im Unrated-Beispiel
    # fehlt bombPlanter ganz); widersprechen sie mehrheitlich, ist es umgekehrt, sind sie uneins, bleibt die Seite offen
    first = "Red" if "Red" in teams else teams[0]
    agree = clash = 0
    for i, r in enumerate(rounds):
        exp = other[first] if flipped(i) else first
        pl, df = team.get(r.get("bombPlanter")), team.get(r.get("bombDefuser"))
        if pl:
            agree, clash = agree + (pl == exp), clash + (pl != exp)
        if df:
            agree, clash = agree + (df != exp), clash + (df == exp)
    if clash > agree:
        first, agree, clash = other[first], clash, agree
    sides_ok = clash <= max(1, agree // 6)
    out = []
    for i, r in enumerate(rounds):
        pl = team.get(r.get("bombPlanter"))
        atk = pl or ((other[first] if flipped(i) else first) if sides_ok else None)
        kills, eco = [], {}
        for ps in r.get("playerStats") or []:
            e = ps.get("economy") or {}
            if ps.get("subject"):
                eco[ps["subject"]] = (str(e.get("weapon") or "").lower(), bool(e.get("armor")))
            for k in ps.get("kills") or []:
                t = k.get("roundTime")
                if t is None:
                    t = k.get("timeSinceRoundStartMillis")
                if not isinstance(t, (int, float)):
                    continue
                locs = {}
                for pl_ in k.get("playerLocations") or []:
                    xy = _style_xy((pl_ or {}).get("location"))
                    if xy and pl_.get("subject"):
                        locs[pl_["subject"]] = xy
                fd = k.get("finishingDamage") or {}
                kills.append({"t": t, "k": k.get("killer"), "v": k.get("victim"), "vl": _style_xy(k.get("victimLocation")),
                              "pl": locs, "op": str(fd.get("damageItem") or "").lower() == STYLE_OP})
        kills.sort(key=lambda k: k["t"])
        site = r.get("plantSite") if isinstance(r.get("plantSite"), str) and r.get("plantSite") else None
        out.append({"atk": atk, "win": r.get("winningTeam"), "kills": kills, "site": site, "eco": eco})
    return {"queue": queue, "team": team, "rounds": out, "half": half, "casts": casts}


def _style_q(xy):
    return [int(round(xy[0] / STYLE_POS_Q)), int(round(xy[1] / STYLE_POS_Q))]


def _style_row(ctx, me):
    """Spielstil-Zaehler eines Spielers in einem Match (Feld "sy" der Kurzfassung).
    r  = Runden [Angriff, Verteidigung, Seite unbekannt]
    o  = erstes Duell der Runde [gewonnen, verloren] je Angriff / Verteidigung / unbekannt (6 Zahlen)
    tr = [eigene Tode, davon getradet, eigene Kills, davon Trades]
    lu = Angriff: [Runden allein beim ersten Kill, gemessene Runden, davon erstes Duell allein, davon gewonnen,
         erste Duelle mit gemessenem Abstand] (die letzten drei erst seit 2.7.0-dev2)
    cl = 1vX [gewonnen, gesamt]
    e  = Position beim ersten Kill der Runde [Seite, x, y, ...] (Seite 0 = Angriff, 1 = Verteidigung)
    dp = Todes-Positionen [Seite, x, y, ...], kp = eigene Position bei Kills [Seite, x, y, OP 0/1, ...]
    ts = Plant-Sites des eigenen Teams im Angriff, pi = Pistolrunden [Waffe, Schild 0/1, ...], ab = Faehigkeiten"""
    team = ctx["team"]
    my = team.get(me)
    if not my:
        return None
    r = [0, 0, 0]
    o = [0] * 6
    tr = [0, 0, 0, 0]
    lu = [0, 0, 0, 0, 0]
    cl = [0, 0]
    e, dp, kp, pi = [], [], [], []
    ts = {}
    half = ctx["half"]
    for i, rd in enumerate(ctx["rounds"]):
        side = None if rd["atk"] is None else (0 if rd["atk"] == my else 1)
        r[2 if side is None else side] += 1
        ks = rd["kills"]
        if ks:
            k0 = ks[0]
            slot = 4 if side is None else side * 2
            duel = None
            if k0["k"] == me and team.get(k0["v"]) not in (None, my):
                o[slot] += 1
                duel = 1
            elif k0["v"] == me and team.get(k0["k"]) not in (None, my):
                o[slot + 1] += 1
                duel = 0
            # Position beim ersten Kill der Runde (fuer Anker/Lane) und Abstand zum Team (Lurk)
            locs = dict(k0["pl"])
            if k0["vl"] and k0["v"]:
                locs[k0["v"]] = k0["vl"]
            pos = locs.get(me)
            if pos and side is not None:
                e.extend([side] + _style_q(pos))
                mates = [xy for s, xy in locs.items() if s != me and team.get(s) == my]
                if side == 0 and mates:
                    d = min(math.hypot(pos[0] - x, pos[1] - y) for x, y in mates)
                    lu[1] += 1
                    if d > STYLE_LURK_DIST:
                        lu[0] += 1
                        if duel is not None:
                            # Erstes Duell allein = Lurk-Pick, kein Entry mit dem Team (seit 2.7.0-dev2)
                            lu[2] += 1
                            lu[3] += duel
                    if duel is not None:
                        lu[4] += 1
        alive = {t: {s for s, tt in team.items() if tt == t} for t in set(team.values())}
        clutch = False
        for idx, k in enumerate(ks):
            vt, kt = team.get(k["v"]), team.get(k["k"])
            if k["v"] == me and kt not in (None, my):
                tr[0] += 1
                if any(k2["v"] == k["k"] and team.get(k2["k"]) == my and 0 < k2["t"] - k["t"] <= STYLE_TRADE_MS
                       for k2 in ks[idx + 1:]):
                    tr[1] += 1
                if k["vl"] and side is not None:
                    dp.extend([side] + _style_q(k["vl"]))
            if k["k"] == me and vt not in (None, my):
                tr[2] += 1
                if any(k2["k"] == k["v"] and team.get(k2["v"]) == my and k2["v"] != me
                       and 0 <= k["t"] - k2["t"] <= STYLE_TRADE_MS for k2 in ks[:idx]):
                    tr[3] += 1
                pos = k["pl"].get(me)
                if pos and side is not None:
                    kp.extend([side] + _style_q(pos) + [1 if k["op"] else 0])
            if vt in alive:
                alive[vt].discard(k["v"])
            mine = alive.get(my) or set()
            if not clutch and mine == {me} and any(alive[t] for t in alive if t != my):
                clutch = True
        if clutch:
            cl[1] += 1
            cl[0] += rd["win"] == my
        if side == 0 and rd["site"]:
            ts[rd["site"]] = ts.get(rd["site"], 0) + 1
        if i in (0, half) and me in rd["eco"]:
            w, armor = rd["eco"][me]
            pi.extend([STYLE_PISTOLS.get(w, "classic" if not w else "other"), 1 if armor else 0])
    return {"r": r, "o": o, "tr": tr, "lu": lu, "cl": cl, "e": e, "dp": dp, "kp": kp, "ts": ts, "pi": pi,
            "ab": ctx["casts"].get(me)}


# ---- Auswertung: Merkmale je Spieler, Positionen je Karte ----
STYLE_GLOBAL_MAX = 12           # so viele juengste Matches fuer die allgemeinen Merkmale (alles, was lokal liegt)
STYLE_MAP_MAX = 6               # je Karte hoechstens so viele
STYLE_MIN_ROUNDS = 40           # allgemeine Merkmale erst ab so vielen Runden (~2 Competitive-Matches)
STYLE_MAP_MIN = 5               # Anker/Lane erst ab so vielen gemessenen Runden je Seite auf DER Karte
STYLE_ZONES = ("A", "B", "C", "Mid")
STYLE_FWD = 0.55                # Verteidiger naeher am Angreifer-Spawn als hier = weit vorn ("pusht")
# Merkmal -> Schwellen (Schaetzwerte, siehe oben). Opening-Teilnahme: im Schnitt 20 % (1 Duell, 10 Spieler)
STYLE_TAGS = {"entry": 28, "entry_win": 45, "passive": 12, "lurk": 25, "lurk_n": 12, "lurk_open_n": 6, "trade": 28, "trade_n": 30,
              "clutch_n": 4, "clutch": 45, "util": 0.8, "anchor": 60, "lane": 60, "push": 35, "push_n": 8}
STYLE_MAP_WANT = 3              # so viele Matches auf der aktuellen Karte sollen es fuer Anker/Lane sein
OVL_SCOUT_MIN = 3        # Tab-Overlay: Zone erst ab 3 Runden auf der Karte zeigen ...
OVL_SCOUT_SURE = 8       # ... und erst ab 8 Runden, 2 Matches und mind. 50 % kraeftig (sonst blass)
STYLE_UPGRADE_MAX = 5           # alte Kurzfassungen ohne "sy" je Spieler hoechstens so viele neu laden
_style_state = {"gen": 0}       # zaehlt neue Kurzfassungen - der Merkmal-Cache wird damit ungueltig
_style_cache = collections.OrderedDict()    # (puuid, karte, full) -> (gen, vapi-Stand, Ergebnis)
_style_lock = threading.Lock()
_style_more = {"match": None, "done": set(), "pending": set(), "fetched": 0, "upgraded": 0}
_style_pool = ThreadPoolExecutor(max_workers=1)


def _style_pct(a, b):
    return int(round(a * 100.0 / b)) if b else None


def _style_geo(path):
    """Callouts und Minimap-Umrechnung einer Karte (valorant-api.com) - None, solange die Liste fehlt."""
    m = _vapi["maps"].get(str(path or "").lower()) or {}
    co = m.get("co") or []
    if not co:
        return None
    sa = next(((x, y) for s, r, x, y in co if s.replace(" ", "").lower() == "attackerside"), None)
    sd = next(((x, y) for s, r, x, y in co if s.replace(" ", "").lower() == "defenderside"), None)
    return {"co": co, "sa": sa, "sd": sd, "mini": m.get("mini"), "xm": m.get("xm"), "ym": m.get("ym"),
            "xa": m.get("xa"), "ya": m.get("ya")}


def _style_where(geo, x, y):
    """(Zone, Callout) zum naechsten Callout: Zone A/B/C/Mid oder Spawn, Callout z. B. "A Main"."""
    s, r, _, _ = min(geo["co"], key=lambda c: (c[2] - x) ** 2 + (c[3] - y) ** 2)
    if s in STYLE_ZONES:
        return s, ("%s %s" % (s, r)).strip()
    return "Spawn", ("%s %s" % (s, r)).strip()


def _style_fwd(geo, x, y):
    if not geo["sa"] or not geo["sd"]:
        return None
    dd = math.hypot(x - geo["sd"][0], y - geo["sd"][1])
    da = math.hypot(x - geo["sa"][0], y - geo["sa"][1])
    return dd / (dd + da) if dd + da else None


def _style_uv(geo, x, y):
    """Spielkoordinaten -> Minimap 0..1000 (valorant-api.com: u = y*xMultiplier + xScalarToAdd, v = x*yMultiplier + ...)."""
    try:
        u = y * geo["xm"] + geo["xa"]
        v = x * geo["ym"] + geo["ya"]
    except TypeError:
        return None
    if not (-0.02 <= u <= 1.02 and -0.02 <= v <= 1.02):
        return None
    return int(round(u * 1000)), int(round(v * 1000))


def _style_rows(puuid):
    """Alle lokal vorliegenden Matches eines Spielers mit Spielstil-Daten, neueste zuerst (ein Match je ID)."""
    with _cache_lock:
        dgs = list(_match_cache.values())
    rows = {}
    for dg in dgs:
        row = ((dg or {}).get("rows") or {}).get(puuid) if isinstance(dg, dict) else None
        if isinstance(row, dict) and isinstance(row.get("sy"), dict) and row.get("queue") in STYLE_QUEUES:
            if row.get("matchId"):
                rows[row["matchId"]] = row
    return sorted(rows.values(), key=lambda r: -(r.get("startedAt") or 0))


def _style_triples(flat, n):
    for i in range(0, len(flat) - n + 1, n):
        yield flat[i:i + n]


def _style_map_part(rows, path, points):
    use = [r for r in rows if str(r.get("map") or "").lower() == path][:STYLE_MAP_MAX]
    out = {"games": len(use), "rounds": [sum(r["sy"]["r"][0] for r in use), sum(r["sy"]["r"][1] for r in use)]}
    geo = _style_geo(path)
    if not use or not geo:
        out["geo"] = bool(geo)
        return out
    zones = [collections.Counter(), collections.Counter()]
    fwd = [0, 0]
    deaths, ops, plants, kills = collections.Counter(), collections.Counter(), collections.Counter(), collections.Counter()
    pts = []
    Q = STYLE_POS_Q
    for row in use:
        sy = row["sy"]
        for s, x, y in _style_triples(sy.get("e") or [], 3):
            x, y = x * Q, y * Q
            zone, _ = _style_where(geo, x, y)
            if s in (0, 1):
                zones[s][zone] += 1
            if s == 1:
                f = _style_fwd(geo, x, y)
                if f is not None:
                    fwd[1] += 1
                    fwd[0] += f > STYLE_FWD
            if points:
                uv = _style_uv(geo, x, y)
                if uv:
                    pts.append(["a" if s == 0 else "d", uv[0], uv[1]])
        for s, x, y in _style_triples(sy.get("dp") or [], 3):
            _, name = _style_where(geo, x * Q, y * Q)
            deaths[name] += 1
            if points:
                uv = _style_uv(geo, x * Q, y * Q)
                if uv:
                    pts.append(["x", uv[0], uv[1]])
        for s, x, y, op in _style_triples(sy.get("kp") or [], 4):
            _, name = _style_where(geo, x * Q, y * Q)
            kills[name] += 1
            if op:
                ops[name] += 1
            if points:
                uv = _style_uv(geo, x * Q, y * Q)
                if uv:
                    pts.append(["o" if op else "k", uv[0], uv[1]])
        for site, n in (sy.get("ts") or {}).items():
            plants[str(site)] += n

    def top(c, n=4, least=1):
        return [[k, v] for k, v in c.most_common(n) if v >= least]

    out.update({"def": {"zones": top(zones[1]), "n": sum(zones[1].values()), "push": _style_pct(*fwd), "pushN": fwd[1]},
                "atk": {"zones": top(zones[0]), "n": sum(zones[0].values())},
                "plants": top(plants), "deaths": top(deaths, 3, 2), "kills": top(kills, 3, 2), "op": top(ops, 2, 2),
                "geo": True})
    if points:
        out["mini"] = {"img": geo.get("mini"), "pts": pts[:700]}
    return out


def _style_tags(g, m):
    """Merkmale (staerkste Aussage zuerst): Karte (Anker/Lane/Push) vor den allgemeinen."""
    T = STYLE_TAGS
    tags = []
    if m and m.get("games"):
        d, a = m.get("def") or {}, m.get("atk") or {}
        if d.get("zones") and d["n"] >= STYLE_MAP_MIN:
            z, n = d["zones"][0]
            p = _style_pct(n, d["n"])
            if z != "Spawn" and p >= T["anchor"]:
                tags.append({"k": "anchor_mid" if z == "Mid" else "anchor", "z": z, "p": p, "n": d["n"]})
        if a.get("zones") and a["n"] >= STYLE_MAP_MIN:
            z, n = a["zones"][0]
            p = _style_pct(n, a["n"])
            if z != "Spawn" and p >= T["lane"]:
                tags.append({"k": "lane", "z": z, "p": p, "n": a["n"]})
    # Lurker vor Entry: seltener und fuers Scouting aussagekraeftiger. Erste Duelle, die er im Angriff ALLEIN
    # nimmt, sind Lurk-Picks - ueberwiegen sie, gibt es kein Entry-Merkmal (Nutzer-Test 2.7.0-dev1: „eher Lurker“,
    # Analyse sagte Entry). Schnitt allein ueber alle Spieler der Testmatches: 13 %.
    lu = g.get("lurk") or {}
    lurker = lu.get("pct") is not None and lu["n"] >= T["lurk_n"] and lu["pct"] >= T["lurk"]
    lurk_picks = lurker and lu.get("openN", 0) >= T["lurk_open_n"] and lu.get("open", 0) * 2 >= lu["openN"]
    if lurker:
        tg = {"k": "lurker", "p": lu["pct"], "n": lu["n"]}
        if lu.get("openN", 0) >= T["lurk_open_n"]:
            tg.update({"o": lu.get("open", 0), "on": lu["openN"]})
        tags.append(tg)
    op = g.get("open") or {}
    if g.get("rounds", 0) >= STYLE_MIN_ROUNDS and op.get("rate") is not None:
        if op["rate"] >= T["entry"] and not lurk_picks:
            good = op.get("win") is not None and op["win"] >= T["entry_win"]
            tags.append({"k": "entry" if good else "firstdeath", "p": op["rate"], "w": op.get("win")})
        elif op["rate"] <= T["passive"]:
            tags.append({"k": "passive", "p": op["rate"]})
    pu = g.get("push") or {}
    if pu.get("pct") is not None and pu["n"] >= T["push_n"] and pu["pct"] >= T["push"]:
        tags.append({"k": "pusher", "p": pu["pct"], "n": pu["n"]})
    cl = g.get("clutch") or {}
    if cl.get("n", 0) >= T["clutch_n"] and _style_pct(cl["won"], cl["n"]) >= T["clutch"]:
        tags.append({"k": "clutch", "w": cl["won"], "n": cl["n"]})
    tr = g.get("trade") or {}
    if tr.get("trades") is not None and tr["kills"] >= T["trade_n"] and tr["trades"] >= T["trade"]:
        tags.append({"k": "trader", "p": tr["trades"]})
    if g.get("util") is not None and g.get("rounds", 0) >= STYLE_MIN_ROUNDS and g["util"] < T["util"]:
        tags.append({"k": "lowutil", "v": g["util"]})
    return tags


def _style_build(rows, cur_map, full):
    use = rows[:STYLE_GLOBAL_MAX]
    R, O, TR, LU, CL, AB = [0] * 3, [0] * 6, [0] * 4, [0] * 5, [0, 0], [0] * 4
    ab_r = ab_g = 0
    pistol, armor = collections.Counter(), [0, 0]
    fwd = [0, 0]
    for row in use:
        sy = row["sy"]
        for vec, src in ((R, sy.get("r")), (O, sy.get("o")), (TR, sy.get("tr")), (LU, sy.get("lu")),
                         (CL, sy.get("cl"))):
            for i, v in enumerate((src or [])[:len(vec)]):
                vec[i] += v or 0
        if sy.get("ab"):
            for i, v in enumerate(sy["ab"][:4]):
                AB[i] += v or 0
            ab_r += sum(sy.get("r") or [])
            ab_g += 1
        pi = sy.get("pi") or []
        for i in range(0, len(pi) - 1, 2):
            pistol[pi[i]] += 1
            armor[1] += 1
            armor[0] += pi[i + 1] or 0
        geo = _style_geo(row.get("map"))
        if geo:
            for s, x, y in _style_triples(sy.get("e") or [], 3):
                if s == 1:
                    f = _style_fwd(geo, x * STYLE_POS_Q, y * STYLE_POS_Q)
                    if f is not None:
                        fwd[1] += 1
                        fwd[0] += f > STYLE_FWD
    rounds = sum(R)
    ow, ol = O[0] + O[2] + O[4], O[1] + O[3] + O[5]
    maps = collections.Counter(str(r.get("map") or "").lower() for r in rows if r.get("map"))
    g = {"games": len(use), "rounds": rounds, "atk": R[0], "def": R[1],
         "open": {"rate": _style_pct(ow + ol, rounds), "win": _style_pct(ow, ow + ol), "first": _style_pct(ol, rounds),
                  "n": ow + ol, "atk": _style_pct(O[0] + O[1], R[0]), "def": _style_pct(O[2] + O[3], R[1])},
         "trade": {"traded": _style_pct(TR[1], TR[0]), "deaths": TR[0], "trades": _style_pct(TR[3], TR[2]), "kills": TR[2]},
         "lurk": {"pct": _style_pct(LU[0], LU[1]), "n": LU[1], "open": LU[2], "openWon": LU[3], "openN": LU[4]},
         "push": {"pct": _style_pct(*fwd), "n": fwd[1]},
         "clutch": {"won": CL[0], "n": CL[1]},
         "util": round((AB[0] + AB[1] + AB[2]) / float(ab_r), 2) if ab_r else None,
         "ult": round(AB[3] / float(ab_g), 1) if ab_g else None,
         "pistol": ({"w": pistol.most_common(1)[0][0], "n": pistol.most_common(1)[0][1], "of": armor[1],
                     "armor": _style_pct(armor[0], armor[1])} if armor[1] else None),
         "mapGames": [[k, v] for k, v in maps.most_common(8)]}
    m = None
    if cur_map:
        m = _style_map_part(rows, cur_map, full)
        g["map"] = dict(m, path=cur_map)
    if full:
        g["maps"] = {}
        for path, _ in maps.most_common(6):
            g["maps"][path] = m if (m is not None and path == cur_map) else _style_map_part(rows, path, True)
    g["tags"] = _style_tags(g, m)
    return g


def _style_summary(puuid, cur_map=None, full=False):
    cur_map = str(cur_map or "").lower()
    key = (puuid, cur_map, bool(full))
    gen, vat = _style_state["gen"], _vapi.get("at")
    with _style_lock:
        hit = _style_cache.get(key)
    if hit and hit[0] == gen and hit[1] == vat:
        return hit[2]
    out = _style_build(_style_rows(puuid), cur_map, full)
    with _style_lock:
        _cache_put(_style_cache, key, (gen, vat, out), 120)
    return out


def _style_cur_map():
    """Riot-Kartenpfad des laufenden Matches (Agentenauswahl oder Match), sonst ""."""
    st, mid = _game.get("state"), _game.get("matchId")
    if not mid or st not in ("PREGAME", "INGAME"):
        return ""
    if _game_roster.get("match") == mid and _game_roster.get("map"):
        return str(_game_roster["map"]).lower()
    d = _pregame_cache.get("data") or {}
    if isinstance(d, dict) and d.get("matchId") == mid:
        return str(d.get("map") or "").lower()
    return ""


def _style_upgrade_ids(puuid):
    """IDs aus "Letzte 5", deren Kurzfassung noch von vor 2.7.0 ist (ohne "sy") - in einem Spielstil-Modus."""
    with _cache_lock:
        hit = _stats_cache.get("%s:5" % puuid)
        out = []
        for m in ((hit[1] or {}).get("matches") or []) if hit else []:
            mid = m.get("matchId")
            dg = _match_cache.get(mid) if mid else None
            row = ((dg or {}).get("rows") or {}).get(puuid) if isinstance(dg, dict) else None
            if isinstance(row, dict) and "sy" not in row and row.get("queue") in STYLE_QUEUES:
                out.append(mid)
    return out[:STYLE_UPGRADE_MAX]


def _style_map_ids(puuid, path):
    """Phase 2: Matches auf der aktuellen Karte aus dem schon geholten Verlauf (20 Eintraege, keine neue Anfrage)."""
    have = [r for r in _style_rows(puuid) if str(r.get("map") or "").lower() == path]
    need = STYLE_MAP_WANT - len(have)
    if need <= 0:
        return []
    with _cache_lock:
        hit = _hist_cache.get(puuid)
    items = hit[1].get("items") if (hit and isinstance(hit[1], dict)) else None
    if not items:
        return []
    have_ids = {r.get("matchId") for r in have}
    cand = [(e["id"], e.get("t") or 0) for e in items
            if e.get("m") == path and (e.get("q") in STYLE_QUEUES or (not e.get("q") and e.get("c")))
            and e["id"] not in have_ids]
    return _hist_still_there(cand, time.time())[:need]


def _style_more_for(puuid, path=None, upgrade=False):
    """Fehlende Spielstil-Daten im Hintergrund nachladen (nur match-details, je Match einmal). True = laeuft noch.
    path = Karte des laufenden Matches (Phase 2), upgrade = alte Kurzfassungen der "Letzte 5" neu holen."""
    mid = _game.get("matchId") or "-"
    if path and path != _style_cur_map():
        path = None
    if not path and not upgrade:
        return False
    key = (puuid, path or "")
    with _style_lock:
        if _style_more["match"] != mid:
            _style_more.update(match=mid, done=set(), pending=set())
        if key in _style_more["pending"]:
            return True
        if key in _style_more["done"]:
            return False
    ids = _style_upgrade_ids(puuid)
    if path:
        ids += [i for i in _style_map_ids(puuid, path) if i not in ids]
    if not ids:
        if path and _hist_cache.get(puuid):
            with _style_lock:
                _style_more["done"].add(key)     # Verlauf da, nichts auf dieser Karte -> nicht dauernd neu pruefen
        return False
    with _style_lock:
        _style_more["pending"].add(key)
    _style_pool.submit(_style_more_run, puuid, key, ids)
    return True


def _style_quiet(limit=90.0):
    """Erst wenn "Letzte 5" und Party-Erkennung durch sind - der Spielstil ist das Unwichtigste beim Matchstart."""
    end = time.time() + limit
    while time.time() < end:
        with _inflight_lock:
            busy = any(isinstance(k, tuple) and k and k[0] == "stats" for k in _inflight)
        if not busy and _pd_party["n"] <= 0:
            return
        time.sleep(0.5)


@_bulk_priority
def _style_more_run(puuid, key, ids):
    try:
        _style_quiet()
        for mid in ids:
            if _pd_bulk_paused():
                break
            with _cache_lock:
                dg = _match_cache.get(mid)
            row = ((dg or {}).get("rows") or {}).get(puuid) if isinstance(dg, dict) else None
            if isinstance(row, dict) and "sy" in row:
                continue                        # inzwischen schon da (anderer Spieler desselben Matches)
            try:
                if dg is not None:
                    _single_flight(("match", mid), lambda m=mid: _match_details_fetch(m, force=True))
                    _style_more["upgraded"] += 1
                else:
                    _match_details(mid)
                    _style_more["fetched"] += 1
            except Exception:
                pass
    finally:
        with _style_lock:
            _style_more["pending"].discard(key)
            _style_more["done"].add(key)
        _style_state["gen"] += 1


def _style_prefetch(puuids):
    """Nach dem Vorladen (_prefetch_run): Karten-Matches fuer alle Spieler - auch ohne offene Seite (Spiel-Overlay)."""
    path = _style_cur_map()
    for pu in puuids or ():
        try:
            _style_more_for(pu, path, upgrade=True)
        except Exception:
            pass


def style_data(puuids, cur_map=None, full=False):
    """/api/style: Spielstil je Spieler aus dem, was lokal liegt. pending = im Hintergrund kommt noch etwas."""
    cur_map = str(cur_map or "").lower() or None
    # Callouts/Minimap (valorant-api.com) lud bis 2.8.0-dev4 nur das Spiel-Overlay -> ohne Overlay/Match
    # zeigte "Positionen pro Map" keine Karte und ueberall "-" (Nutzermeldung 2026-12-12)
    _vapi_ensure()
    maps_wait = not _vapi.get("maps") and time.time() - (_vapi.get("fail") or 0) >= 60
    out = {}
    for pu in puuids:
        s = dict(_style_summary(pu, cur_map, full))
        try:
            s["pending"] = _style_more_for(pu, cur_map, upgrade=bool(full) or bool(cur_map))
        except Exception:
            s["pending"] = False
        if maps_wait and (full or cur_map):
            s["pending"] = True
        out[pu] = s
    return out


def _extract(match, puuid):
    """Zieht die Werte eines Spielers aus einem Match-Details-Objekt."""
    me = None
    for p in match.get("players") or []:
        if p.get("subject") == puuid:
            me = p
            break
    if not me:
        return None

    st = me.get("stats") or {}
    rounds = st.get("roundsPlayed") or 0
    head = body = leg = 0
    dmg = 0
    first_kills = 0
    multi_kills = 0
    plants = defuses = 0
    wk, wb, prim = {}, {}, 0      # Waffen-Crutch (2.6.5): Kills / Kaufrunden je Gruppe, Runden mit Primaerwaffe

    for rnd in match.get("roundResults") or []:
        best_time = None
        for ps in rnd.get("playerStats") or []:
            if ps.get("subject") == puuid:
                w = str((ps.get("economy") or {}).get("weapon") or "").lower()
                if w and w not in SIDEARM_UUIDS:
                    prim += 1
                    g = CRUTCH_WEAPONS.get(w)
                    if g:
                        wb[g] = wb.get(g, 0) + 1
                for k in ps.get("kills") or []:
                    fd = k.get("finishingDamage") or {}
                    if fd.get("damageType") == "Weapon" and (k.get("killer") or puuid) == puuid:
                        g = CRUTCH_WEAPONS.get(str(fd.get("damageItem") or "").lower())
                        if g:
                            wk[g] = wk.get(g, 0) + 1
            for d in ps.get("damage") or []:
                if ps.get("subject") == puuid:
                    head += d.get("headshots") or 0
                    body += d.get("bodyshots") or 0
                    leg += d.get("legshots") or 0
                    dmg += d.get("damage") or 0
            for k in ps.get("kills") or []:
                # Feldname je nach API-Fassung: roundTime (aktuell) bzw. der lange Name
                t = k.get("roundTime")
                if t is None:
                    t = k.get("timeSinceRoundStartMillis")
                if t is not None and (best_time is None or t < best_time[0]):
                    best_time = (t, k.get("killer") or ps.get("subject"))
            if ps.get("subject") == puuid and len(ps.get("kills") or []) >= 3:
                multi_kills += 1
        if best_time and best_time[1] == puuid:
            first_kills += 1
        if rnd.get("bombPlanter") == puuid:
            plants += 1
        if rnd.get("bombDefuser") == puuid:
            defuses += 1

    shots = head + body + leg
    # Drei Zustaende statt nur True/False: wenn KEIN Team als Sieger markiert
    # ist, war es ein Unentschieden (kommt in VALORANT selten, aber
    # tatsaechlich vor) - vorher landete das faelschlich als "won=False",
    # also ununterscheidbar von einer echten Niederlage.
    teams = match.get("teams") or []
    won = None
    my_team_won = None
    for t in teams:
        if t.get("teamId") == me.get("teamId"):
            my_team_won = t.get("won")
            break
    if my_team_won:
        won = True
    elif any(t.get("won") for t in teams):
        won = False
    elif teams:
        won = "draw"
    info = match.get("matchInfo") or {}

    return {
        "matchId": info.get("matchId"),
        "map": info.get("mapId"),
        "queue": info.get("queueID") or info.get("queueId"),
        "startedAt": info.get("gameStartMillis"),
        "kills": st.get("kills") or 0,
        "deaths": st.get("deaths") or 0,
        "assists": st.get("assists") or 0,
        "score": st.get("score") or 0,
        "rounds": rounds,
        "won": won,
        "agent": me.get("characterId"),
        "tier": me.get("competitiveTier"),
        "headshots": head, "bodyshots": body, "legshots": leg,
        "hsPercent": round(head / shots * 100, 1) if shots else None,
        "damage": dmg,
        "adr": round(dmg / rounds, 1) if rounds else None,
        "acs": round((st.get("score") or 0) / rounds, 1) if rounds else None,
        "kd": round((st.get("kills") or 0) / (st.get("deaths") or 1), 2),
        "kda": round(((st.get("kills") or 0) + (st.get("assists") or 0))
                     / (st.get("deaths") or 1), 2),
        "firstKills": first_kills,
        "multiKills": multi_kills,
        "plants": plants,
        "defuses": defuses,
        "wk": wk, "wb": wb, "pr": prim,
    }


# Nach Matchende: "Letzte 5" der Spieler dieses Matches sind ueberholt. Bis 2.5.7 galt der Stand von
# vor dem Match noch STATS_TTL (5 Min.) weiter, die Seite zeigte ihn sogar bis F5 (eigene Kachel, Party).
# Riot fuehrt das Match oft erst ein paar Sekunden spaeter - solange es fehlt, wird kurz erneut gefragt.
STATS_AFTER_MAX = 600
STATS_AFTER_RETRY = 30
_stats_after = {"mid": None, "at": 0.0, "puuids": frozenset()}


def _stats_after_match(mid, now):
    roster = _game_roster if _game_roster.get("match") == mid else {}
    ids = frozenset(p.get("puuid") for p in (roster.get("players") or []) if p.get("puuid"))
    me = _account.get("puuid")
    if me:
        ids = ids | {me}
    _stats_after.update(mid=mid, at=now, puuids=ids)


def _stats_outdated(puuid, hit, now):
    sa = _stats_after
    if not sa["mid"] or puuid not in sa["puuids"] or now - sa["at"] > STATS_AFTER_MAX:
        return False
    if hit[0] < sa["at"]:
        return True                     # vor dem Matchende geholt
    has = any((m or {}).get("matchId") == sa["mid"] for m in (hit[1].get("matches") or []))
    return not has and now - hit[0] > STATS_AFTER_RETRY


def player_stats(puuid, count=1, season=True):
    """Letzte `count` Matches eines Spielers, plus Summe darueber.

    season=False spart den /mmr-Aufruf fuer die Saison-Bilanz - die
    Spielerkarten brauchen sie nicht (den Rang liefert vry.exe ohnehin), nur
    das Spieler-Fenster (/api/player)."""
    _snapshot_wait()
    key = "%s:%d" % (puuid, count)
    now = time.time()
    with _cache_lock:
        hit = _stats_cache.get(key)
        if (hit and (now - hit[0] < STATS_TTL or _match_current(hit[0])) and (not season or "seasonGames" in hit[1])
                and not _stats_outdated(puuid, hit, now)):
            return hit[1]
    # Laeuft dieselbe Abfrage schon (Vorladen, "meistgespielter Agent", zweites
    # Geraet), auf deren Ergebnis warten statt Riot doppelt zu fragen
    res = _single_flight(("stats", key, season), lambda: _player_stats_fetch(puuid, count, season, key))
    if res is None:
        return {"puuid": puuid, "error": "abgebrochen", "matches": [], "totals": None}
    return res


def _stats_details(ids):
    """({id: Kurzfassung oder None}, lost). lost = KEINES lesbar und mindestens eines davon 404
    (Riot hat es nicht mehr) - dann lohnt es, andere Matches zu waehlen."""
    got = {mid: _match_details(mid) for mid in ids}
    if not ids or any(got.values()):
        return got, False
    now = time.time()
    with _cache_lock:
        lost = any(now - _match_404.get(mid, 0) < MATCH_404_TTL for mid in ids)
    return got, lost


def _player_stats_fetch(puuid, count, season, key):
    now = time.time()
    out = {"puuid": puuid, "matches": [], "totals": None}
    incomplete = False
    _tl.bulk_denied = False
    try:
        ids = _recent_match_ids(puuid, count)
        if ids is None or (not ids and (pd_gate_state()["paused"] or _tl.bulk_denied)):
            # None (seit 2.6.7): Verlauf nicht lesbar - bis dahin wurde das als "keine Matches" gemerkt
            return {"puuid": puuid, "error": "riot-ratelimit", "matches": [], "totals": None}
        got, lost = _stats_details(ids)
        if lost:
            # Kein einziges Match lesbar und Riot sagt 404 (zu alt): neu waehlen - _recent_match_ids laesst
            # die verschwundenen jetzt weg und nimmt notfalls die neuesten Matches aller Modi
            again = _recent_match_ids(puuid, count)
            if again and again != ids:
                ids = again
                _hist_flags["gone"] += 1
                got, lost = _stats_details(ids)
        for mid in ids:
            m = got.get(mid)
            if not m:
                incomplete = True
                continue
            row = (m.get("rows") or {}).get(puuid)
            # Frueher wurde hier auf queue=="competitive" gefiltert - das hat den
            # Nicht-Competitive-Fallback in _recent_match_ids() aber wirkungslos
            # gemacht: fuer Spieler ohne Competitive-Historie kamen dort zwar
            # echte Swiftplay/Unrated-Match-IDs zurueck, wurden hier aber sofort
            # wieder verworfen -> "Last 5 Matches" blieb leer statt die
            # tatsaechlich gespielten Modi zu zeigen (Community-Wunsch).
            if row:
                out["matches"].append(row)
    except RiotError as e:
        return {"puuid": puuid, "error": str(e), "matches": [], "totals": None}
    except Exception as e:
        return {"puuid": puuid, "error": "%s: %s" % (type(e).__name__, e),
                "matches": [], "totals": None}

    if out["matches"]:
        s = lambda f: sum(m.get(f) or 0 for m in out["matches"])
        rounds, shots = s("rounds"), s("headshots") + s("bodyshots") + s("legshots")
        wins = sum(1 for m in out["matches"] if m.get("won") is True)
        draws = sum(1 for m in out["matches"] if m.get("won") == "draw")
        out["totals"] = {
            "games": len(out["matches"]),
            "kills": s("kills"), "deaths": s("deaths"), "assists": s("assists"),
            "rounds": rounds,
            "kd": round(s("kills") / (s("deaths") or 1), 2),
            "kda": round((s("kills") + s("assists")) / (s("deaths") or 1), 2),
            "hsPercent": round(s("headshots") / shots * 100, 1) if shots else None,
            "adr": round(s("damage") / rounds, 1) if rounds else None,
            "acs": round(s("score") / rounds, 1) if rounds else None,
            "wins": wins, "draws": draws, "losses": len(out["matches"]) - wins - draws,
            "firstKills": s("firstKills"), "multiKills": s("multiKills"),
            "plants": s("plants"), "defuses": s("defuses"),
        }
        out["weapons"] = _crutch_summary(out["matches"])

    # Sieg-/Match-Bilanz der LAUFENDEN Season (Riot-eigene Zaehlung, nicht
    # aus den oben abgerufenen `count` Matches hergeleitet - kann also mehr
    # Spiele umfassen als die Stichprobe oben je zeigt).
    if season:
        try:
            sm = mmr_summary(puuid)
            out["seasonWins"] = sm.get("seasonWins")
            out["seasonGames"] = sm.get("seasonGames")
        except Exception:
            out["seasonWins"] = None
            out["seasonGames"] = None

    if incomplete and (pd_gate_state()["paused"] or _tl.bulk_denied):
        out["error"] = "riot-ratelimit"      # Teilstand anzeigen, aber nicht cachen
        return out
    with _cache_lock:
        _cache_put(_stats_cache, key, (now, out))
    return out


@_bulk_priority
def card_data(puuid):
    """Was die Spielerkarte braucht: Punktreihe (inkl. gespieltem Agent pro
    Match) + letztes Match fuer HS/KD-Luecken.

    Nutzt player_stats() fuer die "Last 5 Matches"-Reihe statt der frueheren,
    guenstigeren Abschaetzung (nur Sieg/Niederlage aus dem RR-Vorzeichen,
    kein Agent) - Community-Wunsch: die kleine Punktreihe auf der Karte soll
    den gespielten Agenten je Match zeigen statt nur eine Farbe.
    _match_details() (siehe player_stats/_extract) cacht pro Match dauerhaft
    (ein Match-Ergebnis aendert sich im Nachhinein nie), player_stats() selbst
    5 Minuten - kostet in der Praxis also nur beim allerersten Anblick eines
    neuen Spielers wirklich mehr Riot-Anfragen als vorher, nicht bei jedem
    Poll. Ersetzt auch den bisher separaten player_stats(puuid, 1)-Aufruf
    fuer "last" - der erste der 5 Matches ist exakt dasselbe Match.
    """
    st = player_stats(puuid, 5, season=False)
    matches = st.get("matches") or []
    # id/t seit 2.6.2: die Punkte oeffnen das Match als Analyse
    results = [{"won": m.get("won"), "map": m.get("map"), "agent": m.get("agent"),
                "id": m.get("matchId"), "t": m.get("startedAt")}
               for m in matches]
    # Grundlage für den Smurf-Hinweis (smurfHint() in index.html): NUR
    # Ranked-Matches. player_stats() fällt ohne Ranked-Historie auf alle Modi
    # zurück - Deathmatch & Co. hätten mit ihrer aufgeblähten K/D sonst
    # massenhaft Fehlalarme ausgelöst.
    comp = [m for m in matches if m.get("queue") == "competitive"]
    comp_totals = None
    if comp:
        k, d = sum(m.get("kills") or 0 for m in comp), sum(m.get("deaths") or 0 for m in comp)
        hs = sum(m.get("headshots") or 0 for m in comp)
        shots = hs + sum((m.get("bodyshots") or 0) + (m.get("legshots") or 0) for m in comp)
        comp_totals = {"games": len(comp), "kd": round(k / (d or 1), 2),
                       "hsPercent": round(hs / shots * 100, 1) if shots else None,
                       "wins": sum(1 for m in comp if m.get("won") is True)}
    out = {"puuid": puuid,
           "results": results,
           "last": (matches or [None])[0],
           "rankedTotals": comp_totals,
           "weapons": st.get("weapons")}
    if st.get("error"):
        out["error"] = st["error"]          # Seite versucht es spaeter erneut
    return out


# ============================ Party / Agenten / Loadout / Shop ============================

def party_info():
    auth = get_auth()
    status, p = riot_get("glz", "/parties/v1/players/%s" % auth["puuid"])
    if status != 200 or not p or not p.get("CurrentPartyID"):
        return {"ok": False, "error": "Keine Party gefunden (laeuft VALORANT?)."}
    pid = p["CurrentPartyID"]
    status, party = riot_get("glz", "/parties/v1/parties/%s" % pid)
    if status != 200 or not party:
        return {"ok": False, "error": "Party nicht lesbar (Status %s)." % status}

    members = party.get("Members") or []
    name_map = names_for([m.get("Subject") for m in members])
    out_members = []
    for m in members:
        ident = m.get("PlayerIdentity") or {}
        out_members.append({
            "puuid": m.get("Subject"),
            "name": name_map.get(m.get("Subject")) or "—",
            "owner": bool(m.get("IsOwner")),
            "ready": bool(m.get("IsReady")),
            "tier": m.get("CompetitiveTier"),
            "level": ident.get("AccountLevel"),
            "card": ident.get("PlayerCardID"),
            "me": m.get("Subject") == auth["puuid"],
        })
    mm = party.get("MatchmakingData") or {}
    return {
        "ok": True,
        "partyId": pid,
        "state": party.get("State"),                      # DEFAULT | MATCHMAKING | ...
        "accessibility": party.get("Accessibility"),      # OPEN | CLOSED
        "queue": mm.get("QueueID"),
        "eligibleQueues": party.get("EligibleQueues") or [],
        "queueTime": party.get("EstimatedQueueTimeSeconds"),
        "members": out_members,
    }


# ---- Lobby-Karten: Rang, RR und Peak für Party-Mitglieder ----
# vry.exe liest die Party NUR bei einem Zustandswechsel neu (im Log gut zu
# sehen: "new game state" -> "retrieved party members"). Wer im Menü dazukommt,
# taucht darum erst beim nächsten Match auf. Diese Daten kommen direkt von
# Riot und sind deshalb immer aktuell.

_mmr_cache = {}          # puuid -> (Zeitpunkt, Ergebnis)
MMR_TTL = 120
_seasons = {"ts": 0.0, "map": {}, "current_id": None, "previous_id": None}
# Ohne Sperre holen sich mehrere Mitglieder die Tabelle gleichzeitig: Der erste
# Thread setzt den Zeitstempel, der zweite überspringt den Abruf daraufhin und
# liest die noch leere Tabelle — dann fehlt bei einem Spieler die Act-Angabe.
_seasons_lock = threading.Lock()


ROMAN = {"I": 1, "II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6,
         "VII": 7, "VIII": 8, "IX": 9, "X": 10}


def _act_label(season_id):
    """Season-UUID -> Kurzform fuer die Peak-Kachel.

    Riot benennt Acts roemisch ("ACT IV") und hat die Oberkategorie inzwischen
    von "EPISODE 7" auf Jahresnamen wie "V26" umgestellt. Beides wird bedient:
    Episoden werden zu 'e7a3' (die Seite macht daraus "E7 · A3"), alles Neuere
    kommt als "V26 · A4" durch.
    """
    if not season_id:
        return None
    with _seasons_lock:
        _load_seasons()
    return _seasons["map"].get(season_id)


def _load_seasons():
    now = time.time()
    if now - _seasons["ts"] <= 86400:
        return
    _seasons["ts"] = now             # auch bei Fehlschlag nicht dauernd neu holen
    try:
        _, j = _http("https://valorant-api.com/v1/seasons")
        by_id = {s.get("uuid"): s for s in ((j or {}).get("data") or [])}
        out = {}
        # Aktuell laufende Act-Season bestimmen (fuer die Saison-Bilanz,
        # siehe mmr_summary): valorant-api liefert start-/endTime in ISO-8601
        # UTC ("...Z"), ein reiner String-Vergleich reicht dafuer.
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        current_id = None
        acts = {}                     # Act-Season -> (Start, Ende), fuer den vorherigen Act
        for sid, s in by_id.items():
            act = re.match(r"\s*ACT\s+([IVX]+)\s*$", s.get("displayName") or "", re.I)
            if not act:
                continue
            num = ROMAN.get(act.group(1).upper())
            if not num:
                continue
            parent = (by_id.get(s.get("parentUuid")) or {}).get("displayName") or ""
            ep = re.search(r"EPISODE\s*(\d+)", parent, re.I)
            if ep:
                out[sid] = "e%sa%d" % (ep.group(1), num)
            elif parent:
                out[sid] = "%s · A%d" % (parent.strip(), num)
            else:
                out[sid] = "A%d" % num
            start, end = s.get("startTime"), s.get("endTime")
            acts[sid] = (start, end)
            if start and end and start <= now_iso < end:
                current_id = sid
        # Die MMR-Antwort schlüsselt teils nach Competitive-Season statt
        # nach Act — diese Zuordnung fängt beide Schreibweisen ab.
        try:
            _, comp = _http("https://valorant-api.com/v1/seasons/competitive")
            for c in ((comp or {}).get("data") or []):
                label = out.get(c.get("seasonUuid"))
                if label and c.get("uuid"):
                    out.setdefault(c["uuid"], label)
        except Exception:
            pass
        _seasons["map"] = out
        _seasons["current_id"] = current_id
        cur_start = acts.get(current_id, (None, None))[0]
        before = [(e, sid) for sid, (_s, e) in acts.items() if e and cur_start and e <= cur_start]
        _seasons["previous_id"] = max(before)[1] if before else None
    except Exception:
        pass


# Rohantwort von /mmr fuer vry.exe (mmr_raw, /api/mmr-raw, seit 2.6.7): Dienst und vry.exe fragten
# dieselben Spieler je einmal ab - das allein waren ~10 /mmr/-Anfragen je Matchstart zu viel.
# (2.5.4-dev3 hatte das schon einmal, wurde damals nur mangels Live-Test zurueckgenommen.)
_mmr_raw_cache = collections.OrderedDict()   # puuid -> (Zeitpunkt, Antwort)
MMR_RAW_MAX = 40
_mmr_raw_seen = {"match": None}
# Wiedergetroffene Spieler (Rematch, eigene Party): in Agentenauswahl/Match gilt ein Rang
# MMR_REMATCH_TTL statt MMR_TTL - ein Rang aendert sich nur durch ein Competitive-Match, und das
# dauert laenger. Nicht fuer Staende, die vor bzw. kurz nach dem Ende des letzten eigenen
# Competitive-Matches geholt wurden (Riot traegt das neue RR erst nach ein paar Sekunden ein).
MMR_REMATCH_TTL = 600
MMR_SETTLE = 90
_mmr_comp_end = {"ts": 0.0}


def _mmr_fresh(hit, now=None):
    if not hit:
        return False
    now = now or time.time()
    age = now - hit[0]
    if age < MMR_TTL or _match_current(hit[0]):
        return True                  # waehrend eines Matches aendert sich kein Rang
    return (_game.get("state") in ("PREGAME", "INGAME") and age < MMR_REMATCH_TTL
            and hit[0] >= _mmr_comp_end["ts"] + MMR_SETTLE)


def _mmr_after_match(mid, now):
    """Competitive vorbei: Raenge der Mitspieler sind ueberholt. Sonst (Unrated & Co.): sie haben sich
    in diesem Match nicht geaendert - Stand gilt ab jetzt weiter (naechstes Match ohne Anfrage)."""
    roster = _game_roster if _game_roster.get("match") == mid else {}
    queue = str(roster.get("queue") or "").lower()
    if queue == "competitive" or not queue:
        _mmr_comp_end["ts"] = now
        return
    ids = [p.get("puuid") for p in (roster.get("players") or []) if p.get("puuid")]
    with _cache_lock:
        for cache in (_mmr_cache, _mmr_raw_cache):
            for pu in ids:
                hit = cache.get(pu)
                if hit and _match_current(hit[0]):
                    cache[pu] = (now, hit[1])


def _mmr_empty():
    return {"rank": None, "rr": None, "peakRank": None, "peakRankAct": None,
            "seasonWins": None, "seasonGames": None}


# ---- Immortal-Stufen und Radiant (Hotfix 2.7.0.1) ----
# Vor Episode 5 (Ascendant eingefuehrt) endete die Leiter bei 24 = Radiant, 21-23 = Immortal 1-3.
# Der Dienst nahm diese Tiers fuer den Peak bisher unveraendert -> ein alter Radiant stand als
# Immortal 1, ein alter Immortal 3 als Ascendant 3 (vry.exe rechnete schon +3, siehe src/rank.py).
# Act-IDs und die dazugehoerigen Competitive-Season-IDs (die MMR-Antwort schluesselt teils so).
BEFORE_ASCENDANT = frozenset((
    "0df5adb9-4dcb-6899-1306-3e9860661dd3", "3f61c772-4560-cd3f-5d3f-a7ab5abda6b3",
    "0530b9c4-4980-f2ee-df5d-09864cd00542", "46ea6166-4573-1128-9cea-60a15640059b",
    "fcf2c8f4-4324-e50b-2e23-718e4a3ab046", "97b6e739-44cc-ffa7-49ad-398ba502ceb0",
    "ab57ef51-4e59-da91-cc8d-51a5a2b9b8ff", "52e9749a-429b-7060-99fe-4595426a0cf7",
    "71c81c67-4fae-ceb1-844c-aab2bb8710fa", "2a27e5d2-4d30-c9e2-b15a-93b8909a442c",
    "4cb622e1-4244-6da3-7276-8daaf1c01be2", "a16955a5-4ad0-f761-5e9e-389df1c892fb",
    "97b39124-46ce-8b55-8fd1-7cbf7ffe173f", "573f53ac-41a5-3a7d-d9ce-d6a6298e5704",
    "d929bc38-4ab6-7da4-94f0-ee84f8ac141e", "3e47230a-463c-a301-eb7d-67bb60357d4f",
    "808202d6-4f2b-a8ff-1feb-b3a0590ad79f",
    "8d9e3688-470b-c0e0-5b20-ca964d907adb", "6b0f1bc6-4555-2405-9034-c9af64cf1cb1",
    "2b6cbaf0-4b27-7d4f-df4d-1e9f1de4ef96", "9096999b-4caf-9866-cb85-8abb67601a96",
    "994b74c7-454e-ee0a-a3cd-65bff58acf56", "2921a623-4b9b-15ef-5ee4-6db1d30e107a",
    "9cc8f09c-4644-844d-2829-c5b7766d3f41", "3c0c59e8-406c-7af1-78e3-36bd58ce8d3d",
    "49e26cb8-4937-c379-c402-988dbc1f8cff", "7125330f-4552-ee82-4d1d-3bb4324778e4",
    "f8d6dfa1-4585-733f-7fc4-d3a4a477398a", "66f974b9-43d7-fbaf-9e76-64bc56feecc1",
    "97ad1b77-4aa5-e0dc-ad38-fbb660b3ed31", "7c5b1011-41e1-0581-932d-93838c65e7f7",
    "fd37f707-4fb5-60c8-54de-ebb8f0f36bec", "b52750ee-4c9f-5b6e-e0bb-ea891e82f2f0",
    "1f0adf91-4422-9263-6ff3-ca9874dbf3ff",
))

# Immortal 1-3 haengen am RR (Nutzer 2026-11-29: "ab 100rr ist immo2 und ab 200rr ist immo 3"),
# Radiant an der Top-500-Grenze der Region. Riots Tier in der MMR-Antwort ist der Stand nach dem
# letzten Match und kann danebenliegen. Die echten Grenzen liefert die Bestenliste (tierDetails,
# Riot aendert sie je Region/Act); ohne sie gelten diese Werte, Radiant dann nur, wenn Riot 27 meldet.
IMMO_RR_FALLBACK = {25: 100, 26: 200}
IMMO_TTL = 1800
IMMO_FAIL_TTL = 600
_immo = {"key": None, "ts": 0.0, "thr": None}
_immo_lock = threading.Lock()


def _old_tier(sid, tier):
    """Tier eines Acts vor Episode 5 in die heutige Leiter umrechnen (21-24 -> 24-27)."""
    tier = int(tier or 0)
    return tier + 3 if sid in BEFORE_ASCENDANT and tier > 20 else tier


def _immo_parse(j):
    """tierDetails der Bestenliste -> {24: 0, 25: 100, 26: 200, 27: 4xx} (nur gueltige Zahlen)."""
    out = {}
    det = (j or {}).get("tierDetails") if isinstance(j, dict) else None
    for k, v in (det or {}).items():
        try:
            tier, thr = int(k), (v or {}).get("rankedRatingThreshold")
        except (TypeError, ValueError, AttributeError):
            continue
        if 24 <= tier <= 27 and isinstance(thr, (int, float)) and thr >= 0:
            out[tier] = int(thr)
    if 27 not in out and isinstance((j or {}).get("topTierRRThreshold"), (int, float)):
        out[27] = int(j["topTierRRThreshold"])
    return out or None


def _immo_thresholds(season_id):
    """RR-Grenzen der Immortal-Stufen/Radiant im aktuellen Act und in der eigenen Region.
    Eine Anfrage je IMMO_TTL (nur wenn ueberhaupt ein Immortal+ auftaucht), ueber die pd-Bremse."""
    if not season_id:
        return None
    try:
        auth = get_auth()
    except Exception:
        return None
    region = str(auth.get("pod") or auth.get("shard") or "").split("-")[0]
    if not region:
        return None
    key = (region, season_id)
    with _immo_lock:
        now = time.time()
        if _immo["key"] == key and now - _immo["ts"] < (IMMO_TTL if _immo["thr"] else IMMO_FAIL_TTL):
            return _immo["thr"]
        _immo.update(key=key, ts=now, thr=None)      # auch bei Fehlschlag nicht dauernd fragen
    thr = None
    try:
        status, j = riot_get("pd", "/mmr/v1/leaderboards/affinity/%s/queue/competitive/season/%s"
                                   "?startIndex=0&size=1" % (region, season_id))
        if status == 200:
            thr = _immo_parse(j)
    except Exception:
        thr = None
    with _immo_lock:
        if _immo["key"] == key:
            _immo["thr"] = thr
    return thr


def _immo_cached():
    """Zuletzt geholte Grenzen fuer vry.exe (/api/mmr-raw) - ohne neue Anfrage."""
    with _immo_lock:
        key, thr = _immo["key"], _immo["thr"]
    if not key or not thr:
        return None
    return {"season": key[1], "thr": {str(k): v for k, v in thr.items()}}


def _immo_tier(tier, rr, thr=None):
    """Riots Tier eines Immortal+-Spielers anhand des RR korrigieren. Unter Immortal unveraendert."""
    try:
        tier = int(tier or 0)
    except (TypeError, ValueError):
        return tier
    if tier < 24 or not isinstance(rr, (int, float)):
        return tier
    limits = dict(IMMO_RR_FALLBACK)
    if thr:
        limits.update({t: v for t, v in thr.items() if t in (25, 26, 27)})
    if limits.get(27):
        if rr >= limits[27]:
            return 27
    elif tier >= 27:
        return 27                    # keine Radiant-Grenze bekannt: Riot glauben
    if rr >= limits.get(26, 200):
        return 26
    if rr >= limits.get(25, 100):
        return 25
    return 24


def mmr_summary(puuid):
    """Aktueller Rang + RR + hoechster je erreichter Rang + Saison-Bilanz eines Spielers."""
    _snapshot_wait()
    with _cache_lock:
        hit = _mmr_cache.get(puuid)
    if _mmr_fresh(hit):
        return hit[1]
    res = _single_flight(("mmr", puuid), lambda: _mmr_fetch(puuid))
    return res if res is not None else _mmr_empty()


def mmr_raw(puuid):
    """Rohantwort von /mmr/v1/players/<puuid> (fuer vry.exe) oder None."""
    _snapshot_wait()
    with _cache_lock:
        hit = _mmr_raw_cache.get(puuid)
    if not _mmr_fresh(hit):
        _single_flight(("mmr", puuid), lambda: _mmr_fetch(puuid, need_raw=True))
        with _cache_lock:
            hit = _mmr_raw_cache.get(puuid)
    return hit[1] if _mmr_fresh(hit) else None


def _mmr_fetch(puuid, need_raw=False):
    with _cache_lock:                # kam evtl. gerade erst herein
        hit = _mmr_cache.get(puuid)
        raw = _mmr_raw_cache.get(puuid)
    if _mmr_fresh(hit) and (not need_raw or _mmr_fresh(raw)):
        return hit[1]
    now = time.time()
    out = _mmr_empty()
    try:
        status, j = riot_get("pd", "/mmr/v1/players/%s" % puuid)
    except Exception:
        return out                   # nicht cachen, beim naechsten Mal erneut
    if status != 200 or not j:
        return out                   # dito (Rate-Limit/Pause, Token) - nicht 2 Minuten "kein Rang"
    with _cache_lock:
        _cache_put(_mmr_raw_cache, puuid, (now, j), MMR_RAW_MAX)
    if status == 200 and j:
        last = j.get("LatestCompetitiveUpdate") or {}
        seasons = (((j.get("QueueSkills") or {}).get("competitive") or {})
                   .get("SeasonalInfoBySeasonID") or {})
        # Rang wie in vry.exe: aktueller Act; ohne Spiel im neuen Act der des
        # vorherigen (Riot uebernimmt ihn). Bis 2.4.9 kam hier immer der Stand
        # des letzten Competitive-Spiels, egal wie alt - die Lobby zeigte so
        # einen Rang, waehrend das Match (vry.exe) im neuen Act 0 zeigte.
        with _seasons_lock:
            _load_seasons()
        cur, prev = _seasons.get("current_id"), _seasons.get("previous_id")

        def act_rank(sid):
            info = seasons.get(sid) if sid else None
            if isinstance(info, dict) and (info.get("CompetitiveTier") or 0) > 2:
                return info.get("CompetitiveTier"), info.get("RankedRating")
            return None

        ranked = act_rank(cur) or act_rank(prev)
        if ranked:
            out["rank"], out["rr"] = ranked
            out["rankCarried"] = not act_rank(cur)
            if (out["rank"] or 0) >= 24:
                # Immortal-Stufe aus dem RR, Grenzen der Bestenliste nur fuer den laufenden Act
                thr = None if out["rankCarried"] else _immo_thresholds(cur)
                out["rank"] = _immo_tier(out["rank"], out["rr"], thr)
        elif last.get("TierAfterUpdate") is not None and (
                not cur or last.get("SeasonID") in (cur, prev)):
            # Seasons nicht ladbar oder anders verschluesselt: wie bisher
            out["rank"] = _immo_tier(last.get("TierAfterUpdate"), last.get("RankedRatingAfterUpdate"))
            out["rr"] = last.get("RankedRatingAfterUpdate")
        best_tier, best_season = 0, None
        for sid, info in seasons.items():
            if not isinstance(info, dict):
                continue
            # WinsByTier verrät den höchsten Tier DER Act — CompetitiveTier
            # allein ist nur der Stand am Act-Ende und liegt oft darunter.
            # Acts vor Episode 5 in die heutige Leiter umrechnen (alter Radiant = 24 -> 27).
            tiers = [_old_tier(sid, t) for t in (info.get("WinsByTier") or {}) if str(t).isdigit()]
            tier = max(tiers + [_old_tier(sid, info.get("CompetitiveTier") or 0)])
            if tier > best_tier:
                best_tier, best_season = tier, sid
        # Peak nie unter dem aktuellen (korrigierten) Rang
        if isinstance(out.get("rank"), int) and out["rank"] > best_tier:
            best_tier, best_season = out["rank"], (prev if out.get("rankCarried") else cur)
        if best_tier:
            out["peakRank"] = best_tier
            out["peakRankAct"] = _act_label(best_season)

        # Sieg-/Match-Bilanz der AKTUELL laufenden Act-Season (nicht zu
        # verwechseln mit peakRank oben, das ist der hoechste JE erreichte
        # Rang ueber alle Seasons hinweg).
        with _seasons_lock:
            _load_seasons()
        current_id = _seasons.get("current_id")
        current_info = seasons.get(current_id) if current_id else None
        if isinstance(current_info, dict):
            out["seasonWins"] = current_info.get("NumberOfWinsWithPlacements")
            out["seasonGames"] = current_info.get("NumberOfGames")
    with _cache_lock:
        _cache_put(_mmr_cache, puuid, (now, out))
    return out


_agent_history_cache = {}   # puuid -> (Zeitpunkt, Ergebnis)
AGENT_HISTORY_TTL = 6 * 3600   # 6h - der Hauptagent eines Spielers aendert sich nicht minuetlich
AGENT_HISTORY_MATCHES = 3      # bewusst knapp: jedes Match kostet einen eigenen Match-Details-Aufruf


def mmr_summary_nonblocking(puuid):
    """Fuer /api/pregame: gecachter Rang sofort (sonst {}), Abfrage im Hintergrund."""
    with _cache_lock:
        hit = _mmr_cache.get(puuid)
    if _mmr_fresh(hit):
        return hit[1]
    _in_background("mmr", [puuid], lambda ids: [mmr_summary(u) for u in ids])
    return {}


@_bulk_priority
def most_played_agent(puuid):
    """Meistgespielter Agent der letzten paar Matches - Idee aus der Community:
    schon in der Agentenauswahl einen groben Hinweis geben, was ein Spieler
    (vor allem ein Gegner) tendenziell spielt.

    Nutzt seit 2.4.4 dieselben Daten wie die "Letzte 5 Matches"-Reihe der
    Spielerkarte (player_stats), statt eigene Match-Details zu holen - beim
    Matchstart sind die fuer Gegner ohnehin gleich danach dran. Liefert None,
    sobald irgendetwas fehlschlaegt - nie ein Grund, die restliche Anzeige zu
    verzoegern oder abzubrechen.
    """
    _snapshot_wait()
    now = time.time()
    with _cache_lock:
        hit = _agent_history_cache.get(puuid)
        if hit and now - hit[0] < AGENT_HISTORY_TTL:
            return hit[1]

    result = None
    try:
        st = player_stats(puuid, 5, season=False)
        if st.get("error"):
            return None                     # nicht cachen, spaeter erneut
        matches = (st.get("matches") or [])[:AGENT_HISTORY_MATCHES]
        counts = {}
        for m in matches:
            cid = m.get("agent")
            if cid:
                counts[cid] = counts.get(cid, 0) + 1
        if counts:
            best = max(counts, key=counts.get)
            result = {"agent": best, "count": counts[best], "games": len(matches)}
    except Exception:
        result = None

    with _cache_lock:
        _cache_put(_agent_history_cache, puuid, (now, result))
    return result


_agent_history_pending = set()
_agent_history_pending_lock = threading.Lock()


def most_played_agent_nonblocking(puuid):
    """Nicht-blockierende Fassung fuer die Agentenauswahl: liefert sofort den
    gecachten Stand (oder None, wenn noch nichts bekannt ist), statt Rang und
    Skins in _pregame_loadouts_enemies auf bis zu vier zusaetzliche
    Riot-Aufrufe pro Spieler warten zu lassen. Stoesst hoechstens einmal pro
    Puuid eine Hintergrundberechnung an; der naechste 1s-Poll von
    /api/pregame zeigt das Ergebnis von selbst, sobald es da ist.
    """
    now = time.time()
    with _cache_lock:
        hit = _agent_history_cache.get(puuid)
        if hit and now - hit[0] < AGENT_HISTORY_TTL:
            return hit[1]
    with _agent_history_pending_lock:
        if puuid in _agent_history_pending:
            return None
        _agent_history_pending.add(puuid)

    def _compute():
        try:
            most_played_agent(puuid)   # schreibt sein Ergebnis selbst in _agent_history_cache
        finally:
            with _agent_history_pending_lock:
                _agent_history_pending.discard(puuid)

    threading.Thread(target=_compute, daemon=True).start()
    return None


def lobby_info():
    """Party-Info wie /api/party, aber mit allem, was eine Lobby-Karte braucht."""
    info = party_info()
    if not info.get("ok"):
        return info
    members = info.get("members") or []
    ids = [m["puuid"] for m in members if m.get("puuid")]
    ranks = dict(zip(ids, _pool.map(mmr_summary, ids))) if ids else {}
    out = []
    for m in members:
        r = ranks.get(m.get("puuid")) or {}
        rank = r.get("rank")
        out.append(dict(m,
                        # CompetitiveTier der Party als Rückfall, falls die
                        # MMR-Abfrage nichts hergibt (neue Accounts, Aussetzer)
                        rank=rank if rank is not None else m.get("tier"),
                        rr=r.get("rr"),
                        peakRank=r.get("peakRank"),
                        peakRankAct=r.get("peakRankAct"), rankCarried=bool(r.get("rankCarried"))))
    return dict(info, members=out)


def _party_id():
    auth = get_auth()
    status, p = riot_get("glz", "/parties/v1/players/%s" % auth["puuid"])
    if status != 200 or not p:
        return None
    return p.get("CurrentPartyID")


def party_action(action, payload):
    auth = get_auth()
    pid = _party_id()
    if not pid:
        return {"ok": False, "error": "Keine Party gefunden."}

    if action == "queue":
        q = (payload or {}).get("queue")
        if not q:
            return {"ok": False, "error": "Kein Modus angegeben."}
        status, _ = riot_post("glz", "/parties/v1/parties/%s/queue" % pid,
                              json.dumps({"queueID": q}))
    elif action == "start":
        status, _ = riot_post("glz", "/parties/v1/parties/%s/matchmaking/join" % pid)
    elif action == "stop":
        status, _ = riot_post("glz", "/parties/v1/parties/%s/matchmaking/leave" % pid)
    elif action == "ready":
        val = bool((payload or {}).get("ready", True))
        status, _ = riot_post("glz", "/parties/v1/parties/%s/members/%s/setReady"
                              % (pid, auth["puuid"]), json.dumps({"ready": val}))
    elif action == "access":
        openp = bool((payload or {}).get("open"))
        status, _ = riot_post("glz", "/parties/v1/parties/%s/accessibility" % pid,
                              json.dumps({"accessibility": "OPEN" if openp else "CLOSED"}))
    elif action == "leave":
        status, _ = riot_post("glz", "/parties/v1/players/%s/leaveparty" % auth["puuid"])
    else:
        return {"ok": False, "error": "Unbekannte Aktion."}

    if status in (200, 204):
        return {"ok": True}
    return {"ok": False, "error": "Riot lehnte ab (Status %s)." % status}


def pick_agent(mid, kind, agent_id):
    """Hovern/Sperren in einer BEKANNTEN Agentenauswahl -> (ok, Fehlertext).

    Bewusst mit ausdruecklicher Match-ID: Der Instalock kennt die frische ID
    und darf nicht ueber den 60-Sekunden-Cache in ein altes Match greifen.
    """
    status, _ = riot_post("glz", "/pregame/v1/matches/%s/%s/%s" % (mid, kind, agent_id))
    if status in (200, 204):
        _pregame_invalidate()   # eigene Wahl sofort sichtbar machen
        return True, ""
    if status == 400:
        return False, ("Agent nicht waehlbar (gesperrt, nicht freigeschaltet "
                       "oder Auswahl vorbei).")
    return False, "Riot lehnte ab (Status %s)." % status


def agent_action(kind, agent_id):
    """kind: 'select' (nur hovern) oder 'lock' (fest waehlen).

    Beides erst MANUAL_LOCK_MIN nach Beginn der Auswahl - dieselbe Schutzzeit wie
    beim Instalock, sonst waere das Overlay/Handy ein Sofort-Pick-Tool (Nutzerwunsch
    2.5.4-dev6: auch Hovern). Dafuer immer mit frischer ID: Nach einem Dodge zaehlt
    die neue Auswahl ab ihrem Beginn, nicht die alte aus dem 60-s-Cache."""
    if not agent_id:
        return {"ok": False, "error": "Kein Agent angegeben."}
    mid = pregame_match_id(force=True)
    if not mid:
        return {"ok": False, "error": "Gerade keine Agentenauswahl aktiv."}
    wait = manual_lock_wait(mid)
    if 0 < wait <= MANUAL_LOCK_GRACE:
        time.sleep(wait)            # Knopf und Dienst-Uhr laufen nicht auf die Zehntel gleich
    elif wait > 0:
        return {"ok": False, "code": "lock-too-early", "wait": round(wait, 1),
                "error": "Agent waehlen geht erst %d s nach Beginn der Agentenauswahl (noch %d s)."
                         % (MANUAL_LOCK_MIN, math.ceil(wait))}
    ok, err = pick_agent(mid, kind, agent_id)
    return {"ok": True} if ok else {"ok": False, "error": err}


def get_loadout(cached=False):
    """Aktuelles Loadout. cached=True (Vorladen der Seite): der gemerkte Stand, wenn
    es einen gibt - die Seite holt beim Oeffnen des Reiters ohnehin frisch."""
    auth = get_auth()
    ts, old = acct_cached(auth["puuid"], "loadout")
    if cached and old:
        return dict(old, ok=True, cached=True, age=int(time.time() - ts),
                    accountLevel=(_own_level_cache.get(auth["puuid"]) or (0, None))[1])
    status, j = riot_get("pd", "/personalization/v3/players/%s/playerloadout" % auth["puuid"])
    if (status != 200 or not j) and old:
        return dict(old, ok=True, stale=True, age=int(time.time() - ts),   # Riot zickt -> letzter Stand
                    accountLevel=(_own_level_cache.get(auth["puuid"]) or (0, None))[1])
    if status != 200 or not j:
        # Riot schickt bei einer Ablehnung meist einen JSON-Body mit
        # errorCode/message mit - der wurde bisher verworfen, sodass ein
        # Fehler nur als bedeutungsloser Status-Code sichtbar war.
        detail = None
        if isinstance(j, dict):
            detail = j.get("message") or j.get("errorCode")
        msg = "Loadout nicht lesbar (Status %s)." % status
        if detail:
            msg += " " + str(detail)
        return {"ok": False, "error": msg}
    acct_store(auth["puuid"], "loadout", j)
    return dict(j, ok=True, accountLevel=_own_account_level(auth["puuid"]))


_own_level_cache = {}


def _own_account_level(puuid):
    """Eigenes Kontolevel fuer die Spielerkarte im Skins-Reiter (Identity.AccountLevel liefert Riot seit 2026 als 0,
    am PC gesehen). pd /account-xp, hoechstens alle 15 Min. je Konto, Fehler = None."""
    hit = _own_level_cache.get(puuid)
    if hit and time.time() - hit[0] < 900:
        return hit[1]
    lvl = None
    try:
        status, j = riot_get("pd", "/account-xp/v1/players/%s" % puuid)
        if status == 200 and isinstance(j, dict):
            lvl = ((j.get("Progress") or {}).get("Level")) or None
    except Exception:
        lvl = None
    _own_level_cache[puuid] = (time.time(), lvl)
    return lvl


# Felder des Loadouts, die ein Skin-Wechsel/Preset nie anfasst - immer aus dem AKTUELLEN Loadout (bzw. der Seite)
# mitschicken. 2.9.0-dev10: Riot fuehrt Sprays/Flex seit 2026 unter "ActiveExpressions" (Liste {TypeID, AssetID},
# Reihenfolge = Platz im Rad) - "Sprays" gibt es nicht mehr. Bis dev9 ging das Feld beim PUT nicht mit, und ein
# Skin-Wechsel ueber die App leerte die Sprays (am PC des Nutzers gesehen: ActiveExpressions null).
_LOADOUT_KEEP = ("ActiveExpressions", "DynamicOptions", "Expressions", "Sprays", "Identity", "Incognito")


def put_loadout(body):
    auth = get_auth()
    if not isinstance(body, dict) or not body.get("Guns"):
        return {"ok": False, "error": "Ungueltiges Loadout."}
    status0, current = riot_get("pd", "/personalization/v3/players/%s/playerloadout" % auth["puuid"])
    if status0 != 200 or not isinstance(current, dict) or not current.get("Guns"):
        # Ohne den aktuellen Stand nichts schreiben - sonst koennten Sprays/Karte verloren gehen
        return {"ok": False, "error": "Riot antwortet gerade nicht (Status %s) - bitte gleich noch einmal." % status0}
    payload = {"Guns": body.get("Guns") or []}
    for k in _LOADOUT_KEEP:
        if current.get(k) is not None:
            payload[k] = current[k]
        elif k in ("Identity", "Incognito") and body.get(k) is not None:
            payload[k] = body[k]
    payload["Incognito"] = bool(payload.get("Incognito", False))
    status, j = riot_put("pd", "/personalization/v3/players/%s/playerloadout" % auth["puuid"],
                         json.dumps(payload))
    if status in (200, 204):
        record_feature("skin_applied")
        acct_store(auth["puuid"], "loadout",
                   j if isinstance(j, dict) and j.get("Guns") else dict(current, **payload))
        return {"ok": True}
    if status == 400:
        return {"ok": False, "error": "Riot hat das Loadout abgelehnt — im laufenden Match "
                                      "lassen sich Skins nicht wechseln."}
    return {"ok": False, "error": "Riot lehnte ab (Status %s)." % status}


_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_EXPR_TYPES = (ITEM_TYPES["sprays"], ITEM_TYPES["flex"])
DEFAULT_SPRAY = "0a6db78c-48b9-a32d-c47a-82be597584c1"     # „VALORANT Spray“ - so stehen leere Plaetze bei Riot


def put_cosmetics(body):
    """Spielerkarte bzw. Sprays/Flex im Rad wechseln (2.9.0-dev13, Nutzerwunsch). Aendert NUR das genannte Feld,
    alles andere kommt unveraendert aus dem aktuellen Loadout (wie put_loadout). body: {"card": uuid} oder
    {"slot": 0-3, "asset": uuid, "type": Spray-/Flex-TypeID}. Ob man das Teil besitzt, prueft Riot selbst (400)."""
    auth = get_auth()
    if not isinstance(body, dict):
        return {"ok": False, "error": "Ungueltige Anfrage."}
    card = str(body.get("card") or "").lower()
    slot, asset, typ = body.get("slot"), str(body.get("asset") or "").lower(), str(body.get("type") or "").lower()
    if card:
        if not _UUID_RE.match(card):
            return {"ok": False, "error": "Ungueltige Karte."}
    elif not (isinstance(slot, int) and 0 <= slot <= 3 and _UUID_RE.match(asset) and typ in _EXPR_TYPES):
        return {"ok": False, "error": "Ungueltiger Platz."}
    status0, current = riot_get("pd", "/personalization/v3/players/%s/playerloadout" % auth["puuid"])
    if status0 != 200 or not isinstance(current, dict) or not current.get("Guns"):
        return {"ok": False, "error": "Riot antwortet gerade nicht (Status %s) - bitte gleich noch einmal." % status0}
    payload = {"Guns": current["Guns"]}
    for k in _LOADOUT_KEEP:
        if current.get(k) is not None:
            payload[k] = current[k]
    payload["Incognito"] = bool(payload.get("Incognito", False))
    if card:
        payload["Identity"] = dict(payload.get("Identity") or {}, PlayerCardID=card)
    else:
        expr = [dict(e) for e in (payload.get("ActiveExpressions") or []) if isinstance(e, dict)][:4]
        while len(expr) < 4:                       # leer (z. B. von Riot geleert): Plaetze mit dem Standard-Spray
            expr.append({"TypeID": ITEM_TYPES["sprays"], "AssetID": DEFAULT_SPRAY})
        # Liegt das Teil schon auf einem anderen Platz, tauschen (wie im Spiel) - sonst stuende es doppelt im Rad
        # Nur den ersten Treffer, und nie beim Standard-Spray (fuellt leere Plaetze, steht oft mehrfach drin) -
        # sonst wurde das alte Teil auf alle Standard-Plaetze kopiert (Remote-Test dev13)
        if asset != DEFAULT_SPRAY:
            for i, e in enumerate(expr):
                if i != slot and str(e.get("AssetID") or "").lower() == asset:
                    expr[i] = expr[slot]
                    break
        expr[slot] = {"TypeID": typ, "AssetID": asset}
        payload["ActiveExpressions"] = expr
    status, j = riot_put("pd", "/personalization/v3/players/%s/playerloadout" % auth["puuid"], json.dumps(payload))
    if status in (200, 204):
        record_feature("card_applied" if card else "spray_applied")
        stored = j if isinstance(j, dict) and j.get("Guns") else dict(current, **payload)
        acct_store(auth["puuid"], "loadout", stored)
        return {"ok": True, "loadout": dict(stored, ok=True, accountLevel=_own_account_level(auth["puuid"]))}
    if status == 400:
        return {"ok": False, "error": "Riot hat die Aenderung abgelehnt (im laufenden Match oder nicht freigeschaltet)."}
    return {"ok": False, "error": "Riot lehnte ab (Status %s)." % status}


PRESETS_FILE = os.path.join(DATA_DIR, "vry_presets.json")
ENCOUNTERS_FILE = os.path.join(DATA_DIR, "vry_encounters.json")
CONFIG_JSON_FILE = os.path.join(DATA_DIR, "config.json")
_presets_lock = threading.Lock()
_store_lock = threading.Lock()
_config_lock = threading.Lock()

RPC_LANGS = ("de", "en", "pl", "fr", "es", "tr", "ko", "pt", "ru", "ja")


def set_rpc_lang(lang, auto=False, local=True):
    """Schreibt die App-Sprache in config.json, damit vry.exe (Discord Rich
    Presence, siehe lib/src/rpc.py) sie unabhaengig vom Browser mitliest.

    auto=True ist der Abgleich beim blossen Laden der Seite. Seit 2.4.9 zaehlt
    der nur vom PC selbst und nur, solange nie ausdruecklich eine Sprache
    gewaehlt wurde ("langExplicit") - vorher ueberschrieb jedes Geraet, das
    die Seite nur ansah (gekoppeltes Handy, zweiter Browser), die Sprache."""
    lang = str(lang or "").lower()
    if lang not in RPC_LANGS:
        return {"ok": False, "error": "Unbekannte Sprache."}
    with _config_lock:
        try:
            data = _load_json(CONFIG_JSON_FILE, for_update=True)
        except _FileBusy:
            return _config_busy()
        if auto and (not local or data.get("langExplicit")):
            return {"ok": True, "ignored": True}
        if data.get("lang") == lang and (auto or data.get("langExplicit")):
            return {"ok": True}
        data["lang"] = lang
        if not auto:
            data["langExplicit"] = True
        _save_json(CONFIG_JSON_FILE, data)
    return {"ok": True}


def set_perf_mode(on, local=True):
    """Performance-Modus des Overlays (2.5.4) zusaetzlich in config.json. Die Seite
    merkt ihn sich im localStorage, der gilt aber je Adresse (http://rankyoinker/
    und localhost:1101 getrennt) und ist nach dem Leeren der Browserdaten weg.
    Nur vom PC selbst - ein gekoppeltes Handy hat seinen eigenen Schalter."""
    if not local:
        return {"ok": True, "ignored": True}
    on = on is True
    with _config_lock:
        try:
            data = _load_json(CONFIG_JSON_FILE, for_update=True)
        except _FileBusy:
            return _config_busy()
        if data.get("perfMode") is on:
            return {"ok": True}
        data["perfMode"] = on
        _save_json(CONFIG_JSON_FILE, data)
    return {"ok": True}


ACCENT_DEFAULT = "#ff4655"
_ACCENT_RE = re.compile(r"^#[0-9a-f]{6}$")


def _accent_norm(v):
    v = str(v or "").strip().lower()
    return v if _ACCENT_RE.match(v) else None


def set_accent(value, local=True):
    """Akzentfarbe (2.8.0) in config.json - die Seite merkt sie sich im localStorage, das Spiel-Overlay
    bekommt sie ueber ovl_settings(). Nur vom PC selbst (ein Handy hat seine eigene Farbe)."""
    if not local:
        return {"ok": True, "ignored": True}
    hex_ = _accent_norm(value)
    if not hex_:
        return {"ok": False, "error": "bad"}
    with _config_lock:
        try:
            data = _load_json(CONFIG_JSON_FILE, for_update=True)
        except _FileBusy:
            return _config_busy()
        if data.get("accent") == hex_:
            return {"ok": True}
        data["accent"] = hex_
        _save_json(CONFIG_JSON_FILE, data)
    _ovl_cfg_cache["mtime"] = None
    _ovl_wake.set()
    if hex_ != ACCENT_DEFAULT:
        record_feature("accent_custom")
    return {"ok": True, "accent": hex_}


class _FileBusy(Exception):
    """Datei gerade gesperrt (Virenscanner, vry.exe liest sie) - NICHT kaputt."""


def _load_json(path, for_update=False):
    """utf-8-sig, damit auch eine von Hand gespeicherte Datei mit BOM lesbar ist.
    Bis 2.5.9 galt JEDER Lesefehler als kaputte Datei: war config.json nur kurz gesperrt, wurde sie
    als .broken weggeraeumt und der Aufrufer schrieb nur seinen eigenen Schluessel zurueck - alle
    vry.exe-Einstellungen weg (und vry.exe stuerzte danach wegen src/config.py bei jedem Start ab).
    Jetzt: gesperrt -> kurz erneut versuchen, nie wegraeumen; nur echtes kaputtes JSON wird .broken.
    for_update=True (vor dem Zurueckschreiben): bleibt die Datei gesperrt -> _FileBusy statt {}."""
    for attempt in range(4):
        try:
            with open(path, "r", encoding="utf-8-sig") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else {}
        except FileNotFoundError:
            return {}
        except ValueError:      # JSONDecodeError, UnicodeDecodeError: wirklich kaputt
            try:
                os.replace(path, path + ".broken")   # kaputte Datei nicht ueberschreiben
            except Exception:
                pass
            return {}
        except OSError:
            time.sleep(0.1)
    if for_update:
        raise _FileBusy(path)
    return {}


def _save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
    # Windows verweigert das Ersetzen, solange ein anderer Prozess die Datei offen hat (vry.exe liest
    # config.json beim Start, Virenscanner) - kurz warten statt gleich zu scheitern
    for attempt in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.1)


def _config_busy():
    return {"ok": False, "error": "config.json ist gerade gesperrt - bitte gleich noch einmal versuchen."}


# ---------------------------- Begegnungen ----------------------------

_enc_read = {"key": None, "root": None}


def _enc_root_cached():
    """Nur zum Lesen: die Datei waechst mit jedem Match und wurde vom Spiel-Overlay bis 2.5.7 bei
    JEDER Abfrage (bis 2,5x/s im Match) komplett neu eingelesen. Jetzt nur, wenn sie sich geaendert hat."""
    try:
        st = os.stat(ENCOUNTERS_FILE)
        key = (st.st_mtime_ns, st.st_size)
    except OSError:
        key = None
    if key is None or key != _enc_read["key"] or _enc_read["root"] is None:
        _enc_read.update(key=key, root=_load_json(ENCOUNTERS_FILE))
    return _enc_read["root"]


def _enc_account(read_only=False):
    """Datensatz des eingeloggten Accounts: {players:{}, matches:[]}"""
    me = get_auth()["puuid"]
    if read_only:
        acc = _enc_root_cached().get(me)
        if not isinstance(acc, dict):
            return {}, {"players": {}, "matches": []}
        return None, {"players": acc.get("players") or {}, "matches": acc.get("matches") or []}
    root = _load_json(ENCOUNTERS_FILE)
    acc = root.get(me)
    if not isinstance(acc, dict):
        acc = {"players": {}, "matches": []}
        root[me] = acc
    acc.setdefault("players", {})
    acc.setdefault("matches", [])
    return root, acc


def encounters_for(puuids):
    # Notizen gibt es nicht mehr — alte Einträge in der Datei bleiben zwar
    # erhalten, werden aber nicht mehr ausgeliefert.
    with _store_lock:
        _, acc = _enc_account(read_only=True)
        out = {p: {k: v for k, v in acc["players"][p].items() if k != "note"}
               for p in puuids if p in acc["players"]}
    return {"ok": True, "players": out}


# ---------------------------- Spieler-Notizen (2.6.5) ----------------------------
# Nutzerwunsch: eigene Notiz + Schnell-Tags je Spieler, ueber alle eigenen Riot-Konten hinweg (Schluessel
# ist die puuid, bleibt bei Namenswechsel). Nur lokal in DATA_DIR - geht nie an rankyoinker.de.
# Bis 1.9.x gab es schon einmal Notizen (Feld "note" in vry_encounters.json); die werden einmal uebernommen.
NOTES_FILE = os.path.join(DATA_DIR, "player-notes.json")
NOTE_TAGS = ("good", "toxic", "thrower", "smurf")
NOTE_TEXT_MAX = 300
NOTES_MAX = 3000
_notes = {"data": None}


def _notes_data():
    """Alle Notizen {puuid: {...}} - einmal gelesen, danach im Speicher (nur der Dienst schreibt)."""
    if _notes["data"] is not None:
        return _notes["data"]
    root = _load_json(NOTES_FILE)
    players = root.get("players") if isinstance(root.get("players"), dict) else {}
    if not root.get("imported"):
        try:
            for acc in _load_json(ENCOUNTERS_FILE).values():
                for pid, e in ((acc or {}).get("players") or {}).items() if isinstance(acc, dict) else ():
                    txt = str((e or {}).get("note") or "").strip()[:NOTE_TEXT_MAX]
                    if txt and _is_puuid(pid) and pid not in players:
                        players[pid] = {"text": txt, "tags": [], "name": str(e.get("name") or "")[:40],
                                        "t": int(e.get("last") or time.time())}
        except Exception:
            pass
        try:
            _save_json(NOTES_FILE, {"v": 1, "imported": True, "players": players})
        except Exception:
            pass
    _notes["data"] = players
    return players


def notes_all():
    with _store_lock:
        return {"ok": True, "players": dict(_notes_data()), "tags": list(NOTE_TAGS)}


def note_set(puuid, text, tags, name=None):
    """Leerer Text und keine Tags = Notiz loeschen."""
    if not _is_puuid(puuid):
        return {"ok": False, "error": "Keine Spieler-ID."}
    text = str(text or "").replace("\r", "").strip()[:NOTE_TEXT_MAX]
    tags = [t for t in NOTE_TAGS if t in (tags if isinstance(tags, list) else [])]
    with _store_lock:
        players = _notes_data()
        if not text and not tags:
            players.pop(puuid, None)
            note = None
        else:
            if puuid not in players and len(players) >= NOTES_MAX:
                return {"ok": False, "error": "full"}
            note = {"text": text, "tags": tags, "t": int(time.time())}
            nm = str(name or (players.get(puuid) or {}).get("name") or "").strip()[:40]
            if nm:
                note["name"] = nm
            players[puuid] = note
        _save_json(NOTES_FILE, {"v": 1, "imported": True, "players": players})
    record_feature("player_notes")
    return {"ok": True, "note": note}


# Je Spieler werden ausser den Zählern die letzten Begegnungen einzeln
# mitgeschrieben — daraus baut die Grossansicht ihre Liste. Kurze Schlüssel,
# weil das je Spieler und Begegnung anfällt:
#   t = Zeitpunkt (Unix), a = 1 wenn im eigenen Team, m = MapID, q = Queue,
#   id = Match-ID (seit 2.5.13 - damit laesst sich das Match aus der Begegnung heraus oeffnen)
ENC_LOG_MAX = 20
# Ab so vielen Begegnungen im eigenen Team gilt ein Spieler beim einmaligen Aufraeumen (2.5.13) als
# Party-Mitglied: Bis dahin zaehlte jede Runde mit Freunden mit, die Zahl stand schnell bei "50x".
ENC_PARTY_GUESS = 3


def encounters_record(match_id, players, meta=None, exclude=None):
    """Zaehlt eine Begegnung je Mitspieler. Doppelte Aufrufe fuer dieselbe
    Match-ID werden ignoriert, damit ein Neuzeichnen nicht mitzaehlt.
    exclude: puuids der eigenen Party - die zaehlen nicht (Nutzerwunsch 2.5.13:
    nur echte Wiederbegegnungen ohne gemeinsame Party)."""
    exclude = set(exclude or ())
    if not match_id or not isinstance(players, list):
        return {"ok": False, "error": "match_id oder Spielerliste fehlt."}
    meta = meta or {}
    with _store_lock:
        root, acc = _enc_account()
        if match_id in acc["matches"]:
            return {"ok": True, "skipped": True}
        me = get_auth()["puuid"]
        acc["matches"].append(match_id)
        acc["matches"] = acc["matches"][-400:]
        now = int(time.time())
        for p in players:
            pid = p.get("puuid")
            if not pid or pid == me or pid in exclude:
                continue
            e = acc["players"].setdefault(pid, {"games": 0, "ally": 0, "enemy": 0})
            e["games"] = e.get("games", 0) + 1
            ally = bool(p.get("ally"))
            if ally:
                e["ally"] = e.get("ally", 0) + 1
            else:
                e["enemy"] = e.get("enemy", 0) + 1
            if p.get("name"):
                e["name"] = p["name"]
            e["last"] = now
            entry = {"t": now, "a": 1 if ally else 0, "id": str(match_id)}
            if meta.get("map"):
                entry["m"] = meta["map"]
            if meta.get("queue"):
                entry["q"] = meta["queue"]
            log = e.setdefault("log", [])
            log.append(entry)
            e["log"] = log[-ENC_LOG_MAX:]
        _save_json(ENCOUNTERS_FILE, root)
    return {"ok": True}


def _enc_cleanup_party():
    """Einmalig (2.5.13): Begegnungen mit wahrscheinlichen Party-Mitgliedern entfernen. Bis 2.5.12 zaehlte
    jede gemeinsame Runde mit Freunden mit. Eine Party-Angabe gibt es in alten Eintraegen nicht - wer
    ENC_PARTY_GUESS-mal oder oefter im eigenen Team war, gilt als Party: seine Team-Begegnungen fallen weg,
    Begegnungen als Gegner bleiben."""
    try:
        with _store_lock:
            root = _load_json(ENCOUNTERS_FILE, for_update=True)
            changed = False
            for acc in root.values():
                if not isinstance(acc, dict) or acc.get("v", 1) >= 2:
                    continue
                players = acc.get("players") or {}
                for pid in list(players):
                    e = players[pid]
                    if not isinstance(e, dict) or (e.get("ally") or 0) < ENC_PARTY_GUESS:
                        continue
                    e["games"] = max(0, (e.get("games") or 0) - (e.get("ally") or 0))
                    e["ally"] = 0
                    e["log"] = [x for x in (e.get("log") or []) if not x.get("a")]
                    if not e["games"]:
                        del players[pid]
                acc["v"] = 2
                changed = True
            if changed:
                _save_json(ENCOUNTERS_FILE, root)
    except _FileBusy:
        pass
    except Exception as e:
        report_error("encounters-cleanup", e)


# Ein frueheres Match als Match-Analyse (aus einer Begegnung heraus geoeffnet, 2.5.13). Gemerkt im
# Speicher, damit erneutes Oeffnen keine Riot-Anfrage kostet.
_match_view_cache = collections.OrderedDict()
_MATCH_ID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


_PUUID_RE = _MATCH_ID_RE


_match_view_lock = threading.Lock()


def _match_view_put(key, data):
    with _match_view_lock:
        _match_view_cache[key] = data
        _match_view_cache.move_to_end(key)
        while len(_match_view_cache) > 12:
            _match_view_cache.popitem(last=False)


def _match_view_get(key):
    with _match_view_lock:
        data = _match_view_cache.get(key)
        if data is not None:
            _match_view_cache.move_to_end(key)
        return data


def match_view(match_id, pov=None, at=None, queue=None, with_=None):
    """Frueheres Match als Analyse. pov (2.6.2) = Spieler, aus dessen Liste das Match geoeffnet wurde
    ("Letzte 5", Spieler-Fenster) - zaehlt nur, wenn man selbst nicht mitgespielt hat.
    Ohne Match-ID (Begegnungen von vor 2.5.13 haben keine): at = Zeitpunkt der Begegnung, pov = der
    Spieler -> Match ueber die Kurzfassungen bzw. die eigene Match-Historie suchen.
    with_ = Spieler einer Begegnung: nur zum Suchen/Pruefen (die Begegnung ist ein eigenes Match) und als
    Notnagel-Sicht, falls das eigene Konto doch nicht drinsteht."""
    pov = pov or with_
    pov = str(pov).lower() if pov and _PUUID_RE.match(str(pov)) else None
    if not match_id and at:
        return _match_view_at(at, pov, queue)
    if not _MATCH_ID_RE.match(str(match_id or "")):
        return {"ok": False, "error": "bad-id"}
    mid = match_id.lower()
    for key in (mid, (mid, pov)):
        hit = _match_view_get(key)
        if hit is not None:
            return {"ok": True, "report": hit}
    data = _match_report_build(mid, pov=pov)
    if not data:
        return {"ok": False, "error": "unavailable"}
    _match_view_put((mid, data["pov"]) if data.get("pov") else mid, data)
    return {"ok": True, "report": data}


# Begegnungen von vor 2.5.13 kennen nur den Zeitpunkt (t = als der Dienst das laufende Match sah,
# also kurz nach dem Start). Die eigene Match-Historie liefert je Match GameStartTime -> passendes
# Match suchen. Gemerkt je Konto im Speicher (eine Seite = 1 Riot-Anfrage fuer 20 Matches).
MATCH_AT_PAGE = 20
MATCH_AT_PAGES = 15                  # hoechstens 300 Matches zurueck
MATCH_AT_BEFORE = 20 * 60 * 1000     # Match darf so lange VOR der Begegnung begonnen haben (+ Matchdauer)
MATCH_AT_SLACK = 10 * 60 * 1000      # ... bzw. so kurz danach (Uhr, Ladebildschirm)
_match_hist = {"puuid": None, "at": 0.0, "items": [], "next": 0, "done": False}
_match_hist_lock = threading.Lock()


def _match_at_candidates(target_ms, queue):
    """Matches, die zur Begegnung passen koennen, beste zuerst."""
    me = get_auth()["puuid"]
    with _match_hist_lock:
        h = _match_hist
        if h["puuid"] != me or time.time() - h["at"] > 900:
            h.update(puuid=me, at=time.time(), items=[], next=0, done=False)
        while (not h["done"] and h["next"] < MATCH_AT_PAGE * MATCH_AT_PAGES
               and not (h["items"] and h["items"][-1][0] < target_ms - 3 * 3600 * 1000)):
            status, j = riot_get("pd", "/match-history/v1/history/%s?startIndex=%d&endIndex=%d"
                                 % (me, h["next"], h["next"] + MATCH_AT_PAGE))
            if status != 200 or not isinstance(j, dict):
                break
            got = [(m.get("GameStartTime") or 0, str(m.get("MatchID") or "").lower(), str(m.get("QueueID") or "").lower())
                   for m in (j.get("History") or []) if m.get("MatchID")]
            h["items"].extend(got)
            h["items"].sort(key=lambda x: -x[0])
            h["next"] += MATCH_AT_PAGE
            if len(got) < MATCH_AT_PAGE:
                h["done"] = True
        items = list(h["items"])
    cands = [x for x in items if target_ms - MATCH_AT_BEFORE - 90 * 60 * 1000 <= x[0] <= target_ms + MATCH_AT_SLACK]
    q = str(queue or "").lower()
    # gleiche Queue zuerst, dann das Match, das zuletzt VOR der Begegnung begann
    cands.sort(key=lambda x: (bool(q) and x[2] != q, x[0] > target_ms, abs(target_ms - x[0])))
    return [x[1] for x in cands]


def _match_view_at(at, pov, queue):
    try:
        target_ms = int(float(at)) * 1000
    except (TypeError, ValueError):
        return {"ok": False, "error": "bad-id"}
    me = get_auth()["puuid"]
    # 1) ohne Riot-Anfrage: Kurzfassungen (Match-Cache), in denen man selbst und der Spieler stehen
    with _cache_lock:
        digests = list(_match_cache.items())
    best = None
    for mid, d in digests:
        rows = (d or {}).get("rows") or {}
        mine = rows.get(me)
        if not mine or (pov and pov not in rows) or not mine.get("startedAt"):
            continue
        st = mine["startedAt"]
        if target_ms - MATCH_AT_BEFORE - 90 * 60 * 1000 <= st <= target_ms + MATCH_AT_SLACK:
            score = (st > target_ms, abs(target_ms - st))
            if best is None or score < best[0]:
                best = (score, mid)
    if best:
        res = match_view(best[1], pov)
        if res.get("ok"):
            return res
    # 2) eigene Match-Historie; der Spieler muss im Match stehen (hoechstens 3 Versuche)
    try:
        cands = _match_at_candidates(target_ms, queue)
    except RiotError as e:
        return {"ok": False, "error": str(e)}
    for mid in cands[:3]:
        data = _match_view_get(mid) or (_match_view_get((mid, pov)) if pov else None)
        if data is None:
            j = _match_details_full(mid)
            if not j:
                continue
            if pov and not any(p.get("subject") == pov for p in (j.get("players") or [])):
                continue
            data = _match_report_build(mid, pov=pov, details=j)
            if not data:
                continue
            _match_view_put((mid, data["pov"]) if data.get("pov") else mid, data)
        if pov and not any(p.get("puuid") == pov for p in data.get("players") or []):
            continue
        return {"ok": True, "report": data}
    return {"ok": False, "error": "not-found"}


# Früher zählte die Seite die Begegnungen: Sie hatte den Kader ohnehin auf dem
# Schirm und schickte ihn an /api/encounters/record. War der Tab zu (oder zeigte
# er einen anderen Reiter), fiel das Match ersatzlos aus der Statistik. Darum
# holt sich der Dienst den Kader jetzt selbst.

_enc_seen = {"match": None}


def _core_game_roster(mid):
    """Alle Spieler eines laufenden Matches — mit Team, Namen, Karte und Modus."""
    auth = get_auth()
    status, m = riot_get("glz", "/core-game/v1/matches/%s" % mid)
    if status != 200 or not m:
        return None
    players = [p for p in (m.get("Players") or []) if p.get("Subject")]
    if not players:
        return None
    me = auth["puuid"]
    my_team = next((p.get("TeamID") for p in players if p.get("Subject") == me), None)
    names = names_for([p["Subject"] for p in players])
    return {
        "players": [{"puuid": p["Subject"],
                     "ally": p.get("TeamID") == my_team,
                     "name": names.get(p["Subject"]),
                     # fuer die Lade-Ansicht (Agentenbild je Platz, ohne Namen)
                     "agent": (p.get("CharacterID") or "").lower() or None}
                    for p in players],
        # MapID als Pfad ("/Game/Maps/Bonsai/Bonsai") — den Anzeigenamen löst
        # die Seite selbst auf, die hat die Kartenliste ohnehin schon geladen.
        "map": (m.get("MapID") or "").lower(),
        "queue": (m.get("MatchmakingData") or {}).get("QueueID") or "",
        # eigene Seite in der ERSTEN Haelfte (Red greift an) - fuer den Scouting-Block (2.7.0)
        "side": {"red": "attack", "blue": "defense"}.get(str(my_team or "").lower()),
    }


def record_encounter_now(mid):
    """Begegnungen eines laufenden Matches zaehlen — ganz ohne offene Seite.

    Erst wenn es wirklich geklappt hat, gilt das Match als erledigt; sonst
    versucht es der Waechter beim naechsten Durchlauf noch einmal.
    """
    if not mid or _enc_seen["match"] == mid:
        return False
    try:
        roster = _core_game_roster(mid)
        if not roster:
            return False
        # Gleich mit merken: die Lade-Ansicht zeigt damit Karte und Agenten,
        # waehrend vry.exe noch die Raenge holt - ohne eigene Riot-Anfrage.
        _game_roster.update({"match": mid, "map": roster["map"], "queue": roster["queue"], "side": roster.get("side"),
                             "players": [{"puuid": p["puuid"], "ally": p["ally"], "agent": p.get("agent")}
                                         for p in roster["players"]]})
        _, party = _own_party()
        res = encounters_record(mid, roster["players"],
                                {"map": roster["map"], "queue": roster["queue"]}, exclude=party)
    except Exception:
        return False
    _enc_seen["match"] = mid
    # Stand schon in der Datei (z. B. Dienst neu gestartet) -> nichts gezählt
    return bool(res.get("ok")) and not res.get("skipped")


# ---------------------------- Party-Erkennung ----------------------------
# Wer spielt mit wem? Was Riot dazu live verraet (im laufenden Match
# nachgeprueft, 2026-10-13):
#  - /core-game/v1/matches/<id> und /pregame/v1/matches/<id> enthalten KEINE
#    partyId, und die Match-Details des laufenden Matches gibt es erst nach
#    dem Abpfiff (404).
#  - /chat/v4/presences enthaelt nur Freunde (und einen selbst) - fuer die
#    aber live mit partyId und partySize. vry.exe faerbt nur diese ein.
#  - Die eigene Party kommt komplett ueber /parties/v1/parties/<eigene id>.
#  - Fremde Partys: /parties/v1/players/<fremde puuid> antwortet mit 403
#    NONSELF_OPERATION. /parties/v1/parties/<fremde partyId> nennt zwar auch
#    keine Mitglieder, unterscheidet aber: 403 PLAYER_NOT_IN_PARTY = die Party
#    gibt es noch, 404 PARTY_DNE = aufgeloest.
#
# Dazu steht in den ABGESCHLOSSENEN Matches je Spieler eine partyId. Daraus
# entstehen drei Stufen je Gruppe:
#   live    - direkt von Riot: die eigene Party, Freunde mit gleicher partyId
#   alive   - im jeweils letzten Match in derselben Party, und die besteht laut
#             Riot jetzt noch -> praktisch sicher
#   history - in einem der letzten Matches zusammen in einer Party (Schaetzung)
# Gegenbeweise zaehlen auch: Wer in einer vollstaendig bekannten Party sitzt
# (eigene, oder Freund samt partySize), bekommt keine geschaetzten Mitspieler
# dazu. Und hat jeder von zwei Spielern seit dem gemeinsamen Match in einer
# anderen Party gespielt, die beide noch bestehen, sind sie heute getrennt
# unterwegs - man sitzt immer in genau einer Party.
#
# Grenzen (bewusst): Ein Duo, das zum allerersten Mal zusammen spielt, hat noch
# keine gemeinsame Historie und bleibt unerkannt, solange keiner davon ein
# Freund ist.

_premade_cache = {"match": None, "ts": 0.0, "data": None}
PREMADE_TTL = 900          # ein Kader aendert sich waehrend eines Matches nicht
PREMADE_HISTORY = 20       # so viele vergangene Matches je Spieler (bis 2.6.7-dev1: 10; der gemeinsame
                           # Verlauf liefert ohnehin 20, das groessere Fenster kostet keine Verlaufs-Anfrage)
PREMADE_DETAILS = 12       # Obergrenze der Match-Details-Abfragen
PREMADE_MAX_PARTY = 5
_PREMADE_SOURCES = ("live", "alive", "history")   # Index = Stufe, kleiner = sicherer


def _lobby_roster():
    """Kader des laufenden Matches bzw. der Agentenauswahl: puuid + Team."""
    auth = get_auth()
    status, j = riot_get("glz", "/core-game/v1/players/%s" % auth["puuid"])
    if status == 200 and j and j.get("MatchID"):
        mid = j["MatchID"]
        status, m = riot_get("glz", "/core-game/v1/matches/%s" % mid)
        if status == 200 and m:
            roster = [{"puuid": p["Subject"], "team": p.get("TeamID") or ""}
                      for p in (m.get("Players") or []) if p.get("Subject")]
            if roster:
                return mid, "INGAME", roster
    mid = pregame_match_id()
    if mid:
        status, m = riot_get("glz", "/pregame/v1/matches/%s" % mid)
        if status == 200 and m:
            raw = (m.get("AllyTeam") or {}).get("Players") or []
            ally_puuids = [p["Subject"] for p in raw if p.get("Subject")]
            roster = [{"puuid": u, "team": "ally"} for u in ally_puuids]
            # Gegner-Puuids ueber denselben Loadouts-Endpunkt wie in _pregame_fetch
            # (siehe _pregame_loadouts_by_puuid) - damit sehen Begegnungs-Abzeichen
            # und Partyerkennung in der Agentenauswahl auch das gegnerische Team,
            # nicht nur die eigene Seite.
            loadouts_by_puuid = _pregame_loadouts_by_puuid(mid)
            if loadouts_by_puuid:
                skip = set(ally_puuids) | {auth["puuid"]}
                roster += [{"puuid": u, "team": "enemy"}
                           for u in loadouts_by_puuid if u not in skip]
            if roster:
                return mid, "PREGAME", roster
    return None, "MENUS", []


def _own_party():
    """Die eigene Party direkt von Riot: (partyId, [puuids]) - vollstaendig."""
    try:
        pid = _party_id()
        if not pid:
            return None, []
        status, party = riot_get("glz", "/parties/v1/parties/%s" % pid)
        if status != 200 or not party:
            return None, []
        return pid, [m.get("Subject") for m in (party.get("Members") or []) if m.get("Subject")]
    except Exception:
        return None, []


def _riot_local_get(path):
    """GET gegen die lokale Riot-Client-API (Zugang aus dem Lockfile)."""
    if not os.path.exists(LOCKFILE):
        return None, None
    with open(LOCKFILE, "r", encoding="utf-8", errors="replace") as fh:
        parts = fh.read().strip().split(":")
    if len(parts) < 5:
        return None, None
    basic = base64.b64encode(("riot:" + parts[3]).encode()).decode()
    return _http("https://127.0.0.1:%s%s" % (parts[2], path),
                 {"Authorization": "Basic " + basic}, timeout=5, local_unverified=True)


def _presence_parties(puuids):
    """puuid -> (partyId, partySize) aus den Chat-Presences - gibt es nur fuer Freunde.

    Dieselbe Quelle, die vry.exe einfaerbt, aber samt partySize: damit ist auch
    klar, ob ein Freund solo spielt oder wie viele Unbekannte zu ihm gehoeren.
    """
    wanted, out = set(puuids), {}
    try:
        status, j = _riot_local_get("/chat/v4/presences")
    except Exception:
        return out
    if status != 200 or not isinstance(j, dict):
        return out
    for pr in j.get("presences") or []:
        pu, priv = pr.get("puuid"), pr.get("private")
        if pu not in wanted or pr.get("product") != "valorant" or not priv or "{" in str(priv):
            continue
        try:
            d = json.loads(base64.b64decode(priv))
        except Exception:
            continue
        if not isinstance(d, dict) or not d.get("isValid"):
            continue
        ppd = d.get("partyPresenceData") or {}     # neue, verschachtelte Struktur
        pid = ppd.get("partyId") or d.get("partyId")
        try:
            size = int(ppd.get("partySize") or d.get("partySize") or 0)
        except (TypeError, ValueError):
            size = 0
        if pid:
            out[pu] = (pid, size)
    return out


def _party_alive(party_id):
    """Gibt es diese Party noch? True / False / None (unklar).

    Bewusst ueber _riot_send statt riot_get: riot_get haelt ein 403 fuer einen
    abgelaufenen Token und holt dann frische Token samt ShooterGame.log - hier
    ist das 403 aber die eigentliche Antwort (siehe Kopfkommentar).
    """
    try:
        status, j = _riot_send("glz", get_auth(), "/parties/v1/parties/%s" % party_id)
    except Exception:
        return None
    code = j.get("errorCode") if isinstance(j, dict) else None
    if status == 200 or (status == 403 and code == "PLAYER_NOT_IN_PARTY"):
        return True
    if status == 404 and code == "PARTY_DNE":
        return False
    return None


PREMADE_HIST_TTL = 900
_premade_hist_fail = {"n": 0}


def _premade_history(puuid):
    """Letzte Match-IDs eines Spielers - ueber alle Modi, nicht nur Competitive.

    competitiveupdates funktioniert im Gegensatz zu /parties auch fuer fremde
    puuids; ohne queue-Filter kommen auch Unrated-Matches mit. Seit 2.6.7 derselbe
    Verlauf wie fuer "Letzte 5" (_history) - eine Riot-Anfrage je Spieler fuer beides.
    """
    try:
        items = _history(puuid, PREMADE_HIST_TTL)
    except Exception:
        items = None
    if items is None:
        with _pd_count_lock:
            _premade_hist_fail["n"] += 1       # Ergebnis dann nicht fuers ganze Match merken (_premades_store)
        return []
    return [e["id"] for e in items][:PREMADE_HISTORY]


def _premade_details(match_id):
    """Match-Details, aber ein Ausrutscher kippt nicht die ganze Auswertung."""
    try:
        return _match_details(match_id)
    except Exception:
        return None


def _premade_pick(cand, seen, team, limit):
    """Welche gemeinsamen Matches geladen werden (cand: frischeste zuerst). Erst je Spielerpaar, das heute im
    selben Team steht, das frischeste gemeinsame Match - dann auffuellen. Nur nach Frische sortiert belegten
    zwei Dauer-Partys (jedes Match gemeinsam) alle Plaetze, und ein Paar, dessen letztes gemeinsames Match
    etwas zurueckliegt, wurde nie geprueft."""
    covered, first, rest = set(), [], []
    for m in cand:
        who = sorted(seen[m])
        new = {(a, b) for i, a in enumerate(who) for b in who[i + 1:] if team.get(a) == team.get(b)} - covered
        if new:
            covered |= new
            first.append(m)
        else:
            rest.append(m)
    return (first + rest)[:limit]


def _premades_build(mid, state, roster):
    puuids = [p["puuid"] for p in roster]
    team = {p["puuid"]: p["team"] for p in roster}
    seat = {p: i for i, p in enumerate(puuids)}
    # Union-Find; je Wurzel: Anzahl, Hoechstgroesse und schwaechste Stufe der Gruppe
    parent = {p: p for p in puuids}
    count = {p: 1 for p in puuids}
    cap = {p: PREMADE_MAX_PARTY for p in puuids}
    level = {p: 0 for p in puuids}

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def union(a, b, lvl):
        ra, rb = find(a), find(b)
        if ra == rb:
            return True
        if count[ra] + count[rb] > min(cap[ra], cap[rb]):
            return False                      # passt nicht mehr in eine Party
        parent[rb] = ra
        count[ra] += count[rb]
        cap[ra] = min(cap[ra], cap[rb])
        level[ra] = max(level[ra], level[rb], lvl)
        return True

    # 1) live: eigene Party (vollstaendig) + Freunde aus den Presences
    known = {}                                # partyId -> {"members", "size", "own"}
    own_pid, own_members = _own_party()
    if own_pid:
        known[own_pid] = {"members": {p for p in own_members if p in parent},
                          "size": len(own_members), "own": True}
    for pu, (pid, size) in _presence_parties(puuids).items():
        k = known.setdefault(pid, {"members": set(), "size": 0, "own": False})
        k["members"].add(pu)
        if not k["own"]:
            k["size"] = max(k["size"], size)
    fixed, size_of = {}, {}                   # puuid -> partyId bzw. bekannte Partygroesse
    for pid, k in known.items():
        members = sorted(k["members"], key=lambda x: seat[x])
        if not members:
            continue
        for pu in members:
            fixed[pu] = pid
            size_of[pu] = max(k["size"], len(members))
        for other in members[1:]:
            union(members[0], other, 0)
        if k["size"]:
            root = find(members[0])
            cap[root] = min(cap[root], max(k["size"], len(members)))

    # 2) Historie nur fuer Spieler, deren Party noch nicht vollstaendig bekannt ist
    todo = [p for p in puuids if count[find(p)] < cap[find(p)]]
    hist = dict(zip(todo, _premade_pool.map(_low_priority(_premade_history), todo))) if len(todo) > 1 else {}
    seen, freshness, latest = {}, {}, {}
    for pu, ids in hist.items():
        ids = [m for m in ids if m != mid]    # das laufende Match zaehlt nicht
        if ids:
            latest[pu] = ids[0]
        for i, m in enumerate(ids):
            seen.setdefault(m, set()).add(pu)
            freshness[m] = min(freshness.get(m, 99), i)

    shared = _premade_pick(sorted((m for m, who in seen.items() if len(who) > 1),
                                  key=lambda m: (freshness[m], m)), seen, team, PREMADE_DETAILS)
    details = dict(zip(shared, _premade_pool.map(_low_priority(_premade_details), shared))) if shared else {}

    pairs = {}                                # (a, b) -> Zahl der Matches in derselben Party
    for m in shared:
        party_of = (details.get(m) or {}).get("party") or {}
        by_party = {}
        for pu in seen[m]:
            if party_of.get(pu):
                by_party.setdefault(party_of[pu], []).append(pu)
        for members in by_party.values():
            members.sort(key=lambda x: seat[x])
            for i in range(len(members)):
                for k in range(i + 1, len(members)):
                    a, b = members[i], members[k]
                    if team.get(a) != team.get(b):
                        continue              # verschiedene Teams -> heute keine Party
                    pairs[(a, b)] = pairs.get((a, b), 0) + 1

    # 3) Besteht die Party aus dem jeweils letzten Match noch?
    involved = {p for pair in pairs for p in pair}
    need = sorted({latest[p] for p in involved if p in latest} - set(details))
    if need:
        details.update(zip(need, _premade_pool.map(_low_priority(_premade_details), need)))
    last_party, last_members = {}, {}         # puuid -> partyId bzw. Mitglieder im letzten Match
    for p in involved:
        party_of = (details.get(latest.get(p)) or {}).get("party") or {}
        if party_of.get(p):
            last_party[p] = party_of[p]
            last_members[p] = {q for q, x in party_of.items() if x == party_of[p]}
    pids = sorted(set(last_party.values()))
    alive = dict(zip(pids, _pool.map(_party_alive, pids))) if pids else {}

    def anchor(p):
        """Party, in der p jetzt sicher sitzt - oder None.

        Live bekannt, oder die Party aus dem letzten Match besteht noch und
        alle damaligen Mitspieler stehen heute im selben Team (sonst koennte
        auch p gegangen und der Rest geblieben sein).
        """
        if p in fixed:
            return fixed[p]
        pid = last_party.get(p)
        if pid and alive.get(pid) is True and all(team.get(q) == team[p] for q in last_members[p]):
            return pid
        return None

    links = []
    for (a, b), n in pairs.items():
        xa, xb = anchor(a), anchor(b)
        if xa and xb:
            if xa != xb:
                continue                      # sitzen heute nachweislich in verschiedenen Partys
            lvl = 1
        elif last_party.get(a) and last_party.get(a) == last_party.get(b):
            lvl = 1 if alive.get(last_party[a]) is True else 2
        else:
            lvl = 2
        links.append((lvl, -n, seat[a], seat[b], a, b))
    for lvl, _, _, _, a, b in sorted(links):  # sichere Verbindungen zuerst
        union(a, b, lvl)

    # 4) Gruppen durchnummerieren: die eigene Party zuerst, dann nach Kaderplatz
    buckets = {}
    for pu in puuids:
        buckets.setdefault(find(pu), []).append(pu)
    me = get_auth()["puuid"]
    groups = []
    for root, members in buckets.items():
        members.sort(key=lambda x: seat[x])
        size = max([len(members)] + [size_of.get(pu, 0) for pu in members])
        if size > 1:                          # auch ein Freund, dessen Mitspieler fremd sind
            groups.append((root, members, size))
    groups.sort(key=lambda g: (0 if me in g[1] else 1, seat[g[1][0]]))

    parties, out_groups = {}, []
    for number, (root, members, size) in enumerate(groups, 1):
        for pu in members:
            parties[pu] = number
        out_groups.append({
            "party": number,
            "members": members,
            "team": team.get(members[0]) or "",
            "size": size,                     # > len(members): Rest der Party unbekannt
            "source": _PREMADE_SOURCES[level[root]],
            "proof": max([n for (a, b), n in pairs.items() if a in members and b in members] or [0]),
        })

    return {"ok": True, "matchId": mid, "state": state, "parties": parties,
            "groups": out_groups, "checked": len(details), "aliveChecked": len(alive),
            "at": int(time.time())}


# ---- Selbstkontrolle der Party-Erkennung (2.6.7-dev2) ----
# Nach dem Match steht in den Match-Details, wer wirklich in einer Party war (partyId). Das wird mit dem
# verglichen, was die Erkennung waehrend des Matches gesagt hat - nur als Zahlen (Paare getroffen / verpasst /
# falsch, je Quelle), ohne Spieler. So laesst sich im Dashboard sehen, wie gut die Erkennung wirklich ist,
# statt zu raten. Die eigene Party zaehlt nicht mit (die ist live bekannt und waere geschenkt).
_party_eval = {"last": None, "n": 0}
# Reihenfolge der Spielerliste (pregame-loadouts bzw. core-game Players), wie Riot sie liefert. Im Live-Test
# 2026-11-16 stand die einzige fremde Party direkt nebeneinander vorn im Team - ob das eine Regel ist
# (Matchmaking haengt Partys als Block an), zaehlt die Selbstkontrolle mit: partyEval.order.
_premade_order = {"match": None, "order": [], "team": {}}


def _party_order_stats(mid, by_pid):
    """Stehen echte Partys (2 bis Teamgroesse-1 Spieler) in Riots Liste lueckenlos nebeneinander - und VOR allen
    Solo-Spielern ihres Teams ("sorted")? None = keine Liste zu diesem Match."""
    po = _premade_order
    if po["match"] != mid or not po["order"]:
        return None
    lists = {}
    for pu in po["order"]:
        lists.setdefault(po["team"].get(pu) or "", []).append(pu)
    out = {"groups": 0, "together": 0, "front": 0, "chance": 0.0, "teams": 0, "sorted": 0, "sizeDesc": None}
    in_party = {}                             # team -> [(erste Position, Groesse)] der echten Partys
    for g in by_pid.values():
        teams = {po["team"].get(pu) or "" for pu in g}
        if len(g) < 2 or len(teams) != 1:
            continue
        tname = teams.pop()
        row = lists.get(tname) or []
        if not all(pu in row for pu in g) or len(g) >= len(row):
            continue
        idx = sorted(row.index(pu) for pu in g)
        out["groups"] += 1
        in_party.setdefault(tname, []).append((idx[0], len(g), idx))
        if idx[-1] - idx[0] == len(g) - 1:
            out["together"] += 1
            if idx[0] == 0:
                out["front"] += 1
        # Wahrscheinlichkeit, dass k von n Plaetzen zufaellig einen Block bilden: (n-k+1) / C(n, k)
        n, k = len(row), len(g)
        comb = 1
        for i in range(k):
            comb = comb * (n - i) // (i + 1)
        out["chance"] = round(out["chance"] + (n - k + 1) / comb, 2)
    for tname, parts in in_party.items():
        row = lists.get(tname) or []
        members = {i for _, _, idx in parts for i in idx}
        solos = [i for i in range(len(row)) if i not in members]
        if not solos:
            continue
        out["teams"] += 1                     # Team mit Party UND Solo-Spielern
        if max(members) < min(solos):
            out["sorted"] += 1                # alle Party-Spieler stehen vor allen Solos
        if len(parts) > 1:
            sizes = [size for _, size, _ in sorted(parts)]
            ok = sizes == sorted(sizes, reverse=True)
            out["sizeDesc"] = ok if out["sizeDesc"] is None else (out["sizeDesc"] and ok)
    return out


def _pairs_of(groups):
    out = set()
    for g in groups:
        g = sorted(g)
        out.update((g[i], g[k]) for i in range(len(g)) for k in range(i + 1, len(g)))
    return out


def _party_eval_run(mid):
    with _cache_lock:
        hit = dict(_premade_cache)
        dg = _match_cache.get(mid)
    key = str(hit.get("match") or "").split("|")
    data = hit.get("data")
    party_of = (dg or {}).get("party") if isinstance(dg, dict) else None
    if len(key) != 2 or key[0] != mid or not isinstance(data, dict) or not data.get("ok") or not party_of:
        return None
    roster = [p for p in key[1].split(",") if p]
    me = _account.get("puuid")
    by_pid = {}
    for pu in roster:
        if party_of.get(pu):
            by_pid.setdefault(party_of[pu], set()).add(pu)
    if len(by_pid) < 2:
        return None                           # Custom/Uebung o. Ae.: alle in einer "Party" - sagt nichts
    order = _party_order_stats(mid, by_pid)
    real = [g for g in by_pid.values() if len(g) > 1 and me not in g]
    found = [(set(g.get("members") or []), g.get("source") or "") for g in data.get("groups") or []]
    found = [(m, src) for m, src in found if me not in m and len(m) > 1]
    rp, fp = _pairs_of(real), _pairs_of(m for m, _ in found)
    wrong_by = {}
    for m, src in found:
        n = len(_pairs_of([m]) - rp)
        if n:
            wrong_by[src] = wrong_by.get(src, 0) + n
    hit_by = {}
    for m, src in found:
        n = len(_pairs_of([m]) & rp)
        if n:
            hit_by[src] = hit_by.get(src, 0) + n
    res = {"match": mid[:8], "known": len(roster), "state": data.get("state"),
           "realGroups": sorted(len(g) for g in real), "foundGroups": sorted(len(m) for m, _ in found),
           "pairs": len(rp), "hit": len(rp & fp), "missed": len(rp - fp), "wrong": len(fp - rp),
           "hitBy": hit_by, "wrongBy": wrong_by, "order": order, "at": int(time.time())}
    _party_eval["last"] = res
    _party_eval["n"] += 1
    if order and order["groups"]:
        record_feature("party_order_yes" if order["together"] == order["groups"] else "party_order_no")
    if order and order["teams"]:
        record_feature("party_first_yes" if order["sorted"] == order["teams"] else "party_first_no")
    if not rp and not fp:
        record_feature("party_eval_none")     # keine fremde Party, keine behauptet
    elif not res["missed"] and not res["wrong"]:
        record_feature("party_eval_exact")
    else:
        if res["missed"]:
            record_feature("party_eval_missed")
        if res["wrong"]:
            record_feature("party_eval_wrong")
    return res


def premades():
    """Wer spielt hier mit wem zusammen? — auch bei fremden Spielern."""
    _snapshot_wait()
    mid, state, roster = _lobby_roster()
    if not roster:
        return {"ok": False, "error": "Gerade kein laufendes Match."}
    # Schluessel = Match-ID UND Kader: Agentenauswahl und Match haben dieselbe
    # Match-ID (live nachgeprueft, 2026-10-13), in der Agentenauswahl fehlen die
    # Gegner aber oft. Nur mit der ID hielt das Ergebnis aus der Agentenauswahl
    # bis zu 15 min - die gegnerischen Partys fehlten dann im ganzen Match.
    key = "%s|%s" % (mid, ",".join(sorted(p["puuid"] for p in roster)))
    now = time.time()
    with _cache_lock:
        hit = _premade_cache
        if hit["match"] == key and hit["data"] and (now - hit["ts"] < PREMADE_TTL or _match_current(hit["ts"])):
            return hit["data"]
    # Vorladen (siehe _prefetch_match) und Seite fragen oft gleichzeitig
    res = _single_flight(("premades", key), lambda: _premades_store(key, mid, state, roster))
    return res if res is not None else {"ok": False, "error": "abgebrochen"}


def _premades_store(key, mid, state, roster):
    with _cache_lock:
        hit = _premade_cache                  # kam evtl. gerade erst herein
        if hit["match"] == key and hit["data"] and (time.time() - hit["ts"] < PREMADE_TTL or _match_current(hit["ts"])):
            return hit["data"]
    with _pd_count_lock:
        _pd_party["n"] += 1
        fails = _premade_hist_fail["n"]
    try:
        data = _premades_build(mid, state, roster)
    finally:
        with _pd_count_lock:
            _pd_party["n"] -= 1
    if pd_gate_state()["paused"] or _premade_hist_fail["n"] != fails:
        # Historie unvollstaendig (Riot-Pause oder seit 2.6.7 kein /mmr/-Budget) - nicht fuers ganze Match
        # merken; die Seite fragt in 8 s erneut, schon geholte Verlaeufe kommen dann aus dem Cache
        return {"ok": False, "error": "riot-ratelimit"}
    with _cache_lock:
        _premade_cache.update({"match": key, "ts": time.time(), "data": data})
        _premade_order.update(match=mid, order=[p["puuid"] for p in roster],
                              team={p["puuid"]: p.get("team") or "" for p in roster})
    return data


# ---------------------------- RR-Verlauf ----------------------------

def current_match_id():
    """ID des laufenden Matches bzw. der Agentenauswahl — Schluessel fuer die
    Begegnungs-Zaehlung, damit dasselbe Match nur einmal zaehlt."""
    auth = get_auth()
    status, j = riot_get("glz", "/core-game/v1/players/%s" % auth["puuid"])
    if status == 200 and j and j.get("MatchID"):
        return {"ok": True, "matchId": j["MatchID"], "state": "INGAME"}
    mid = pregame_match_id()
    if mid:
        return {"ok": True, "matchId": mid, "state": "PREGAME"}
    return {"ok": False, "error": "Gerade kein laufendes Match."}


_rr_cache = {}          # "puuid:n" -> (ts, result)
RR_TTL = 180


_PUUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def _is_puuid(value):
    return bool(value) and bool(_PUUID_RE.match(value))


def rr_history(puuid, count=15):
    """RR-Verlauf fuer die Kurve im Spieler-Fenster.

    Gecacht und mit einem zweiten Versuch abgesichert: Riot antwortet auf diesen
    Endpunkt sporadisch mit 4xx, und ein leeres Ergebnis liess die Kurve frueher
    mal erscheinen und mal nicht.
    """
    _snapshot_wait()
    key = "%s:%d" % (puuid, count)
    now = time.time()
    with _cache_lock:
        hit = _rr_cache.get(key)
        if hit and now - hit[0] < RR_TTL:
            return hit[1]

    path = ("/mmr/v1/players/%s/competitiveupdates?startIndex=0&endIndex=%d&queue=competitive"
            % (puuid, count))
    status, j = riot_get("pd", path)
    if status != 200 or not j:
        time.sleep(0.4)
        status, j = riot_get("pd", path)
    if status != 200 or not j:
        return {"ok": False, "error": "RR-Verlauf nicht lesbar (Status %s)." % status}
    points = []
    for m in (j.get("Matches") or []):
        # Beide Werte müssen da sein — sonst entsteht in der Kurve ein
        # Loch (NaN), und der Browser zeichnet die Linie gar nicht erst.
        if m.get("TierAfterUpdate") is None or m.get("RankedRatingAfterUpdate") is None:
            continue
        points.append({
            "map": m.get("MapID"),
            "at": m.get("MatchStartTime"),
            "earned": m.get("RankedRatingEarned"),
            "tier": m.get("TierAfterUpdate"),
            "rr": m.get("RankedRatingAfterUpdate"),
        })
    points.reverse()      # aeltestes zuerst
    out = {"ok": True, "points": points}
    with _cache_lock:
        _cache_put(_rr_cache, key, (now, out))
    return out


_self_name = {"puuid": None, "name": None}


def read_presets():
    """Datei-Inhalt: {puuid: {presetname: loadout}} — je Account getrennt."""
    try:
        # utf-8-sig: verkraftet auch eine Datei mit BOM (z.B. von Hand mit einem
        # Windows-Editor gespeichert) — sonst läge sie für uns "leer" vor.
        with open(PRESETS_FILE, "r", encoding="utf-8-sig") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception:
        # Kaputte Datei nicht überschreiben, sondern beiseitelegen
        try:
            os.replace(PRESETS_FILE, PRESETS_FILE + ".broken")
        except Exception:
            pass
        return {}


def _split_legacy(all_p, puuid):
    """Alte Datei war flach ({name: loadout}) — solche Eintraege wandern unter den
    aktuellen Account, damit nichts verloren geht."""
    legacy = {k: v for k, v in all_p.items()
              if isinstance(v, dict) and v.get("Guns")}
    if not legacy:
        return all_p, False
    rest = {k: v for k, v in all_p.items() if k not in legacy}
    bucket = rest.setdefault(puuid, {})
    for k, v in legacy.items():
        bucket.setdefault(k, v)
    return rest, True


def account_presets():
    """Presets des gerade eingeloggten Accounts + dessen Anzeigename."""
    auth = get_auth()
    puuid = auth["puuid"]
    with _presets_lock:
        all_p = read_presets()
        all_p, changed = _split_legacy(all_p, puuid)
        if changed:
            write_presets(all_p)
        mine = all_p.get(puuid) or {}

    if _self_name["puuid"] != puuid:
        try:
            _self_name["name"] = names_for([puuid]).get(puuid)
        except Exception:
            _self_name["name"] = None
        _self_name["puuid"] = puuid

    return {"ok": True, "presets": mine, "file": os.path.basename(PRESETS_FILE),
            "account": _self_name["name"], "puuid": puuid}


def write_presets(data):
    """Atomar schreiben, damit die Datei bei einem Absturz nicht halb beschrieben ist."""
    tmp = PRESETS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, PRESETS_FILE)


def _mutate_presets(fn):
    """Aendert die Presets des aktuellen Accounts unter Sperre."""
    puuid = get_auth()["puuid"]
    with _presets_lock:
        all_p = read_presets()
        all_p, _ = _split_legacy(all_p, puuid)
        bucket = all_p.setdefault(puuid, {})
        fn(bucket)
        write_presets(all_p)
        return dict(bucket)


def preset_save(name, data):
    name = (name or "").strip()
    if not name:
        return {"ok": False, "error": "Kein Name angegeben."}
    if not isinstance(data, dict) or not data.get("Guns"):
        return {"ok": False, "error": "Kein gueltiges Loadout uebergeben."}
    # Presets speichern ausschliesslich Waffen-Skins. Sprays, Spielerkarte und
    # Titel bleiben davon unberührt und werden nie mitgesetzt.
    slim = {"Guns": data["Guns"]}
    mine = _mutate_presets(lambda b: b.__setitem__(name, slim))
    return {"ok": True, "presets": mine, "file": os.path.basename(PRESETS_FILE)}


def preset_delete(name):
    mine = _mutate_presets(lambda b: b.pop(name, None))
    return {"ok": True, "presets": mine}


def preset_import(presets):
    """Einmalige Uebernahme alter Browser-Presets in den aktuellen Account."""
    if not isinstance(presets, dict) or not presets:
        return account_presets()

    def add(bucket):
        for k, v in presets.items():
            if k not in bucket and isinstance(v, dict) and v.get("Guns"):
                bucket[k] = v
    mine = _mutate_presets(add)
    return {"ok": True, "presets": mine}


SHOP_MAX_AGE = 6 * 3600      # Notbremse, falls Riot keine Restzeit mitschickt
SHOP_EDGE = 3                # so kurz vor dem Wechsel lieber frisch holen


def _shop_aged(data, age):
    """Gecachten Shop mit heruntergezaehlten Restzeiten ausliefern."""
    def left(v):
        return max(0, int(v - age)) if isinstance(v, (int, float)) else v

    out = dict(data)
    out["remaining"] = left(out.get("remaining"))
    if out.get("night"):
        night = dict(out["night"])
        night["remaining"] = left(night.get("remaining"))
        out["night"] = night
    out["bundles"] = [dict(b, remaining=left(b.get("remaining")))
                      for b in (out.get("bundles") or [])]
    out["cached"] = True
    out["age"] = int(age)
    return out


def _shop_expired(data, age):
    """Ist der gecachte Stand ueberholt (Angebote gewechselt)?"""
    if age > SHOP_MAX_AGE:
        return True
    rem = data.get("remaining")
    if isinstance(rem, (int, float)) and rem - age <= SHOP_EDGE:
        return True
    night = data.get("night") or {}
    nrem = night.get("remaining")
    if isinstance(nrem, (int, float)) and 0 < nrem - age <= SHOP_EDGE:
        return True
    for b in (data.get("bundles") or []):
        brem = b.get("remaining")
        if isinstance(brem, (int, float)) and 0 < brem - age <= SHOP_EDGE:
            return True
    return False


def get_shop(force=False):
    """Shop mit Cache — die Angebote aendern sich nur beim Tageswechsel.

    Ohne Cache lud der Shop-Tab bei jedem Aufruf komplett neu (mehrere
    Riot-Anfragen, sichtbares Nachladen). Jetzt kommt der gespeicherte Stand
    sofort zurueck, mit heruntergezaehlter Restzeit — und erst wenn die
    Restzeit abgelaufen ist (oder jemand ausdruecklich neu laedt), fragen wir
    Riot wieder.
    """
    now = time.time()
    puuid = get_auth()["puuid"]
    ts, cached = acct_cached(puuid, "shop")     # je Account, auch ueber einen Neustart
    if not force and cached:
        age = now - ts
        if not _shop_expired(cached, age):
            return _shop_aged(cached, age)

    fresh = _fetch_shop()
    if fresh.get("ok"):
        acct_store(puuid, "shop", fresh)
        return dict(fresh, cached=False, age=0)
    if cached:      # Riot zickt -> lieber der alte Stand als eine Fehlermeldung
        aged = _shop_aged(cached, now - ts)
        aged["stale"] = True
        return aged
    return fresh


def _fetch_shop():
    auth = get_auth()
    status, st = riot_post("pd", "/store/v3/storefront/%s" % auth["puuid"], "{}")
    if status != 200 or not st:
        return {"ok": False, "error": "Shop nicht lesbar (Status %s)." % status}
    w_status, wallet = riot_get("pd", "/store/v1/wallet/%s" % auth["puuid"])
    if w_status != 200 or not isinstance(wallet, dict) or not wallet.get("Balances"):
        # Guthaben-Abfrage gescheitert: letzten bekannten Stand nehmen (bis 2.5.7 wurde ein leeres
        # Guthaben mit dem Shop bis zu 6 h gemerkt)
        prev = acct_cached(auth["puuid"], "shop")[1] or {}
        wallet = {"Balances": prev.get("wallet") or {}}

    panel = st.get("SkinsPanelLayout") or {}
    prices = {}
    for o in (panel.get("SingleItemStoreOffers") or []):
        cost = o.get("Cost") or {}
        cur, val = (list(cost.items()) + [(None, None)])[0]
        prices[o.get("OfferID")] = {"cost": val, "currency": cur}

    offers = []
    for uid in (panel.get("SingleItemOffers") or []):
        p = prices.get(uid) or {}
        offers.append({"skinLevelId": uid, "cost": p.get("cost"), "currency": p.get("currency")})

    bundles = []
    for b in ((st.get("FeaturedBundle") or {}).get("Bundles") or []):
        items = []
        for it in (b.get("Items") or []):
            info = it.get("Item") or {}
            items.append({
                "typeId": info.get("ItemTypeID"),
                "itemId": info.get("ItemID"),
                "amount": info.get("Amount"),
                "base": it.get("BasePrice"),
                "price": it.get("DiscountedPrice"),
                "discount": it.get("DiscountPercent"),
                "promo": it.get("IsPromoItem"),
            })
        bundles.append({
            "itemList": items,
            "id": b.get("DataAssetID"),
            "baseCost": b.get("TotalBaseCost", {}).get(
                "85ad13f7-3d1b-5128-9eb2-7cd8ee0b5741") if isinstance(b.get("TotalBaseCost"), dict) else None,
            "cost": b.get("TotalDiscountedCost", {}).get(
                "85ad13f7-3d1b-5128-9eb2-7cd8ee0b5741") if isinstance(b.get("TotalDiscountedCost"), dict) else None,
            "discount": b.get("TotalDiscountPercent"),
            "remaining": b.get("DurationRemainingInSeconds"),
            "items": len(b.get("Items") or []),
        })

    night = st.get("BonusStore") or None
    night_out = None
    if night:
        offers_out = []
        for o in (night.get("BonusStoreOffers") or []):
            offer = o.get("Offer") or {}
            rewards = offer.get("Rewards") or []
            # Die eigentliche Item-ID steckt in den Rewards; OfferID nur als Rückfall
            item_id = rewards[0].get("ItemID") if rewards else offer.get("OfferID")
            type_id = rewards[0].get("ItemTypeID") if rewards else None
            base = list((offer.get("Cost") or {}).values()) or [None]
            disc = list((o.get("DiscountCosts") or {}).values()) or [None]
            offers_out.append({
                "skinLevelId": item_id,
                "typeId": type_id,
                "discount": o.get("DiscountPercent"),
                "base": base[0],
                "cost": disc[0],
                "seen": o.get("IsSeen"),
            })
        night_out = {
            "remaining": night.get("BonusStoreRemainingDurationInSeconds"),
            "offers": offers_out,
        }

    return {
        "ok": True,
        "offers": offers,
        "remaining": panel.get("SingleItemOffersRemainingDurationInSeconds"),
        "bundles": bundles,
        "night": night_out,
        "wallet": (wallet or {}).get("Balances") or {},
    }


_pregame_mid = {"id": None, "ts": 0.0}
# Seit wann kennt der Dienst welche Agentenauswahl? Daran haengt die Schutzzeit fuers
# Waehlen von Hand (MANUAL_LOCK_MIN beim Instalock). Jede frische MatchID laeuft
# ueber _pregame_note() - wer eine neue Stelle baut, muss sie auch dort durchschicken.
_pregame_seen = collections.OrderedDict()
_pregame_seen_lock = threading.Lock()


def _pregame_note(mid):
    """Frische MatchID der Agentenauswahl merken (Cache + wann zuerst gesehen)."""
    now = time.time()
    _pregame_mid["id"] = mid
    _pregame_mid["ts"] = now
    with _pregame_seen_lock:
        if mid not in _pregame_seen:
            _pregame_seen[mid] = now
            while len(_pregame_seen) > 8:
                _pregame_seen.popitem(last=False)


def manual_lock_wait(mid):
    """Sekunden, bis RankYoinker in dieser Agentenauswahl von Hand waehlen/sperren darf.
    Unbekannte Auswahl (gerade erst aufgetaucht) -> volle Schutzzeit."""
    with _pregame_seen_lock:
        seen = _pregame_seen.get(mid)
    if seen is None:
        return MANUAL_LOCK_MIN
    return max(0.0, seen + MANUAL_LOCK_MIN - time.time())


def pregame_match_id(force=False):
    """MatchID der laufenden Agentenauswahl — kurz gecacht, damit das
    3-Sekunden-Polling nicht jedes Mal zwei Riot-Anfragen braucht."""
    if not force and _pregame_mid["id"] and time.time() - _pregame_mid["ts"] < 60:
        return _pregame_mid["id"]
    auth = get_auth()
    status, j = riot_get("glz", "/pregame/v1/players/%s" % auth["puuid"])
    if status != 200 or not j or not j.get("MatchID"):
        _pregame_mid["id"] = None
        return None
    _pregame_note(j["MatchID"])
    return _pregame_mid["id"]


_pregame_cache = {"ts": 0.0, "data": None, "gen": 0, "netUntil": 0.0, "netErr": ""}
_pregame_lock = threading.Lock()
PREGAME_TTL = 0.7   # Sekunden: die Seite darf oefter fragen als wir Riot fragen
PREGAME_NET_BACKOFF = 4.0   # nach einem Netzfehler so lange nicht erneut (2.8.2)


def pregame_state():
    """Wer hat welchen Agenten gewaehlt bzw. schwebt nur darueber?

    Kurz gecacht, damit ein schnelles Polling im Browser nicht 1:1 auf Riot
    durchschlaegt — mehrere Abfragen pro Sekunde teilen sich eine Antwort.
    Immer nur eine Abfrage gleichzeitig (2.4.8.2): Dauerte eine laenger als der
    1-s-Takt der Seite, liefen vorher mehrere parallel und schrieben sich
    gegenseitig ueber. Wer waehrenddessen fragt, wartet und bekommt den Cache.
    Eine Abfrage, die vor einem eigenen Hover/Lock gestartet ist ("gen"), kommt
    nicht in den Cache - sonst sah die Seite danach noch kurz den alten Agenten.
    """
    return _pregame_state_locked()


def pregame_state_nowait():
    """Wie pregame_state(), wartet aber nicht auf eine laufende Abfrage (dann None) - fuers
    Spiel-Overlay: bei Riot-Sperren dauert eine Abfrage samt Wiederholungen laenger als dessen
    4-s-Zeitlimit, nach drei Zeitueberschreitungen leerte das Overlay alle Fenster."""
    if not _pregame_lock.acquire(blocking=False):
        return None
    try:
        return _pregame_state_locked(locked=True)
    finally:
        _pregame_lock.release()


def _pregame_state_locked(locked=False):
    if not locked:
        with _pregame_lock:
            return _pregame_state_locked(locked=True)
    now = time.time()
    if _pregame_cache["data"] and now - _pregame_cache["ts"] < PREGAME_TTL:
        return _pregame_cache["data"]
    if now < _pregame_cache["netUntil"]:
        return {"ok": False, "error": _pregame_cache["netErr"], "net": True}
    gen = _pregame_cache["gen"]
    try:
        result = _pregame_fetch()
    except (OSError, ValueError) as e:
        # 2.8.2: Riot (glz) bzw. der lokale Riot Client nicht erreichbar - kurz merken. Bis 2.8.1 fragte das
        # Spiel-Overlay (alle 0,4-1,2 s) dann jedes Mal neu und meldete jeden Fehlschlag.
        if not _net_hiccup(e):
            raise
        _pregame_cache["netUntil"] = time.time() + PREGAME_NET_BACKOFF
        _pregame_cache["netErr"] = "Riot-Server gerade nicht erreichbar (%s)." % type(e).__name__
        return {"ok": False, "error": _pregame_cache["netErr"], "net": True}
    if _pregame_cache["gen"] == gen:
        _pregame_cache["data"] = result
        _pregame_cache["ts"] = time.time()
    return result


def _pregame_invalidate():
    """Eigene Wahl sofort sichtbar machen: Cache leeren und laufende Abfragen entwerten."""
    _pregame_cache["gen"] += 1
    _pregame_cache["ts"] = 0.0


def _pregame_fetch():
    mid = pregame_match_id()
    if not mid:
        return {"ok": False, "error": "Gerade keine Agentenauswahl aktiv."}
    status, m = riot_get("glz", "/pregame/v1/matches/%s" % mid)
    if status != 200 or not m:
        mid = pregame_match_id(force=True)      # Auswahl gewechselt -> neu aufloesen
        if not mid:
            return {"ok": False, "error": "Agentenauswahl beendet."}
        status, m = riot_get("glz", "/pregame/v1/matches/%s" % mid)
        if status != 200 or not m:
            return {"ok": False, "error": "Agentenauswahl nicht lesbar (Status %s)." % status}

    raw = (m.get("AllyTeam") or {}).get("Players") or []
    ally_puuids = [p.get("Subject") for p in raw if p.get("Subject")]
    name_map = names_for_nonblocking(ally_puuids)
    loadouts_by_puuid = _pregame_loadouts_by_puuid(mid)
    players = []
    for p in raw:
        sel = p.get("CharacterSelectionState") or ""
        ident = p.get("PlayerIdentity") or {}
        subj = p.get("Subject")
        lo = (loadouts_by_puuid or {}).get(subj) or {}
        players.append({
            "puuid": subj,
            "name": name_map.get(subj) or None,
            "level": ident.get("AccountLevel"),
            "card": ident.get("PlayerCardID"),
            "agent": p.get("CharacterID") or None,
            # "" = nichts, "selected" = hovert nur, "locked" = fest gewählt
            "locked": sel == "locked",
            "hovering": sel == "selected",
            "weapons": lo.get("weapons"),
        })

    enemies = _pregame_loadouts_enemies(mid, ally_puuids, loadouts_by_puuid)
    if enemies is None:
        enemies = _pregame_enemies_best_effort(m, ally_puuids)
    # Eigene Seite: Riot nennt die Teams "Red" (greift in der ersten Hälfte an)
    # und "Blue" (verteidigt). Nach der Halbzeit wird getauscht.
    team = str((m.get("AllyTeam") or {}).get("TeamID") or "")
    side = {"red": "attack", "blue": "defense"}.get(team.lower())
    # Karte als Riot-Pfad ("/game/maps/jam/jam"): vry.exe schickt in der Agentenauswahl
    # keine, das Kopfbild blieb dort leer
    # queue: fuers Spiel-Overlay (Modus im Kopf), das seit 2.5.8 denselben Stand nimmt
    return {"ok": True, "matchId": mid, "phase": m.get("Phase"),
            "timeLeft": m.get("PhaseTimeRemainingNS"), "players": players,
            "enemies": enemies, "side": side, "map": (m.get("MapID") or "").lower() or None,
            "queue": m.get("QueueID") or ""}


UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def _jwt_payload(token):
    """JWT-Payload ohne Signaturpruefung dekodieren (nur zum Auslesen, kein Auth)."""
    try:
        parts = token.split(".")
        if len(parts) != 3:
            return None
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        return json.loads(base64.urlsafe_b64decode(padded))
    except Exception:
        return None


def _collect_strings(obj, out):
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            _collect_strings(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _collect_strings(v, out)


# Feste Socket-Uuids fuer Skin/Chroma/Buddy in einem Waffen-Loadout-Eintrag -
# identisch zu setup/build_source/src/constants.py "sockets" (dort fuer den
# INGAME-Pfad in vry.exe), hier nochmal fuer die Agentenauswahl gebraucht.
SOCKET_SKIN = "bcef87d6-209b-46c6-8b19-fbe40bd95abc"
SOCKET_SKIN_CHROMA = "3ad1b2b2-acdb-4524-852f-954a76ddae0a"

_weapons_cache = {"ts": 0.0, "data": None}
WEAPONS_TTL = 21600   # 6h - Waffen/Skins aendern sich praktisch nie zur Laufzeit

# Warden (13.06-Patch, 2026-09-22/23) fehlt bei valorant-api.com noch (Community-
# Projekt, haengt bei ganz neuen Inhalten ein paar Tage hinterher - dasselbe
# Muster wie zuvor bei Maps/Spielmodus/Fraktionen). IDs aus einem echten Live-
# Loadout (Community, 2026-09-23); Standard-Skin ist bislang die einzige
# bestaetigte Option - zwei unabhaengige Signale stimmen ueberein (weder in
# den Skin-Entitlements eines Accounts mit hunderten Skins sonst, noch auf der
# offiziellen Waffenseite taucht ein Kauf-Skin fuer Warden auf). Icon offiziell
# bei Riot selbst gehostet. Siehe auch die JS-Entsprechung addWardenFallback()
# in index.html - beide Stellen lesen von valorant-api.com und brauchen daher
# dieselbe Ergaenzung, bis die Waffe dort selbst gelistet wird.
WARDEN_UUID = "8db0a1bf-4a50-832a-4566-faaaa6d250ca"
WARDEN_STANDARD_SKIN = "61d99a36-4033-0fa9-2c94-71aaf901e120"
WARDEN_STANDARD_LEVEL = "45a2214f-4730-8c89-b0a4-a7a2b5125ac8"
WARDEN_ICON = "https://wiki.playvalorant.com/en-us/images/thumb/Warden.png/512px-Warden.png"


def _with_warden_fallback(weapons):
    if any((w.get("uuid") or "").lower() == WARDEN_UUID for w in weapons):
        return weapons   # valorant-api.com hat nachgezogen - nichts zu tun
    return weapons + [{
        "uuid": WARDEN_UUID, "displayName": "Warden", "displayIcon": WARDEN_ICON,
        "skins": [{
            "uuid": WARDEN_STANDARD_SKIN, "displayName": "Standard Warden",
            "displayIcon": WARDEN_ICON, "chromas": [],
            "levels": [{"uuid": WARDEN_STANDARD_LEVEL, "displayIcon": WARDEN_ICON}],
        }],
    }]


def _valo_weapons():
    now = time.time()
    if _weapons_cache["data"] and now - _weapons_cache["ts"] < WEAPONS_TTL:
        return _weapons_cache["data"]
    try:
        _, j = _http("https://valorant-api.com/v1/weapons")
        data = (j or {}).get("data") or []
        if data:
            data = _with_warden_fallback(data)
            _weapons_cache["data"] = data
            _weapons_cache["ts"] = now
        return data or _weapons_cache["data"] or []
    except Exception:
        return _weapons_cache["data"] or []


def _parse_pregame_weapons(loadout_obj):
    """Ein einzelnes Loadout (aus /pregame/v1/matches/{id}/loadouts) in die
    gleiche Form bringen, die der Client schon von INGAME kennt (siehe
    convertLoadoutToJsonArray in setup/build_source/src/Loadouts.py):
    {skin_item_uuid: {weapon, skinDisplayName, skinDisplayIcon}}. primarySkin()
    im Frontend pickt sich daraus selbst die konfigurierte Hauptwaffe raus,
    hier wird bewusst alles mitgeschickt.

    Die genaue Form eines Pregame-Loadout-Eintrags ist nirgends dokumentiert
    (der INGAME-Pfad in main.py nutzt "Loadout" als Zwischenschluessel, ob das
    fuer die Agentenauswahl genauso ist, war vorher nie getestet - siehe der
    lange auskommentierte Aufruf dort). Darum hier beides versuchen und bei
    jedem unerwarteten Fehler einfach nichts liefern statt das ganze Polling
    mitzureissen - ein fehlender Skin ist unschoen, ein kaputtes Polling waere
    schlimmer.
    """
    try:
        items = (loadout_obj or {}).get("Items")
        if not isinstance(items, dict):
            items = ((loadout_obj or {}).get("Loadout") or {}).get("Items")
        if not isinstance(items, dict):
            return None
        weapons = _valo_weapons()
        if not weapons:
            return None
        by_uuid = {w["uuid"].lower(): w for w in weapons if w.get("uuid")}
        out = {}
        for weapon_uuid, item in items.items():
            weapon = by_uuid.get(str(weapon_uuid).lower())
            if not weapon:
                continue
            sockets_data = (item or {}).get("Sockets") or {}
            skin_id = ((sockets_data.get(SOCKET_SKIN) or {}).get("Item") or {}).get("ID")
            if not skin_id:
                continue
            skin = next((s for s in (weapon.get("skins") or [])
                         if (s.get("uuid") or "").lower() == str(skin_id).lower()), None)
            if not skin:
                continue
            weapon_name = weapon.get("displayName") or ""
            entry = {
                "weapon": weapon_name,
                "skinDisplayName": (skin.get("displayName") or "").replace(
                    " " + weapon_name, ""),
            }
            chroma_id = ((sockets_data.get(SOCKET_SKIN_CHROMA) or {}).get("Item") or {}).get("ID")
            chroma = next((c for c in (skin.get("chromas") or [])
                           if (c.get("uuid") or "").lower() == str(chroma_id or "").lower()), None)
            icon = ((chroma or {}).get("displayIcon") or (chroma or {}).get("fullRender")
                    or skin.get("displayIcon")
                    or ((skin.get("levels") or [{}])[0]).get("displayIcon"))
            if (skin.get("displayName") or "").startswith(("Standard", "Melee")):
                icon = weapon.get("displayIcon")
            if icon:
                entry["skinDisplayIcon"] = icon
            out[str(skin_id)] = entry
        return out or None
    except Exception:
        return None


_pregame_loadouts_cache = {"mid": None, "ts": 0.0, "data": None, "good": None, "goodTs": 0.0}
PREGAME_LOADOUTS_HOLD = 12.0  # so lange gilt nach einem Fehlschlag der letzte gute Stand derselben Auswahl
PREGAME_LOADOUTS_TTL = 1.5   # etwas grosszuegiger als PREGAME_TTL - deutlich teurer pro Aufruf


def _pregame_loadouts_by_puuid(mid):
    """Ein Aufruf von /pregame/v1/matches/{id}/loadouts deckt BEIDE Teams ab -
    liefert je Spieler-Puuid {"agent": <uuid-oder-None>, "weapons": <dict-oder-None>}.

    Dieser Endpunkt existiert, damit der offizielle Client schon waehrend der
    Agentenauswahl weiss, welche Waffen-Skins spaeter im Killfeed auftauchen -
    dafuer braucht er die Loadouts BEIDER Teams, nicht nur der eigenen Seite.
    Im Gegensatz zum Haupt-Match-Endpunkt (der Gegner-Puuids in normalen
    Matches bewusst zurueckhaelt) gibt Riot hier zuverlaessig alle zehn
    Spieler mit "Subject" (Puuid) und "CharacterID" (gewaehlter Agent) heraus.
    Ein Tipp aus der Community, danke dafuer.

    Kurz gecacht, weil sowohl /api/pregame (1s-Polling) als auch /api/premades
    ihn kurz hintereinander brauchen koennen. None bei jedem Fehler, damit
    Aufrufer sauber auf ihre jeweilige Bestenfalls-Methode zurueckfallen.
    """
    now = time.time()
    if (_pregame_loadouts_cache["mid"] == mid and _pregame_loadouts_cache["data"] is not None
            and now - _pregame_loadouts_cache["ts"] < PREGAME_LOADOUTS_TTL):
        return _pregame_loadouts_cache["data"]
    try:
        status, j = riot_get("glz", "/pregame/v1/matches/%s/loadouts" % mid)
        if status != 200 or not isinstance(j, dict):
            out = None
        else:
            out = {}
            for entry in (j.get("Loadouts") or []):
                subj = entry.get("Subject")
                if subj:
                    out[subj] = {
                        "agent": entry.get("CharacterID") or None,
                        "weapons": _parse_pregame_weapons(entry),
                    }
    except Exception:
        out = None
    c = _pregame_loadouts_cache
    if out is not None:
        c.update({"good": out, "goodTs": now})
    elif c["mid"] == mid and c["good"] is not None and now - c["goodTs"] < PREGAME_LOADOUTS_HOLD:
        # Bis 2.5.7 gab ein einzelner 429/Timeout hier None -> Gegner (Seite) verschwanden kurz und die
        # Party-Erkennung ersetzte ihren Stand durch einen nur mit dem eigenen Team
        out = c["good"]
    if c["mid"] != mid:
        c.update({"good": out, "goodTs": now if out is not None else 0.0})
    c.update({"mid": mid, "ts": now, "data": out})
    return out


def _pregame_loadouts_enemies(mid, ally_puuids, loadouts_by_puuid=None):
    """Gegnerliste (Rang+Agent+Skins) ueber _pregame_loadouts_by_puuid.

    Gibt bei Erfolg eine (moeglicherweise leere) Liste zurueck, bei jedem
    Fehler None - der Aufrufer faellt dann auf die bisherige Bestenfalls-
    Methode zurueck, statt den ganzen Aufruf scheitern zu lassen.
    """
    try:
        if loadouts_by_puuid is None:
            loadouts_by_puuid = _pregame_loadouts_by_puuid(mid)
        if loadouts_by_puuid is None:
            return None

        skip = set(ally_puuids) | {get_auth()["puuid"]}
        candidates = [u for u in loadouts_by_puuid if u not in skip]
        if not candidates:
            return []

        name_map = names_for_nonblocking(candidates)
        enemy_puuids = [u for u in candidates if name_map.get(u)]
        if not enemy_puuids:
            return []

        # nicht auf pd warten (siehe names_for) - Raenge kommen im naechsten Poll
        ranks = {u: mmr_summary_nonblocking(u) for u in enemy_puuids}
        # Community-Idee: meistgespielter Agent der Gegner schon in der
        # Agentenauswahl. Bewusst NICHT blockierend (siehe
        # most_played_agent_nonblocking) - das koennte pro Spieler bis zu vier
        # zusaetzliche Riot-Aufrufe brauchen, und /api/pregame wird jede
        # Sekunde neu abgefragt; das soll dadurch nicht spuerbar langsamer
        # werden. Taucht einfach im naechsten Poll auf, sobald es da ist.
        history = {u: most_played_agent_nonblocking(u) for u in enemy_puuids}
        return [{
            "puuid": u,
            "name": name_map.get(u),
            "agent": loadouts_by_puuid[u].get("agent"),
            "weapons": loadouts_by_puuid[u].get("weapons"),
            "rank": ranks[u].get("rank"),
            "rr": ranks[u].get("rr"),
            "peakRank": ranks[u].get("peakRank"),
            "peakRankAct": ranks[u].get("peakRankAct"),
            "mostPlayedAgent": (history.get(u) or {}).get("agent"),
            "mostPlayedAgentCount": (history.get(u) or {}).get("count"),
            "mostPlayedAgentGames": (history.get(u) or {}).get("games"),
        } for u in enemy_puuids]
    except Exception:
        return None


def _pregame_enemies_best_effort(match_json, ally_puuids):
    """Gegner-Raenge in der Agentenauswahl -- nur ein Versuch, kein Verlass.

    Riot schickt AllyTeam/EnemyTeam waehrend der Auswahl bewusst so, dass
    normale Ranked-/Unrated-Spiele keine Gegner-Puuids preisgeben (Schutz vor
    Dodging nach Rang). Trotzdem gibt es Sonderfaelle (z. B. Custom-Games mit
    bekannten Teilnehmern), in denen Riot mehr in der Antwort mitschickt, als
    die offiziell dokumentierten Felder ("EnemyTeam", "TeamMatchToken") nahe-
    legen. Statt uns auf einen exakten Feldnamen zu verlassen (der sich schon
    mehrfach geaendert hat, siehe Patch-Hinweise weiter oben), sammeln wir
    JEDEN String in der Antwort ein, dekodieren darin gefundene JWTs mit und
    filtern am Ende auf alles, was wie eine Puuid aussieht. Ergebnis wird ueber
    den Namensdienst geprueft: Match-/Party-/Queue-IDs sind zufaellig auch
    UUID-foermig, aber nur echte Accounts bekommen einen Namen zurueck.
    """
    try:
        strings = []
        _collect_strings(match_json, strings)
        for s in list(strings):
            if s.count(".") == 2 and len(s) > 20:
                payload = _jwt_payload(s)
                if payload:
                    _collect_strings(payload, strings)

        found = set()
        for s in strings:
            found.update(UUID_RE.findall(s))

        skip = set(ally_puuids) | {get_auth()["puuid"]}
        candidates = [u for u in found if u not in skip]
        if not candidates:
            return []

        name_map = names_for_nonblocking(candidates)
        enemy_puuids = [u for u in candidates if name_map.get(u)][:5]
        if not enemy_puuids:
            return []

        ranks = {u: mmr_summary_nonblocking(u) for u in enemy_puuids}
        return [{
            "puuid": u,
            "name": name_map.get(u),
            "rank": ranks[u].get("rank"),
            "rr": ranks[u].get("rr"),
            "peakRank": ranks[u].get("peakRank"),
            "peakRankAct": ranks[u].get("peakRankAct"),
        } for u in enemy_puuids]
    except Exception:
        return []


def dodge_pregame():
    """Verlaesst die laufende Agentenauswahl -> Queue wird gedodged."""
    auth = get_auth()
    status, j = riot_get("glz", "/pregame/v1/players/%s" % auth["puuid"])
    if status != 200 or not j:
        return {"ok": False, "error": "Gerade keine Agentenauswahl aktiv (Status %s)." % status}
    match_id = j.get("MatchID")
    if not match_id:
        return {"ok": False, "error": "Keine Match-ID in der Agentenauswahl gefunden."}
    status, _ = riot_post("glz", "/pregame/v1/matches/%s/quit" % match_id)
    if status in (200, 204):
        record_feature("dodge")
        return {"ok": True, "matchId": match_id}
    return {"ok": False, "error": "Verlassen fehlgeschlagen (Status %s)." % status}


# ============================ Instalock ============================
# Früher lief der Instalock komplett im Browser (setInterval + setTimeout).
# Sobald der Tab in den Hintergrund rutschte, drosselte der Browser beide
# Timer auf etwa einen Aufruf pro Minute — aus 7 Sekunden Verzögerung wurden
# so schnell 50, und mit geschlossenem Tab passierte gar nichts mehr.
# Darum tickt die Uhr jetzt hier: Der Dienst läuft unabhängig vom Browser,
# die Seite zeigt nur noch an, was der Dienst ohnehin tut.

IL_TICK = 0.2             # Takt des Waechters (Genauigkeit des Ausloesens)
IL_POLL = 0.6             # so oft wird auf eine neue Agentenauswahl geprueft
IL_LOCK_TRIES = 10        # ganz zu Beginn der Auswahl lehnt Riot gerne mal ab
IL_LOCK_GAP = 0.35

# Fest vorgegeben, NICHT vom Client uebernehmbar (siehe instalock_arm unten) -
# genau diese zufaellige 11-12s-Verzoegerung ist die ganze Begruendung dafuer,
# dass Instalock kein verbotenes Instant-Lock-Tool ist (siehe die Risiko-
# Bestaetigung in index.html). Wuerde der Server einen vom Client geschickten
# delay/jitter-Wert uebernehmen, koennte jeder ueber ein manipuliertes
# index.html oder eine direkte Anfrage an /api/instalock/arm auf 0s stellen.
IL_DELAY = 11.5
IL_JITTER = 0.5
# Dieselbe Schutzzeit gilt fuers Hovern und Sperren von Hand ueber RankYoinker
# (Agentenauswahl im Overlay, auch am Handy) - auch ohne scharfen Instalock. Gezaehlt ab dem
# ersten Sehen der Auswahl (_pregame_note), geprueft im Dienst (agent_action).
MANUAL_LOCK_MIN = IL_DELAY - IL_JITTER
MANUAL_LOCK_GRACE = 1.0   # so knapp zu frueh wartet der Dienst einfach kurz

_il_lock = threading.Lock()
_il = {
    "on": False,          # scharf?
    "agent": None,        # Agenten-UUID
    "name": "",           # Anzeigename (nur fuer Meldungen)
    "delay": IL_DELAY,    # Verzoegerung in Sekunden (fest, siehe oben)
    "jitter": IL_JITTER,  # zufaellige Streuung +/- Sekunden (fest, siehe oben)
    "match": None,        # Agentenauswahl, auf die gefeuert wird
    "fireAt": 0.0,        # Zeitpunkt des Sperrens
    "planned": 0.0,       # tatsaechlich gewuerfelte Verzoegerung
    "status": "off",      # off | armed | waiting | locked | done | error
    "message": "",
    "at": 0.0,            # wann zuletzt gefeuert wurde
    "lockedAt": 0.0,       # wann zuletzt gesperrt wurde (fuer den Timeout in Phase 3)
    "free": 1,            # so viele Matches noch ohne Nachfrage, das naechste eingeschlossen
    "ingameMatch": None,  # Match, in dem zuletzt gesperrt wurde (Phase 4)
    "ingameAt": 0.0,
    "askAt": 0.0,         # seit wann die Frage nach dem Match offen ist (Phase 5)
    "asked": False,       # Fenster ueber VALORANT fuer diese Frage schon gestartet?
    "gen": 0,             # zaehlt jede Zustandsaenderung (fuer die Oberflaeche)
    "picked": None,       # nur bei agent == "random": tatsaechlich gesperrter Agent (erst nach dem Sperren bekannt)
    "pickedName": "",
    "seen": False,        # VALORANT seit dem Scharfschalten laufend gesehen? (Schliessen -> Pause)
    "acctGen": 0,         # _account["gen"] beim Scharfschalten (Kontowechsel -> Pause)
    "reason": "",         # warum pausiert: noanswer | closed | account (Text in der Oberflaeche)
    "always": False,      # Einstellung "Instalock bleibt immer an" (2.7.4, siehe unten)
    "skip": None,         # nur "always": Auswahl, in der das Sperren schon fehlschlug (nicht nochmal)
}
_il_poll = {"ts": 0.0}
_GAME_RUNNING = ("MENUS", "PREGAME", "INGAME")

# ---- Zufaelliger Agent (2.6.0, Fun-Feature) ----
# agent == "random": gewuerfelt wird erst beim Sperren, die Oberflaeche erfaehrt den Agenten erst danach.
# Nur Agenten, die das EINGELOGGTE Konto besitzt (Entitlements frisch von Riot + Grund-Agenten), ohne die,
# die ein Mitspieler schon gesperrt hat. Grund-Agenten aus valorant-api (isBaseContent), sonst diese:
IL_RANDOM = "random"
BASE_AGENTS = {
    "add6443a-41bd-e414-f6ad-e58d267f4e95",   # Jett
    "eb93336a-449b-9c1b-0a54-a891f7921d69",   # Phoenix
    "569fdd95-4d10-43ab-ca70-79becc718b46",   # Sage
    "320b2a48-4d9b-a075-30f1-1f93a9b638fa",   # Sova
    "9f0d8ba9-4140-b941-57d3-a7ad57c6b417",   # Brimstone
}


def _random_agent_candidates(mid):
    owned = {str(a).lower() for a in owned_agents()}
    _vapi_ensure()
    known = _vapi.get("agents") or {}
    base = {u for u, a in known.items() if a.get("base")} or set(BASE_AGENTS)
    pool = owned | base
    if known:
        pool &= set(known)          # nur spielbare Agenten (keine entfernten/unbekannten Eintraege)
    taken = set()
    try:
        me = get_auth()["puuid"]
        status, m = riot_get("glz", "/pregame/v1/matches/%s" % mid)
        for pl in (((m or {}).get("AllyTeam") or {}).get("Players") or []) if status == 200 else []:
            if pl.get("Subject") != me and pl.get("CharacterSelectionState") == "locked" and pl.get("CharacterID"):
                taken.add(pl["CharacterID"].lower())
    except Exception:
        pass
    cands = list(pool - taken)
    random.shuffle(cands)
    return cands

# Nach dem Sperren ist noch nicht sicher, dass daraus ein echtes Spiel wird —
# wird das Match gedodged, landet man in einer neuen Agentenauswahl. Darum
# bleibt der Instalock nach dem Sperren scharf und feuert im Dodge-Fall erneut.
# Sicherheitsnetz, falls das echte Spiel nie erkannt wird (API-Aussetzer o.ä.):
IL_LOCKED_TIMEOUT = 180.0
IL_DODGE_MENU = 3.0       # so lange muss nach dem Sperren das Menue stehen, damit es als Dodge gilt

# ---- Instalock bleibt aktiv (2.5.5, Nutzerwunsch) ----
# Nach einem Match, in dem er gesperrt hat, bleibt der Instalock an und fragt: ein
# kleines Fenster ueber VALORANT (il_popup.py, eigener Prozess) und dieselbe Frage im
# Overlay - "Weiter mit Jett?" Ja / Nein, dazu "die naechsten 3 Matches nicht fragen".
# Ohne Antwort bis zur naechsten Agentenauswahl pausiert er (Wunsch des Nutzers):
# gesperrt wird dann nicht, im Overlay wieder einschalten.
IL_FREE_YES = 1               # "Ja": das naechste Match
IL_FREE_SKIP = 3              # "Ja" + Haken: die naechsten 3 Matches ohne Nachfrage
IL_INGAME_MAX = 3 * 3600      # Sicherheitsnetz, falls das Matchende nie erkannt wird
IL_ASK_MAX = 15 * 60          # so lange bleibt die Frage hoechstens offen, dann Pause
IL_POPUP_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "il_popup.py")

# ---- "Instalock bleibt immer an" (2.7.4, Nutzerwunsch aus der Community) ----
# Einstellung (Allgemein), gespeichert in vry_instalock.json ("always"), unabhaengig vom Scharfschalten.
# An: keine Frage nach dem Match, kein Pausieren, wenn VALORANT geschlossen wird oder das Matchende
# nicht erkannt wird, und ein scharfer Instalock ueberlebt auch einen Neustart des PCs. Ein
# Kontowechsel pausiert weiterhin (2.6.1: anderes Konto = evtl. Agent nicht freigeschaltet).

# Der Instalock lag bisher nur im Arbeitsspeicher: Wird der Dienst beendet
# (Absturz, Update, Neustart), war das Scharfschalten still weg — man merkt es
# erst, wenn in der Agentenauswahl nichts passiert. Darum liegt der Stand jetzt
# auf der Platte und wird beim Start zurückgeholt.
INSTALOCK_FILE = os.path.join(DATA_DIR, "vry_instalock.json")
IL_RESUME_MAX = 600      # Sekunden: aelteres Scharfschalten NICHT wiederbeleben


def _il_save():
    """Aktuellen Stand sichern (ohne Sperre aufzurufen — Aufrufer haelt sie)."""
    try:
        _save_json(INSTALOCK_FILE, {
            "on": bool(_il["on"]), "agent": _il["agent"], "name": _il["name"],
            "delay": _il["delay"], "jitter": _il["jitter"], "savedAt": time.time(),
            "status": _il["status"], "free": _il["free"], "ingameMatch": _il["ingameMatch"],
            "ingameAt": _il["ingameAt"], "askAt": _il["askAt"],
            "always": bool(_il["always"]),
        })
    except Exception:
        pass


def _il_restore():
    """Beim Dienststart: Agent/Verzoegerung uebernehmen, ein frisches
    Scharfschalten wieder aufnehmen.

    Bewusst mit Verfallszeit: Ein Instalock von gestern soll nicht Tage spaeter
    plotzlich einen Agenten sperren — nur ein Neustart mitten in der Sitzung
    darf ihn ueberleben.
    """
    data = _load_json(INSTALOCK_FILE)
    if not isinstance(data, dict):
        return
    always = bool(data.get("always"))
    if not data.get("agent"):
        with _il_lock:
            _il["always"] = always
        return
    now = time.time()
    on, st = bool(data.get("on")), data.get("status")
    upd = {
        "agent": data.get("agent"), "name": data.get("name") or "",
        "delay": IL_DELAY,
        "jitter": IL_JITTER,
        "on": False, "status": "off", "message": "",
        "match": None, "fireAt": 0.0, "planned": 0.0,
        "free": max(1, int(data.get("free") or 1)), "ingameMatch": None, "ingameAt": 0.0,
        "askAt": 0.0, "asked": False, "seen": False, "acctGen": _account["gen"], "reason": "",
        "always": always,
    }
    ingame_at, ask_at = float(data.get("ingameAt") or 0), float(data.get("askAt") or 0)
    if on and always:
        # "Bleibt immer an": ohne Verfallszeit wieder scharf (auch nach einem PC-Neustart)
        upd.update({"on": True, "status": "armed", "message": "Wartet auf die naechste Agentenauswahl."})
    elif on and st == "ingame" and data.get("ingameMatch") and now - ingame_at < IL_INGAME_MAX:
        # Neustart mitten im Match (z.B. Update): nach dem Match trotzdem fragen
        upd.update({"on": True, "status": "ingame", "ingameMatch": data["ingameMatch"], "ingameAt": ingame_at})
    elif on and st == "ask" and now - ask_at < IL_ASK_MAX:
        upd.update({"on": True, "status": "ask", "askAt": ask_at})     # Fenster kommt im naechsten Takt wieder
    elif on and now - float(data.get("savedAt") or 0) < IL_RESUME_MAX:
        upd.update({"on": True, "status": "armed", "message": "Dienst neu gestartet — Instalock wieder scharf."})
    elif st == "paused":
        upd.update({"status": "paused", "message": "Instalock pausiert."})
    with _il_lock:
        _il.update(upd)


def _pregame_id_fresh():
    """MatchID der Agentenauswahl OHNE Cache.

    Der Instalock darf nie eine alte ID erwischen — sonst sperrt er beim
    naechsten Match in die vorige Auswahl hinein. Der gemeinsame Cache wird
    dabei gleich mit aktualisiert.
    """
    auth = get_auth()
    status, j = riot_get("glz", "/pregame/v1/players/%s" % auth["puuid"])
    if status != 200 or not j or not j.get("MatchID"):
        return None
    _pregame_note(j["MatchID"])
    return j["MatchID"]


def instalock_state():
    with _il_lock:
        remaining = (max(0.0, _il["fireAt"] - time.time())
                     if _il["status"] == "waiting" else 0.0)
        return {
            "ok": True, "on": bool(_il["on"]), "agent": _il["agent"],
            "name": _il["name"], "delay": _il["delay"], "jitter": _il["jitter"],
            "status": _il["status"], "message": _il["message"],
            "matchId": _il["match"], "remaining": round(remaining, 1),
            "planned": round(_il["planned"], 1), "at": int(_il["at"]),
            "free": _il["free"], "skipN": IL_FREE_SKIP,
            "askLeft": (int(max(0, _il["askAt"] + IL_ASK_MAX - time.time()))
                        if _il["status"] == "ask" else 0),
            "gen": _il["gen"],
            "random": _il["agent"] == IL_RANDOM,
            "picked": _il.get("picked"), "pickedName": _il.get("pickedName") or "",
            "reason": _il["reason"],
            "always": bool(_il["always"]),
        }


def instalock_arm(body):
    """Scharf schalten. Die Seite darf das jederzeit erneut schicken —
    zuletzt gewinnt, ohne dass eine laufende Verzoegerung durcheinanderkommt.

    delay/jitter kommen bewusst NICHT aus body - siehe IL_DELAY/IL_JITTER
    oben, fest im Dienst vorgegeben."""
    agent = (body or {}).get("agent")
    if not agent:
        return {"ok": False, "error": "Kein Agent angegeben."}
    with _il_lock:
        _il.update({
            "on": True, "agent": agent, "name": (body or {}).get("name") or "",
            "delay": IL_DELAY,
            "jitter": IL_JITTER,
            "match": None, "fireAt": 0.0, "planned": 0.0, "status": "armed",
            "lockedAt": 0.0, "free": IL_FREE_YES, "ingameMatch": None, "ingameAt": 0.0,
            "askAt": 0.0, "asked": False, "picked": None, "pickedName": "", "skip": None,
            "seen": _game["state"] in _GAME_RUNNING, "acctGen": _account["gen"], "reason": "",
            "message": "Wartet auf die naechste Agentenauswahl.",
            "gen": _il["gen"] + 1,
        })
        _il_save()
    _il_popup_close()
    _il_poll["ts"] = 0.0        # sofort nachsehen, nicht erst im naechsten Takt
    record_feature("instalock_random" if agent == IL_RANDOM else "instalock_armed")
    return instalock_state()


def instalock_disarm():
    with _il_lock:
        _il.update({"on": False, "status": "off", "message": "", "match": None,
                    "fireAt": 0.0, "planned": 0.0, "ingameMatch": None, "askAt": 0.0,
                    "asked": False, "gen": _il["gen"] + 1})
        _il_save()
    _il_popup_close()
    return instalock_state()


def instalock_set_always(on):
    """Einstellung "Instalock bleibt immer an". Steht gerade die Frage nach dem Match offen,
    gilt das Einschalten als "Ja"."""
    on = bool(on)
    with _il_lock:
        changed = bool(_il["always"]) != on
        _il["always"] = on
        open_q = on and bool(_il["on"]) and _il["status"] == "ask"
        if changed:
            _il["gen"] += 1
        _il_save()
    if open_q:
        instalock_answer("yes")
    if on and changed:
        record_feature("instalock_always")
    return instalock_state()


def _il_rearm(message):
    """Wieder scharf fuer die naechste Agentenauswahl (Modus "bleibt immer an")."""
    with _il_lock:
        if not _il["on"]:
            return
        _il.update({"status": "armed", "match": None, "fireAt": 0.0, "planned": 0.0,
                    "lockedAt": 0.0, "ingameMatch": None, "ingameAt": 0.0, "askAt": 0.0,
                    "asked": False, "message": message, "reason": "", "gen": _il["gen"] + 1})
        _il_save()
    _il_popup_close()
    _il_poll["ts"] = 0.0


def _il_pause(message, reason="noanswer"):
    """Keine Antwort, Matchende nicht erkennbar, VALORANT geschlossen oder Konto
    gewechselt: nicht sperren, bis man im Overlay wieder einschaltet. Agent bleibt gewaehlt."""
    with _il_lock:
        _il.update({"on": False, "status": "paused", "message": message, "reason": reason, "match": None,
                    "fireAt": 0.0, "planned": 0.0, "ingameMatch": None, "askAt": 0.0,
                    "asked": False, "at": time.time(), "gen": _il["gen"] + 1})
        _il_save()
    _il_popup_close()


def instalock_answer(answer):
    """Antwort auf "Weiter mit <Agent>?" - aus dem Fenster ueber VALORANT oder dem Overlay.
    yes = naechstes Match, yes3 = die naechsten IL_FREE_SKIP Matches ohne Nachfrage, no = aus."""
    if answer not in ("yes", "yes3", "no"):
        return {"ok": False, "error": "Unbekannte Antwort."}
    with _il_lock:
        open_q = bool(_il["on"]) and _il["status"] == "ask"
        if open_q:
            if answer == "no":
                _il.update({"on": False, "status": "off", "message": "", "askAt": 0.0,
                            "asked": False, "gen": _il["gen"] + 1})
            else:
                _il.update({"status": "armed", "free": IL_FREE_SKIP if answer == "yes3" else IL_FREE_YES,
                            "match": None, "fireAt": 0.0, "planned": 0.0, "lockedAt": 0.0,
                            "askAt": 0.0, "asked": False,
                            "message": "Wartet auf die naechste Agentenauswahl.",
                            "gen": _il["gen"] + 1})
            _il_save()
    _il_popup_close()
    if not open_q:
        return dict(instalock_state(), ok=False, error="Gerade keine Frage offen.")
    _il_poll["ts"] = 0.0
    record_feature("instalock_keep_" + answer)
    return instalock_state()


# ---- Fenster ueber VALORANT (il_popup.py) ----
# Eigener Prozess: ein Fehler in den Win32-Aufrufen dort reisst den Dienst nicht mit.
# Antwort kommt als Exit-Code zurueck (siehe EXIT_* in il_popup.py). Klappt das Fenster
# nicht (exklusives Vollbild, Fehler), bleibt die Frage im Overlay - und ohne Antwort
# pausiert der Instalock ohnehin.
IL_POPUP_CFG = os.path.join(DATA_DIR, "il-popup.json")
IL_POPUP_ERR = os.path.join(DATA_DIR, "il-popup-error.txt")
_IL_POPUP_EXIT = {10: "yes", 13: "yes3", 20: "no", 30: None}
_il_popup = {"proc": None}
_il_popup_lock = threading.Lock()

_IL_POPUP_STRINGS = {
    "de": {"title": "Weiter mit {agent}?", "body": "Soll Instalock {agent} auch im nächsten Match locken? Ohne Antwort pausiert er.",
           "skip": "Die nächsten {n} Matches nicht fragen", "yes": "Ja", "no": "Nein"},
    "en": {"title": "Keep going with {agent}?", "body": "Should Instalock lock {agent} in the next match too? No answer pauses it.",
           "skip": "Don't ask for the next {n} matches", "yes": "Yes", "no": "No"},
    "pl": {"title": "Dalej {agent}?", "body": "Czy Instalock ma zablokować {agent} także w następnym meczu? Bez odpowiedzi zostanie wstrzymany.",
           "skip": "Nie pytaj przez następne {n} mecze", "yes": "Tak", "no": "Nie"},
    "fr": {"title": "Continuer avec {agent} ?", "body": "L'Instalock doit-il aussi verrouiller {agent} au prochain match ? Sans réponse, il se met en pause.",
           "skip": "Ne plus demander pendant {n} matchs", "yes": "Oui", "no": "Non"},
    "es": {"title": "¿Seguir con {agent}?", "body": "¿Instalock debe bloquear a {agent} también en la próxima partida? Sin respuesta, se pausa.",
           "skip": "No preguntar en las próximas {n} partidas", "yes": "Sí", "no": "No"},
    "tr": {"title": "{agent} ile devam mı?", "body": "Instalock bir sonraki maçta da {agent} kilitlesin mi? Cevap verilmezse duraklatılır.",
           "skip": "Sonraki {n} maçta sorma", "yes": "Evet", "no": "Hayır"},
    "ko": {"title": "{agent}(으)로 계속할까요?", "body": "다음 매치에서도 인스타락이 {agent}을(를) 고정할까요? 응답이 없으면 일시 중지됩니다.",
           "skip": "다음 {n}매치 동안 묻지 않기", "yes": "예", "no": "아니요"},
    "pt": {"title": "Continuar com {agent}?", "body": "O Instalock deve travar {agent} também na próxima partida? Sem resposta, ele pausa.",
           "skip": "Não perguntar nas próximas {n} partidas", "yes": "Sim", "no": "Não"},
    "ru": {"title": "Дальше на {agent}?", "body": "Instalock залочит {agent} и в следующем матче? Без ответа он встанет на паузу.",
           "skip": "Не спрашивать следующие {n} матча", "yes": "Да", "no": "Нет"},
    "ja": {"title": "{agent}で続けますか？", "body": "次のマッチでもインスタロックで{agent}をロックしますか？応答がない場合は一時停止します。",
           "skip": "次の{n}マッチは確認しない", "yes": "はい", "no": "いいえ"},
}
_IL_POPUP_FONTS = {"ko": "Malgun Gothic", "ja": "Yu Gothic UI"}


def _il_popup_open(agent_id, name, ask_at):
    """Fenster starten (nur Windows). Laeuft im eigenen Thread - das Agentenbild kann
    beim ersten Mal ein paar Sekunden laden."""
    try:
        if os.name != "nt" or not os.path.exists(IL_POPUP_FILE):
            return
        lang = _heartbeat_lang()
        strings = _IL_POPUP_STRINGS.get(lang) or _IL_POPUP_STRINGS["en"]
        agent = name or "Agent"
        icon = None
        if agent_id and UUID_RE.fullmatch(str(agent_id)):
            url = "https://media.valorant-api.com/agents/%s/displayicon.png" % str(agent_id).lower()
            if img_get(url):
                path = os.path.join(IMG_CACHE_DIR, hashlib.sha256(url.encode("utf-8")).hexdigest())
                icon = path if os.path.exists(path) else None
        cfg = {"eyebrow": "INSTALOCK", "title": strings["title"].format(agent=agent),
               "body": strings["body"].format(agent=agent), "skip": strings["skip"].format(n=IL_FREE_SKIP),
               "yes": strings["yes"], "no": strings["no"], "icon": icon, "font": _IL_POPUP_FONTS.get(lang),
               "parentPid": os.getpid(), "timeout": max(30, IL_ASK_MAX - (time.time() - ask_at)) + 30,
               "errFile": IL_POPUP_ERR}
        try:
            cfg["accent"] = ovl_settings().get("accent")
        except Exception:
            pass
        _save_json(IL_POPUP_CFG, cfg)
        exe = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
        if not os.path.exists(exe):
            exe = sys.executable
        with _il_popup_lock:
            with _il_lock:
                still = _il["status"] == "ask" and _il["askAt"] == ask_at
            old = _il_popup["proc"]
            if not still or (old and old.poll() is None):
                return
            _il_popup["proc"] = _sp_popen([exe, IL_POPUP_FILE, IL_POPUP_CFG], cwd=os.path.dirname(IL_POPUP_FILE),
                                                 creationflags=CREATE_NO_WINDOW)
    except Exception as e:
        report_error("il-popup", e)


def _il_popup_poll():
    """Antwort aus dem Fenster abholen. None = noch offen, geschlossen oder Fehler."""
    with _il_popup_lock:
        proc = _il_popup["proc"]
        if not proc:
            return None
        code = proc.poll()
        if code is None:
            return None
        _il_popup["proc"] = None
    if code in _IL_POPUP_EXIT:
        return _IL_POPUP_EXIT[code]
    tail = ""
    try:
        with open(IL_POPUP_ERR, encoding="utf-8", errors="replace") as fh:
            tail = fh.read()[-400:]
        os.remove(IL_POPUP_ERR)
    except OSError:
        pass
    report_error("il-popup", RuntimeError("Fenster beendet mit Code %s %s" % (code, tail.strip())))
    return None


def _il_popup_close():
    """Fenster weg (Antwort kam aus dem Overlay, Pause, neue Auswahl, ...)."""
    with _il_popup_lock:
        proc, _il_popup["proc"] = _il_popup["proc"], None
    if proc and proc.poll() is None:
        try:
            proc.terminate()
        except Exception:
            pass


def _il_finish(ok, message):
    with _il_lock:
        _il.update({"on": False, "at": time.time(), "fireAt": 0.0,
                    "status": "done" if ok else "error", "message": message,
                    "gen": _il["gen"] + 1})
        _il_save()


def _il_fail(mid, message):
    """Sperren fehlgeschlagen. Normal: aus mit Fehler. Mit "bleibt immer an": scharf bleiben,
    aber diese Auswahl auslassen (sonst wuerde er sofort wieder feuern)."""
    with _il_lock:
        if _il["on"] and _il["always"]:
            _il.update({"status": "armed", "match": None, "fireAt": 0.0, "planned": 0.0,
                        "lockedAt": 0.0, "skip": mid, "message": message, "reason": "lockfail",
                        "at": time.time(), "gen": _il["gen"] + 1})
            _il_save()
            return
    _il_finish(False, message)


def _instalock_tick():
    with _il_lock:
        if not _il["on"]:
            return
        status, agent, name = _il["status"], _il["agent"], _il["name"]
        mid, fire_at = _il["match"], _il["fireAt"]
        delay, jitter = _il["delay"], _il["jitter"]
        locked_at = _il["lockedAt"]
        free, ingame_mid, ingame_at = _il["free"], _il["ingameMatch"], _il["ingameAt"]
        ask_at, asked = _il["askAt"], _il["asked"]
        seen, acct_gen = _il["seen"], _il["acctGen"]
        always = bool(_il["always"])

    # VALORANT neu gestartet oder Konto gewechselt: aus (bis 2.6.0 blieb ein scharfer Instalock
    # einfach an und sperrte im naechsten Spiel - auch auf dem anderen Konto). Nur ein Schliessen
    # NACH dem Scharfschalten zaehlt - scharf schalten, bevor VALORANT laeuft, bleibt moeglich.
    if _account["gen"] != acct_gen:
        _il_pause("Konto gewechselt — Instalock pausiert.", "account")
        return
    gst = _game["state"]
    if gst in _GAME_RUNNING and not seen:
        with _il_lock:
            _il["seen"] = True
    elif gst == "offline" and seen:
        if always:
            # bleibt scharf; laufende Auswahl/Match ist mit dem Schliessen vorbei
            with _il_lock:
                _il["seen"] = False
            if status != "armed":
                _il_rearm("VALORANT geschlossen — wartet auf die naechste Agentenauswahl.")
            return
        _il_pause("VALORANT geschlossen — Instalock pausiert.", "closed")
        return

    # --- Phase 1: auf eine Agentenauswahl warten ---
    if status == "armed":
        now = time.time()
        if now - _il_poll["ts"] < IL_POLL:
            return
        _il_poll["ts"] = now
        if not game_ready():
            return
        try:
            found = _pregame_id_fresh()
        except Exception:
            return              # Token/Region kurz weg -> im naechsten Takt erneut
        if not found:
            return
        wait = max(0.0, delay + random.uniform(-jitter, jitter))
        with _il_lock:
            if not _il["on"] or _il["status"] != "armed":
                return          # zwischenzeitlich abgeschaltet oder neu gesetzt
            if found == _il["skip"]:
                return          # hier schlug das Sperren schon fehl ("bleibt immer an")
            _il.update({"match": found, "skip": None, "reason": "", "fireAt": time.time() + wait,
                        "planned": wait, "status": "waiting",
                        "message": "Agentenauswahl erkannt — %s wird in %.1f s gesperrt."
                                   % (name or "Agent", wait),
                        "gen": _il["gen"] + 1})
        return

    # --- Phase 2: Verzögerung abwarten, dann sperren ---
    if status == "waiting":
        if not mid:
            return
        if time.time() < fire_at:
            return

        ok, err = False, "Sperren fehlgeschlagen."
        cands = None
        if agent == IL_RANDOM:
            try:
                cands = _random_agent_candidates(mid)
            except Exception as e:
                cands, err = [], "%s: %s" % (type(e).__name__, e)
            if not cands:
                _il_fail(mid, "Kein freier Agent fuer die Zufallswahl gefunden.")
                return
        chosen = agent
        for i in range(IL_LOCK_TRIES):
            if cands is not None:
                chosen = cands[i % len(cands)]      # war einer schon weg: naechster Kandidat
            try:
                ok, err = pick_agent(mid, "lock", chosen)
            except Exception as e:
                ok, err = False, "%s: %s" % (type(e).__name__, e)
            if ok:
                if cands is not None:
                    with _il_lock:
                        _il.update(picked=chosen, pickedName=((_vapi.get("agents") or {}).get(chosen) or {}).get("name") or "")
                break
            with _il_lock:
                if not _il["on"] or _il["match"] != mid:
                    return      # abgeschaltet waehrend der Versuche
            time.sleep(IL_LOCK_GAP)
        if not ok:
            try:
                now_mid = _pregame_id_fresh()
            except Exception:
                now_mid = mid
            if now_mid != mid:
                # Auswahl waehrend der Wartezeit gedodged (bis 2.5.7: Instalock aus mit Fehler) -
                # wieder scharf fuer die naechste Auswahl, "free" bleibt
                with _il_lock:
                    if not _il["on"] or _il["match"] != mid:
                        return
                    _il.update({"status": "armed", "match": None, "fireAt": 0.0, "planned": 0.0,
                                "message": "Match gedodged — %s wird in der nächsten Agentenauswahl gesperrt."
                                           % (name or "Agent"),
                                "gen": _il["gen"] + 1})
                    _il_save()
                _il_poll["ts"] = 0.0
                return
            _il_fail(mid, err)
            return
        # Gesperrt — aber noch nicht sicher im echten Spiel: Wird das Match
        # gedodged, landet man zurück in einer neuen Agentenauswahl. Der
        # Instalock bleibt darum scharf, bis das echte Spiel bestätigt ist.
        with _il_lock:
            if not _il["on"]:
                return
            _il.update({"status": "locked", "lockedAt": time.time(),
                        "message": "%s gesperrt — wartet auf Spielstart." % (name or "Agent"),
                        "gen": _il["gen"] + 1})
        return

    # --- Phase 3: gesperrt, auf den echten Spielstart warten (oder einen Dodge) ---
    if status == "locked":
        now = time.time()
        if now - locked_at > IL_LOCKED_TIMEOUT:
            if always:
                _il_rearm("Wartet auf die naechste Agentenauswahl.")
            else:
                _il_finish(True, "%s gesperrt." % (name or "Agent"))
            return
        if now - _il_poll["ts"] < IL_POLL:
            return
        _il_poll["ts"] = now
        try:
            auth = get_auth()
            cg_status, cg = riot_get("glz", "/core-game/v1/players/%s" % auth["puuid"])
        except Exception:
            cg_status, cg = None, None
        if cg_status == 200 and cg and cg.get("MatchID"):
            # Im Spiel: Instalock bleibt an, nach dem Match kommt die Frage (Phase 4/5)
            with _il_lock:
                if not _il["on"] or _il["status"] != "locked":
                    return
                _il.update({"status": "ingame", "ingameMatch": cg["MatchID"], "ingameAt": time.time(),
                            "message": "%s gesperrt — im Spiel." % (name or "Agent"),
                            "gen": _il["gen"] + 1})
                _il_save()
            return
        st, since = _game["state"], _game["since"]
        if st == "MENUS" and since > locked_at and now - since >= IL_DODGE_MENU:
            # Gedodged und zurueck im Menue: bis 2.5.7 blieb er "gesperrt" und ging nach
            # IL_LOCKED_TIMEOUT aus - kam die naechste Auswahl spaeter, wurde nicht gesperrt
            with _il_lock:
                if not _il["on"] or _il["status"] != "locked":
                    return
                _il.update({"status": "armed", "match": None, "fireAt": 0.0, "planned": 0.0,
                            "lockedAt": 0.0,
                            "message": "Match gedodged — %s wird in der nächsten Agentenauswahl gesperrt."
                                       % (name or "Agent"),
                            "gen": _il["gen"] + 1})
                _il_save()
            _il_poll["ts"] = 0.0
            return
        try:
            found = _pregame_id_fresh()
        except Exception:
            found = None
        if found and found != mid:
            # Match gedodged: neue Agentenauswahl für denselben Wunsch-Agenten.
            wait = max(0.0, delay + random.uniform(-jitter, jitter))
            with _il_lock:
                if not _il["on"]:
                    return
                _il.update({"match": found, "fireAt": time.time() + wait,
                            "planned": wait, "status": "waiting",
                            "message": "Match gedodged — neue Auswahl erkannt, %s wird in %.1f s gesperrt."
                                       % (name or "Agent", wait),
                            "gen": _il["gen"] + 1})
        return

    # --- Phase 4: im Match, auf das Ende warten (Stand vom _game_watcher) ---
    if status == "ingame":
        now = time.time()
        if now - ingame_at > IL_INGAME_MAX:
            if always:
                _il_rearm("Wartet auf die naechste Agentenauswahl.")
            else:
                _il_pause("Matchende nicht erkannt — Instalock pausiert.")
            return
        st, gmid, since = _game["state"], _game["matchId"], _game["since"]
        # Erst ein Wechsel NACH dem Spielstart zaehlt - der Waechter tickt nur alle 5 s
        # und kann kurz noch PREGAME zeigen.
        if st == "unknown" or since <= ingame_at or (st == "INGAME" and gmid == ingame_mid):
            return
        if st == "offline":
            if always:
                _il_rearm("VALORANT geschlossen — wartet auf die naechste Agentenauswahl.")
            else:
                _il_pause("VALORANT geschlossen — Instalock pausiert.", "closed")
            return
        left = max(1, free) if always else free - 1
        with _il_lock:
            if not _il["on"] or _il["status"] != "ingame":
                return
            if left > 0:
                _il.update({"status": "armed", "free": left, "match": None, "fireAt": 0.0,
                            "planned": 0.0, "lockedAt": 0.0, "ingameMatch": None,
                            "message": ("Wartet auf die naechste Agentenauswahl." if always
                                        else "Noch %d Match(es) ohne Nachfrage." % left),
                            "gen": _il["gen"] + 1})
            else:
                _il.update({"status": "ask", "free": 0, "askAt": now, "asked": False,
                            "ingameMatch": None, "message": "Weiter mit %s?" % (name or "Agent"),
                            "gen": _il["gen"] + 1})
            _il_save()
        _il_poll["ts"] = 0.0
        return

    # --- Phase 5: nach dem Match fragen ("Weiter mit Jett?") ---
    if status == "ask":
        now = time.time()
        ans = _il_popup_poll()
        if ans:
            instalock_answer(ans)
            return
        # Laeuft das Spiel-Overlay (2.5.5-dev2), fragt es selbst (Karte unten rechts).
        # il_popup.py nur noch, wenn es nicht antwortet - und nie, wenn "Fenster ueber dem
        # Spiel" aus ist. Die Frage im Overlay im Browser gibt es immer.
        if not asked and not _ovl_alive() and ovl_settings()["on"]:
            with _il_lock:
                if _il["status"] != "ask" or _il["asked"]:
                    return
                _il["asked"] = True
            threading.Thread(target=_il_popup_open, args=(agent, name, ask_at), daemon=True).start()
            return
        if now - ask_at > IL_ASK_MAX:
            _il_pause("Keine Antwort — Instalock pausiert.")
            return
        if _game["state"] in ("INGAME", "offline") and _game["since"] > ask_at:
            _il_pause("Keine Antwort — Instalock pausiert.")
            return
        if now - _il_poll["ts"] < IL_POLL:
            return
        _il_poll["ts"] = now
        try:
            found = _pregame_id_fresh()
        except Exception:
            return
        if found:
            # Ohne Antwort bis zur naechsten Agentenauswahl: nicht sperren (Wunsch des Nutzers)
            _il_pause("Keine Antwort vor der Agentenauswahl — Instalock pausiert.")
        return


def _instalock_watcher():
    while True:
        time.sleep(IL_TICK)
        try:
            _instalock_tick()
        except Exception as e:
            _il_finish(False, "%s: %s" % (type(e).__name__, e))


# ============================ Spiel-Overlay (2.5.5-dev2) ============================
# Kleine Fenster direkt ueber VALORANT (game_overlay.py, eigener Prozess wie il_popup.py):
# Agentenauswahl mit Raengen und Partys, Spielertabelle per Taste (Standard Tab, wie das
# Scoreboard im Spiel), Ergebnis nach dem Match und die Instalock-Frage. Der Dienst startet
# den Prozess, solange VALORANT laeuft, und liefert unter /api/ovl/state alles fertig
# aufbereitet (Texte in der eingestellten Sprache, Bildpfade aus dem Bildspeicher).
# Riot fragt dafuer fast nichts zusaetzlich: Raenge und Namen kommen aus dem Heartbeat von
# vry.exe (live.json) und den Caches hier. Neu sind nur die Agentenauswahl selbst (glz, so
# oft wie die Seite) und nach einem Competitive-Match EINE competitiveupdates-Abfrage fuer
# die eigene RR-Aenderung.
OVL_FILE = os.path.join(BASE, "game_overlay.py")
OVL_CFG = os.path.join(DATA_DIR, "game-overlay.json")
OVL_ERR = os.path.join(DATA_DIR, "game-overlay-error.txt")
OVL_DEFAULTS = {"on": True, "pregame": True, "board": True, "result": True,
                "key": "tab", "side": "right", "size": "m",
                # League: Summoner-Spell-Timer der Gegner (2.7.2-dev1), unabhaengig vom VALORANT-Schalter "on".
                # Seit 2.7.2-dev3 wie in VALORANT nur bei gehaltener Tab-Taste (lolShow/lolKey/lolPos sind weg),
                # Position per Ziehen im Spiel (lolX/lolY: Mitte/Oberkante als Anteil des Bildschirms, None = oben rechts)
                "lol": True, "lolSize": "m", "lolUlt": True, "lolSoon": True, "lolSound": True,
                "lolX": None, "lolY": None}
OVL_BOOLS = ("on", "pregame", "board", "result", "lol", "lolUlt", "lolSoon", "lolSound")
OVL_KEYS = ("tab", "capslock", "f1", "f2", "f3", "f4", "x1", "x2")
OVL_CHOICES = {"key": OVL_KEYS, "side": ("right", "left"), "size": ("s", "m", "l"),
               "lolSize": ("s", "m", "l")}
OVL_ALIVE = 5.0             # so frisch muss die letzte Abfrage des Overlays sein
OVL_STOP_GRACE = 8.0        # ein tasklist-Aussetzer beendet das Overlay nicht gleich
OVL_CRASHES = 3             # Abstuerze je 10 Minuten, danach kein neuer Start
OVL_RESULT_MAX_AGE = 600    # Analyse aelter als 10 min -> keine Ergebnis-Karte mehr
OVL_PREVIEW = (("pregame", 6.0), ("board", 6.0), ("card", 10.0))
VAPI_TTL = 12 * 3600
_OVL_STRING_KEYS = (
    "ovl_eyebrow_pregame", "ovl_eyebrow_board", "ovl_eyebrow_result", "ovl_team_ally", "ovl_team_enemy",
    "ovl_team_all", "ovl_open_report", "ovl_rank_up", "ovl_rank_down", "ovl_il_in", "ovl_il_locked",
    "ovl_hidden", "ovl_avg", "ovl_preview", "ovl_grade", "report_victory", "report_defeat", "report_draw",
    "report_place", "report_perf_above", "report_perf_below", "report_perf_even", "report_mvp",
    "report_team_mvp", "pregame_you", "pregame_hovering", "instalock_ask_title", "instalock_ask_body",
    "instalock_ask_skip", "instalock_ask_yes", "instalock_ask_no", "peak_label", "side_attack", "side_defense",
    "verdict_even", "verdict_slight_edge", "verdict_clear_edge", "verdict_strong_edge", "for_your_team",
    "for_the_enemies", "ovl_today", "report_hl_ace", "report_hl_4k", "report_hl_clutch", "report_hl_flawless",
    "report_hl_firstbloods", "note_tag_good", "note_tag_toxic", "note_tag_thrower", "note_tag_smurf", "note_badge",
    "style_tag_anchor", "style_tag_anchor_mid", "style_tag_lane", "style_tag_entry", "style_tag_firstdeath",
    "style_tag_passive", "style_tag_lurker", "style_tag_pusher", "style_tag_clutch", "style_tag_trader",
    "style_tag_lowutil", "style_ovl_def", "style_ovl_atk", "style_ovl_push", "style_ovl_shield", "style_ovl_games",
    "style_ovl_nodata", "style_ovl_plants", "lol_ovl_title", "lol_ovl_hint")
# Modus-Namen bleiben Englisch (wie im Overlay)
_OVL_QUEUES = {"competitive": "Competitive", "unrated": "Unrated", "swiftplay": "Swiftplay",
               "spikerush": "Spike Rush", "deathmatch": "Deathmatch", "ggteam": "Escalation",
               "hurm": "Team Deathmatch", "premier": "Premier", "onefa": "Replication",
               "snowball": "Snowball Fight", "newmap": "New Map", "": "Custom",
               # wie QUEUE_NAMES in index.html (fehlten bis 2.5.7 -> "Abilitydraftarena")
               "abilitydraftarena": "Gauntlet: Glitched", "skirmish2v2": "2v2 Skirmish",
               "fortcollins": "Premier"}

_ovl = {"proc": None, "token": secrets.token_urlsafe(24), "seen": 0.0, "crashes": [], "stopAt": 0.0,
        "stopping": False, "previewAt": 0.0, "previewLolAt": 0.0, "dismissed": None, "askHidden": None}
_ovl_wake = threading.Event()
_ovl_cfg_cache = {"mtime": None, "data": dict(OVL_DEFAULTS)}
_ovl_str_cache = {}
_ovl_live_cache = {"mtime": None, "data": {}}
# Letzter gute Stand der Agentenauswahl fuers Spiel-Overlay (2.5.8): eine fehlgeschlagene Abfrage
# soll das Fenster nicht kurz ausblenden, und einmal gesehene Gegner bleiben bis zum Ende der Auswahl
_ovl_pg = {"ts": 0.0, "data": None, "mid": None, "enemies": {}}
_ovl_pg_lock = threading.Lock()
OVL_PG_CACHE = 1.5      # so alt darf der gemeinsame Stand von /api/pregame sein
OVL_PG_HOLD = 6.0       # so lange haelt das Overlay nach einem Fehlschlag den letzten Stand
_ovl_rr = {"match": None, "data": None, "tries": 0, "next": 0.0, "busy": False}
_ovl_img_pending = set()
_ovl_img_lock = threading.Lock()
_vapi = {"agents": {}, "byName": {}, "tiers": {}, "maps": {}, "at": 0.0, "busy": False, "fail": 0.0}


def _ovl_settings_from(data):
    raw = data.get("gameOverlay") if isinstance(data, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    out = dict(OVL_DEFAULTS)
    for k in OVL_BOOLS:
        if isinstance(raw.get(k), bool):
            out[k] = raw[k]
    for k, allowed in OVL_CHOICES.items():
        if raw.get(k) in allowed:
            out[k] = raw[k]
    x, y = _ovl_frac(raw.get("lolX")), _ovl_frac(raw.get("lolY"))
    if x is not None and y is not None:
        out["lolX"], out["lolY"] = x, y
    # Akzentfarbe (2.8.0) steht oben in config.json, das Spiel-Overlay bekommt sie hier mit
    out["accent"] = _accent_norm(data.get("accent") if isinstance(data, dict) else None) or ACCENT_DEFAULT
    return out


def _ovl_frac(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0.0 <= v <= 1.0:
        return None
    return round(float(v), 4)


def ovl_lol_pos_save(body):
    """Spiel-Overlay: League-Fenster wurde verschoben (Ziehen bei gehaltener Tab-Taste)."""
    x, y = _ovl_frac(body.get("x")), _ovl_frac(body.get("y"))
    if x is None or y is None:
        return {"ok": False, "error": "bad"}
    with _config_lock:
        try:
            data = _load_json(CONFIG_JSON_FILE, for_update=True)
        except _FileBusy:
            return _config_busy()
        cur = _ovl_settings_from(data)
        cur["lolX"], cur["lolY"] = x, y
        cur.pop("accent", None)
        data["gameOverlay"] = cur
        _save_json(CONFIG_JSON_FILE, data)
    _ovl_cfg_cache["mtime"] = None
    record_feature("lol_overlay_moved")
    return {"ok": True}


def ovl_settings():
    """Einstellungen aus config.json ("gameOverlay"), nur bei geaenderter Datei neu gelesen."""
    try:
        mtime = os.path.getmtime(CONFIG_JSON_FILE)
    except OSError:
        mtime = None
    if mtime != _ovl_cfg_cache["mtime"]:
        _ovl_cfg_cache.update(mtime=mtime, data=_ovl_settings_from(_load_json(CONFIG_JSON_FILE)))
    out = dict(_ovl_cfg_cache["data"])
    out.setdefault("accent", ACCENT_DEFAULT)      # noch keine config.json -> Cache haelt nur OVL_DEFAULTS
    return out


def set_ovl_settings(body, local=True):
    if not local:
        return {"ok": False, "error": "Nur am PC selbst möglich."}
    body = body if isinstance(body, dict) else {}
    with _config_lock:
        try:
            data = _load_json(CONFIG_JSON_FILE, for_update=True)
        except _FileBusy:
            return _config_busy()
        cur = _ovl_settings_from(data)
        was_on, lol_was_on, snd_was_on = cur["on"], cur["lol"], cur["lolSound"]
        for k in OVL_BOOLS:
            if isinstance(body.get(k), bool):
                cur[k] = body[k]
        for k, allowed in OVL_CHOICES.items():
            if body.get(k) in allowed:
                cur[k] = body[k]
        if body.get("lolPosReset") is True:
            cur["lolX"] = cur["lolY"] = None
        cur.pop("accent", None)
        data["gameOverlay"] = cur
        _save_json(CONFIG_JSON_FILE, data)
    _ovl_cfg_cache["mtime"] = None
    if was_on and not cur["on"]:
        record_feature("game_overlay_off")
    if lol_was_on and not cur["lol"]:
        record_feature("lol_overlay_off")
    if snd_was_on and not cur["lolSound"]:
        record_feature("lol_sound_off")
    _ovl_wake.set()
    return {"ok": True, "settings": cur}


def ovl_available():
    return os.name == "nt" and os.path.exists(OVL_FILE)


def _ovl_tr(strings, key, **kw):
    s = strings.get(key) or key
    for k, v in kw.items():
        s = s.replace("{" + k + "}", str(v))
    return s


def _ovl_strings(lang):
    hit = _ovl_str_cache.get(lang)
    if hit and time.time() - hit[0] < 60:
        return hit[1]
    out = {}
    for code in ("en", lang):
        try:
            with open(os.path.join(LANG_DIR, code + ".json"), "r", encoding="utf-8") as fh:
                s = (json.load(fh) or {}).get("strings") or {}
            out.update({k: s[k] for k in _OVL_STRING_KEYS if isinstance(s.get(k), str)})
        except Exception:
            pass
    _ovl_str_cache[lang] = (time.time(), out)
    return out


# ---- Agenten-, Rang- und Kartenbilder (valorant-api.com, wie die Seite) ----
def _vapi_ensure():
    now = time.time()
    if _vapi["busy"] or (_vapi["at"] and now - _vapi["at"] < VAPI_TTL) or now - _vapi["fail"] < 60:
        return
    _vapi["busy"] = True

    def run():
        try:
            _, a = _http("https://valorant-api.com/v1/agents?isPlayableCharacter=true")
            _, t = _http("https://valorant-api.com/v1/competitivetiers")
            _, m = _http("https://valorant-api.com/v1/maps")
            agents = {}
            for x in (a or {}).get("data") or []:
                if isinstance(x, dict) and x.get("uuid"):
                    agents[x["uuid"].lower()] = {"name": x.get("displayName") or "", "icon": x.get("displayIcon"),
                                                 "base": bool(x.get("isBaseContent"))}
            if not agents:
                raise ValueError("keine Agentenliste")
            sets = (t or {}).get("data") or []
            tiers = {}
            for x in (sets[-1].get("tiers") or []) if sets else []:
                if isinstance(x.get("tier"), int):
                    tiers[x["tier"]] = x.get("smallIcon") or x.get("largeIcon")
            maps = {}
            for x in (m or {}).get("data") or []:
                if isinstance(x, dict) and x.get("mapUrl"):
                    # co/mini/xm..ya seit 2.7.0 fuer den Spielstil: Callouts (Zone/Name) und Minimap-Umrechnung
                    co = []
                    for c in x.get("callouts") or []:
                        loc = (c or {}).get("location") or {}
                        if isinstance(loc.get("x"), (int, float)) and isinstance(loc.get("y"), (int, float)):
                            co.append((str(c.get("superRegionName") or ""), str(c.get("regionName") or ""),
                                       loc["x"], loc["y"]))
                    maps[x["mapUrl"].lower()] = {"name": x.get("displayName") or "",
                                                 "img": x.get("listViewIcon") or x.get("splash"),
                                                 "mini": x.get("displayIcon"), "co": co,
                                                 "xm": x.get("xMultiplier"), "ym": x.get("yMultiplier"),
                                                 "xa": x.get("xScalarToAdd"), "ya": x.get("yScalarToAdd")}
            # Fehlt eine der Listen (5xx/429 bei valorant-api), den alten Stand behalten und bald erneut -
            # bis 2.5.7 galten leere Raenge/Karten 12 h (VAPI_TTL): Overlay ohne Rang-Symbole/Kartennamen
            partial = not tiers or not maps
            _vapi.update(agents=agents, tiers=tiers or _vapi.get("tiers") or {}, maps=maps or _vapi.get("maps") or {},
                         at=(time.time() - VAPI_TTL + 120) if partial else time.time(),
                         byName={v["name"].lower(): k for k, v in agents.items() if v["name"]})
        except Exception:
            _vapi["fail"] = time.time()
        finally:
            _vapi["busy"] = False

    threading.Thread(target=run, daemon=True).start()


def _ovl_img(url):
    """Pfad im Bildspeicher - fehlt das Bild, wird es im Hintergrund geholt (naechste Abfrage)."""
    if not url or not _img_allowed(url):
        return None
    path = os.path.join(IMG_CACHE_DIR, hashlib.sha256(url.encode("utf-8")).hexdigest())
    if os.path.exists(path):
        return path
    with _ovl_img_lock:
        if url in _ovl_img_pending:
            return None
        _ovl_img_pending.add(url)

    def run():
        try:
            img_get(url)
        finally:
            with _ovl_img_lock:
                _ovl_img_pending.discard(url)

    threading.Thread(target=run, daemon=True).start()
    return None


def _ovl_agent_id(agent_id=None, name=None):
    aid = str(agent_id or "").lower()
    if aid and UUID_RE.fullmatch(aid):
        return aid
    return _vapi["byName"].get(str(name or "").lower())


def _ovl_agent_img(agent_id=None, name=None):
    aid = _ovl_agent_id(agent_id, name)
    if not aid:
        return None
    url = (_vapi["agents"].get(aid) or {}).get("icon") or "https://media.valorant-api.com/agents/%s/displayicon.png" % aid
    return _ovl_img(url)


def _ovl_rank_img(tier):
    try:
        url = _vapi["tiers"].get(int(tier or 0))
    except (TypeError, ValueError):
        url = None
    return _ovl_img(url) if url else None


def _ovl_map(path):
    return _vapi["maps"].get(str(path or "").lower()) or {}


# ---- Spielerzeilen ----
def _ovl_live():
    """Letzter Heartbeat von vry.exe (live.json) - nur neu gelesen, wenn die Datei sich aendert."""
    try:
        mtime = os.path.getmtime(LIVE_FILE)
    except OSError:
        return {}
    if mtime != _ovl_live_cache["mtime"]:
        _ovl_live_cache.update(mtime=mtime, data=_load_json(LIVE_FILE) or {})
    return _ovl_live_cache["data"]


def _ovl_heartbeat(state):
    d = _ovl_live()
    hb = d.get("heartbeat") if isinstance(d.get("heartbeat"), dict) else None
    if not hb or hb.get("state") != state:
        return {}
    players = hb.get("players") if isinstance(hb.get("players"), dict) else {}
    return {"me": hb.get("puuid"), "mode": hb.get("mode"), "players": players}


def _ovl_parties(mid):
    """Partys aus der Party-Erkennung des Dienstes (nur gecacht), sonst None -> vry.exe."""
    with _cache_lock:
        hit = _premade_cache
        key, data = hit.get("match") or "", hit.get("data")
    if mid and key.startswith(mid + "|") and isinstance(data, dict) and isinstance(data.get("parties"), dict):
        return data["parties"]
    return None


_OVL_WR_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)")


def _ovl_form(puuid):
    """"Letzte 5" nur aus dem Cache (Vorladen/Seite) - das Overlay stoesst keine Abfrage an."""
    with _cache_lock:
        hit = _stats_cache.get("%s:5" % puuid)
    if not hit or time.time() - hit[0] > 3 * 3600 or not isinstance(hit[1], dict):
        return []
    out = []
    for mt in (hit[1].get("matches") or [])[:5]:
        won = mt.get("won")
        out.append("w" if won is True else "l" if won is False else "d")
    return out


def _ovl_encounters(puuids):
    """Wie oft schon zusammen im Match (lokale Datei, keine Riot-Anfrage)."""
    try:
        players = encounters_for([p for p in puuids if p]).get("players") or {}
        return {p: int((e or {}).get("games") or 0) for p, e in players.items()}
    except Exception:
        return {}


def _ovl_team_avg(rows):
    """Durchschnittsrang wie teamAvg() im Overlay (Rang*100 + RR, ohne Unranked)."""
    vals = [r["tier"] * 100 + max(0, min(99, r["rr"] if isinstance(r.get("rr"), int) else 0))
            for r in rows if (r.get("tier") or 0) > 2]
    if not vals:
        return None
    avg = sum(vals) / float(len(vals))
    tier = int(avg // 100)
    return {"tier": tier, "rr": int(round(avg % 100)), "n": len(vals), "img": _ovl_rank_img(tier)}


# Abzeichen im Spiel-Overlay (2.6.7, Nutzerwunsch): eigene Notiz (Tags, Textanfang) und Waffen-Crutch
# direkt in der Agentenauswahl bzw. der Tab-Tabelle. Nur lokale Daten bzw. der "Letzte 5"-Cache -
# das Overlay stoesst dafuer keine Riot-Abfrage an.
_OVL_CRUTCH_SHORT = {"op": "OP", "odin": "Odin", "shotgun": "Shotgun", "marshal": "Marshal",
                     "outlaw": "Outlaw", "shorty": "Shorty"}
OVL_NOTE_CHARS = 26


def _ovl_badges(puuid):
    """([{kind, key|text}], Notiz-Anfang) fuer eine Zeile."""
    out, text = [], ""
    try:
        with _store_lock:
            n = _notes_data().get(puuid)
            n = dict(n) if isinstance(n, dict) else None
    except Exception:
        n = None
    if n:
        tags = [t for t in NOTE_TAGS if t in (n.get("tags") or [])]
        for t in tags[:2]:
            out.append({"kind": t, "key": "note_tag_" + t})
        text = " ".join(str(n.get("text") or "").split())
        if text and not tags:
            out.append({"kind": "note", "key": "note_badge"})
        if len(text) > OVL_NOTE_CHARS:
            text = text[:OVL_NOTE_CHARS - 1].rstrip() + "\u2026"
    with _cache_lock:
        hit = _stats_cache.get("%s:5" % puuid)
    w = hit[1].get("weapons") if (hit and isinstance(hit[1], dict) and time.time() - hit[0] < 3 * 3600) else None
    if isinstance(w, dict) and w.get("hits"):
        g = w["hits"][0]
        grp = (w.get("groups") or {}).get(g) or {}
        pct = max(grp.get("kp") or 0, grp.get("bp") or 0)
        if g in _OVL_CRUTCH_SHORT and pct:
            out.append({"kind": "crutch", "text": "%s %d%%" % (_OVL_CRUTCH_SHORT[g], pct), "short": _OVL_CRUTCH_SHORT[g]})
    # Spielstil (2.7.0): das staerkste Merkmal (Karte zuerst, z. B. "B-Anker") - nur aus lokalen Daten
    try:
        for tg in (_style_summary(puuid, _style_cur_map()).get("tags") or [])[:1]:
            out.append({"kind": "style", "key": "style_tag_" + tg["k"], "kw": {"zone": tg.get("z") or ""}})
    except Exception:
        pass
    return out, text


def _ovl_scout(puuid, cur_map):
    """Scouting-Zeile je Gegner im Tab-Overlay (2.7.0-dev3, Nutzer: „ingame overlay bei TAB“ soll „schnell alles von den
    Gegnern“ zeigen): Stammzone auf DIESER Karte je Seite [Zone, %, sicher], Matches auf der Karte, Push, Pistole."""
    if not cur_map:
        return None
    try:
        s = _style_summary(puuid, cur_map)
    except Exception:
        return None
    if not s or not s.get("games"):
        return None
    m = s.get("map") or {}

    def zone(side):
        sd = m.get(side) or {}
        zs = sd.get("zones") or []
        if sd.get("n", 0) < OVL_SCOUT_MIN or not zs or zs[0][0] == "Spawn":
            return None
        p = _style_pct(zs[0][1], sd["n"])
        return [zs[0][0], p, 1 if (sd["n"] >= OVL_SCOUT_SURE and p >= 50 and (m.get("games") or 0) >= 2) else 0]

    d = m.get("def") or {}
    push = (d.get("pushN", 0) >= STYLE_TAGS["push_n"] and (d.get("push") or 0) >= STYLE_TAGS["push"]) or \
        any(t.get("k") == "pusher" for t in s.get("tags") or [])
    pi = s.get("pistol") or {}
    pistol = None
    if pi.get("of", 0) >= 2 and pi.get("w") not in (None, "", "other") and pi["n"] * 2 >= pi["of"]:
        pistol = [str(pi["w"]).capitalize(), 1 if (pi.get("armor") or 0) >= 50 else 0]
    return {"def": zone("def"), "atk": zone("atk"), "g": m.get("games") or 0, "push": bool(push),
            "pistol": pistol, "plants": m.get("plants") or []}


def _ovl_plants(rows):
    """Plant-Sites des Gegnerteams auf der Karte (Summe ueber ihre Matches) -> [[Site, %], ...] ab 4 Plants."""
    tot = collections.Counter()
    for r in rows:
        for site, n in ((r.get("scout") or {}).get("plants") or []):
            tot[str(site)] += n
        if r.get("scout"):
            r["scout"].pop("plants", None)
    n = sum(tot.values())
    return [[k, _style_pct(v, n)] for k, v in tot.most_common(3)] if n >= 4 else []


def _ovl_row(puuid, me, base, hbp, parties, encs=None):
    hbp = hbp if isinstance(hbp, dict) else {}
    name = hbp.get("name") or base.get("name") or ""
    if not name and puuid:
        name = _names_cached([puuid], time.time())[0].get(puuid) or ""
    tier, rr, peak = hbp.get("rank"), hbp.get("rr"), hbp.get("peakRank")
    if not isinstance(tier, int) and puuid:
        with _cache_lock:
            hit = _mmr_cache.get(puuid)
        mm = hit[1] if hit and isinstance(hit[1], dict) else {}
        tier, rr, peak = mm.get("rank"), mm.get("rr"), mm.get("peakRank")
    tier = tier if isinstance(tier, int) else 0
    if parties is not None:
        party = parties.get(puuid) or 0
    else:
        party = hbp.get("partyNumber") or 0
    aid = _ovl_agent_id(base.get("agent"), hbp.get("agent"))
    agent_name = (_vapi["agents"].get(aid) or {}).get("name") if aid else None
    hidden = _name_hidden(name)
    wr = base.get("wr")
    if wr is None:
        mt = _OVL_WR_RE.match(str(hbp.get("winPercentage") or ""))
        wr = float(mt.group(1)) if mt else None
    badges, note = _ovl_badges(puuid) if (puuid and not me) else ([], "")
    return {"name": None if hidden else name, "hidden": hidden,
            "agent": agent_name or hbp.get("agent") or "", "agentImg": _ovl_agent_img(aid) if aid else None,
            "locked": bool(base.get("locked")), "hover": bool(base.get("hover")), "me": bool(me),
            "tier": tier, "rr": rr if isinstance(rr, int) else None, "peak": peak if isinstance(peak, int) else 0,
            "level": base.get("level") or hbp.get("level") or None, "party": party if isinstance(party, int) else 0,
            "rankImg": _ovl_rank_img(tier) if tier > 2 else None,
            "kd": hbp.get("kd") if isinstance(hbp.get("kd"), (int, float)) else None,
            "hs": hbp.get("headshotPercentage") if isinstance(hbp.get("headshotPercentage"), (int, float)) else None,
            "wr": wr, "form": _ovl_form(puuid) if puuid else [], "enc": (encs or {}).get(puuid, 0),
            "badges": badges, "note": note, "puuid": puuid}


def _ovl_sort(rows):
    """Nach Rang, Partys zusammen (wie groupByParty im Overlay)."""
    rows = sorted(rows, key=lambda r: (-(r["tier"] or 0), -(r["level"] or 0)))
    out, done = [], set()
    for i, r in enumerate(rows):
        if i in done:
            continue
        group = [i] + ([j for j, q in enumerate(rows) if j not in done and j != i and r["party"]
                        and q["party"] == r["party"]])
        for j in group:
            done.add(j)
            out.append(rows[j])
    return out


def _ovl_queue_name(queue, hb_mode=None):
    q = str(queue or "").lower()
    return hb_mode or _OVL_QUEUES.get(q) or q.title()


def _ovl_pregame_raw():
    """Agentenauswahl fuers Spiel-Overlay: derselbe Stand wie /api/pregame (samt Gegnern aus dem
    Loadouts-Endpunkt), geteilt ueber pregame_state(). Bis 2.5.7 nahm das Overlay den nur, wenn die
    Seite ihn gerade frisch geholt hatte, und fragte sonst selbst OHNE Gegner - mit gedrosseltem
    Hintergrund-Tab sprangen die Gegner dadurch rein und raus, ohne offene Seite kamen sie nie.
    Ein Fehlschlag liefert kurz den letzten guten Stand (OVL_PG_HOLD), Gegner werden je Match
    gesammelt (Loadouts-Abfrage zwischendurch gescheitert -> sie bleiben stehen)."""
    now = time.time()
    c = _pregame_cache
    data = c["data"] if (c["data"] and c["data"].get("ok") and now - c["ts"] < OVL_PG_CACHE) else None
    if data is None:
        try:
            data = pregame_state_nowait()          # laeuft schon eine Abfrage -> letzter Stand unten
        except RiotError:
            data = None
    with _ovl_pg_lock:
        if not data or not data.get("ok"):
            last = _ovl_pg["data"]
            if last and now - _ovl_pg["ts"] < OVL_PG_HOLD and _game["state"] == "PREGAME":
                return last
            return None
        mid = data.get("matchId")
        if mid != _ovl_pg["mid"]:
            _ovl_pg.update(mid=mid, enemies={})
        seen = _ovl_pg["enemies"]
        for e in data.get("enemies") or []:
            if isinstance(e, dict) and e.get("puuid"):
                old = seen.get(e["puuid"]) or {}
                seen[e["puuid"]] = dict(old, **{k: v for k, v in e.items() if v is not None})
        out = dict(data, enemies=list(seen.values()))
        _ovl_pg.update(ts=now, data=out)
        return out


def _ovl_il_chip(strings, mid):
    with _il_lock:
        on, st, name, fire_at, match = _il["on"], _il["status"], _il["name"], _il["fireAt"], _il["match"]
    if not on or not mid or match != mid:
        return None
    if st == "waiting":
        n = max(0, int(math.ceil(fire_at - time.time())))
        return {"text": _ovl_tr(strings, "ovl_il_in", name=name or "Agent", n=n)}
    if st in ("locked", "ingame"):
        return {"text": _ovl_tr(strings, "ovl_il_locked", name=name or "Agent")}
    return None


def _ovl_pregame(strings):
    data = _ovl_pregame_raw()
    if not data or not data.get("ok"):
        return None
    mid = data.get("matchId")
    hb = _ovl_heartbeat("PREGAME")
    hbp = hb.get("players") or {}
    me = _account["puuid"] or hb.get("me")
    parties = _ovl_parties(mid)
    encs = _ovl_encounters([p.get("puuid") for p in (data.get("players") or []) + (data.get("enemies") or [])
                            if isinstance(p, dict)])
    allies = [_ovl_row(p.get("puuid"), p.get("puuid") == me,
                       {"agent": p.get("agent"), "name": p.get("name"), "locked": p.get("locked"),
                        "hover": p.get("hovering"), "level": p.get("level")}, hbp.get(p.get("puuid")), parties, encs)
              for p in data.get("players") or [] if p.get("puuid")]
    enemies = []
    for p in data.get("enemies") or []:
        if not isinstance(p, dict) or not p.get("puuid"):
            continue
        enemies.append(_ovl_row(p["puuid"], False, {"agent": p.get("agent"), "name": p.get("name"), "locked": True},
                                {"rank": p.get("rank"), "rr": p.get("rr"), "peakRank": p.get("peakRank")}, parties, encs))
    for row in allies + enemies:
        row.pop("puuid", None)
    side = data.get("side")
    mapinfo = _ovl_map(data.get("map"))
    cmp = None
    if enemies:
        a, e = _ovl_team_avg(allies), _ovl_team_avg(enemies)
        cmp = {"ally": a, "enemy": e} if a and e else None
    return {"id": mid, "map": mapinfo.get("name") or "", "cmp": cmp,
            "mapImg": _ovl_img(mapinfo.get("img")) if mapinfo.get("img") else None,
            "mode": _ovl_queue_name(data.get("queue"), hb.get("mode")) if (data.get("queue") or hb.get("mode")) else "",
            "sideText": _ovl_tr(strings, "side_attack" if side == "attack" else "side_defense") if side else "",
            "il": _ovl_il_chip(strings, mid), "allies": _ovl_sort(allies), "enemies": _ovl_sort(enemies)}


def _ovl_board():
    mid = _game["matchId"]
    hb = _ovl_heartbeat("INGAME")
    hbp = hb.get("players") or {}
    roster = _game_roster if (mid and _game_roster["match"] == mid and _game_roster["players"]) else None
    if not roster and not hbp:
        return None
    me = _account["puuid"] or hb.get("me")
    parties = _ovl_parties(mid)
    encs = _ovl_encounters([p["puuid"] for p in roster["players"]] if roster else list(hbp))
    allies, enemies = [], []
    if roster:
        for p in roster["players"]:
            row = _ovl_row(p["puuid"], p["puuid"] == me, {"agent": p.get("agent")}, hbp.get(p["puuid"]), parties, encs)
            (allies if p.get("ally") else enemies).append(row)
        queue, map_path = roster.get("queue"), roster.get("map")
    else:
        my_team = (hbp.get(me) or {}).get("team")
        for pu, p in hbp.items():
            row = _ovl_row(pu, pu == me, {}, p, parties, encs)
            (allies if (p.get("team") == my_team and my_team) or pu == me else enemies).append(row)
        queue, map_path = "", None
    ffa = str(queue or "").lower() == "deathmatch" or (len(allies) <= 1 and len(enemies) > 5)
    if ffa:
        allies, enemies = allies + enemies, []
    plants = []
    if not ffa and map_path and str(queue or "").lower() in STYLE_QUEUES:
        cur = str(map_path).lower()
        for row in enemies:
            if row.get("puuid"):
                row["scout"] = _ovl_scout(row["puuid"], cur)
        plants = _ovl_plants(enemies)
    for row in allies + enemies:
        row.pop("puuid", None)
    a, e = _ovl_team_avg(allies), _ovl_team_avg(enemies)
    mapinfo = _ovl_map(map_path)
    return {"id": mid, "map": mapinfo.get("name") or "", "ffa": ffa, "plants": plants,
            "cmp": {"ally": a, "enemy": e} if (a and e and not ffa) else None,
            "mapImg": _ovl_img(mapinfo.get("img")) if mapinfo.get("img") else None,
            "mode": _ovl_queue_name(queue, hb.get("mode")) if (queue or hb.get("mode")) else "",
            "allies": _ovl_sort(allies), "enemies": _ovl_sort(enemies)}


def _ovl_grade(r):
    if not isinstance(r, (int, float)):
        return None
    return "S" if r >= 1.30 else "A" if r >= 1.12 else "B" if r >= 0.95 else "C" if r >= 0.80 else "D"


def _ovl_rr_get(mid):
    """Eigene RR-Aenderung des Matches (einmal competitiveupdates, ein paar Versuche -
    Riot traegt das Match dort erst kurz nach dem Ende ein)."""
    st = _ovl_rr
    if st["match"] != mid:
        st.update(match=mid, data=None, tries=0, next=0.0, busy=False)
    if st["data"] is not None or st["busy"] or st["tries"] >= 4 or time.time() < st["next"]:
        return st["data"]
    st["busy"] = True

    def run():
        try:
            me = get_auth()["puuid"]
            # seit 2.6.7 ueber den gemeinsamen Verlauf (alle Modi, 20 Eintraege) statt einer eigenen
            # gefilterten Abfrage - dieselbe Antwort fuellt auch die Session-Uebersicht
            rows = _history_fetch(me, force=True) or []
            hit = next((x for x in rows if x.get("id") == mid), None)
            if rows and not hit:
                _hist_prepend(me, mid, True, time.time())     # Riot fuehrt das Match noch nicht
            if hit and _ovl_rr["match"] == mid and isinstance(hit.get("ta"), int) and isinstance(hit.get("e"), int):
                # "Heute": alle Competitive-Matches seit Mitternacht (PC-Uhr) aus derselben Antwort
                lt = time.localtime()
                midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1)) * 1000
                today = [x for x in rows if x.get("c") and (x.get("t") or 0) >= midnight
                         and isinstance(x.get("e"), int)]
                _ovl_rr["data"] = {"earned": hit.get("e"), "tier": hit.get("ta"),
                                   "rr": hit.get("ra"), "before": hit.get("tb"),
                                   "today": {"rr": sum(x["e"] for x in today), "n": len(today),
                                             "w": sum(1 for x in today if x["e"] > 0),
                                             "l": sum(1 for x in today if x["e"] < 0)}}
                session_set_rr(mid, hit.get("e"), hit.get("ta"), hit.get("ra"))
        except Exception:
            pass
        finally:
            _ovl_rr.update(tries=_ovl_rr["tries"] + 1, next=time.time() + 20.0, busy=False)

    threading.Thread(target=run, daemon=True).start()
    return None


def _ovl_result(strings):
    if _game["state"] in ("PREGAME", "INGAME"):
        return None
    data = _report_current()
    if not data or not data.get("matchId") or data["matchId"] == _ovl["dismissed"]:
        return None
    if time.time() - float(data.get("createdAt") or 0) > OVL_RESULT_MAX_AGE:
        return None
    me = next((p for p in data.get("players") or [] if p.get("me")), None)
    if not me:
        return None
    mid, queue = data["matchId"], str(data.get("queue") or "")
    rating = me.get("rating")
    perf = ""
    if isinstance(rating, (int, float)):
        pct = int(round((rating - 1) * 100))
        perf = (_ovl_tr(strings, "report_perf_above", n=pct) if pct >= 2 else
                _ovl_tr(strings, "report_perf_below", n=-pct) if pct <= -2 else _ovl_tr(strings, "report_perf_even"))
    mapinfo = _ovl_map(data.get("map"))
    mapline = mapinfo.get("name") or ""
    if isinstance(data.get("durationMs"), (int, float)) and data["durationMs"] > 0:
        mapline = (mapline + "  ·  " if mapline else "") + "%d min" % round(data["durationMs"] / 60000.0)
    avg = data.get("myAvg") if isinstance(data.get("myAvg"), dict) else {}

    def stat(label, key, fmt, unit=""):
        v = me.get(key)
        if not isinstance(v, (int, float)):
            return None
        out = {"label": label, "value": (fmt % v) + unit}
        a = avg.get(key)
        if isinstance(a, (int, float)):
            d = v - a
            if key == "kd":
                txt = "%.2f" % abs(d)
            else:
                txt = "%d" % round(abs(d))
            if txt.strip("0.") != "":
                out.update(delta=("+" if d > 0 else "\u2212") + txt, up=d > 0)
        return out

    stats = [{"label": "K/D/A", "value": "%s/%s/%s" % (me.get("kills", 0), me.get("deaths", 0), me.get("assists", 0))}]
    stats += [x for x in (stat("ACS", "acs", "%d"), stat("ADR", "adr", "%d"), stat("HS", "hs", "%d", " %")) if x]
    if len(stats) < 4:
        x = stat("K/D", "kd", "%.2f")
        if x:
            stats.append(x)
    line = []
    if isinstance(me.get("kd"), (int, float)) and len(stats) == 4 and stats[-1]["label"] != "K/D":
        line.append("K/D %.2f" % me["kd"])
    if isinstance(me.get("kast"), (int, float)):
        line.append("KAST %d %%" % round(me["kast"]))
    if me.get("fk"):
        line.append("First Kills %d" % me["fk"])
    if isinstance(me.get("econ"), (int, float)):
        line.append("Econ %d" % me["econ"])
    rated = [p for p in data.get("players") or [] if isinstance(p.get("rating"), (int, float))]
    place = (1 + sum(1 for p in rated if p["rating"] > rating)) if isinstance(rating, (int, float)) and rated else None
    hls = []
    for h in data.get("highlights") or []:
        key = {"ace": "report_hl_ace", "4k": "report_hl_4k", "clutch": "report_hl_clutch",
               "flawless": "report_hl_flawless", "firstbloods": "report_hl_firstbloods"}.get(h.get("type"))
        if key:
            hls.append(_ovl_tr(strings, key, r=h.get("round") or "?", vs=h.get("vs") or "?", n=h.get("n") or "?"))
    rr = _ovl_rr_get(mid) if queue == "competitive" else None
    return {"id": mid, "result": data.get("result"), "score": data.get("score") or {},
            "place": place, "of": len(rated) or None, "highlights": hls[:4], "line": "  \u00b7  ".join(line),
            "map": mapline, "mapImg": _ovl_img(mapinfo.get("img")) if mapinfo.get("img") else None,
            "mode": _ovl_queue_name(queue), "agentImg": _ovl_agent_img(me.get("agent")),
            "grade": _ovl_grade(rating), "perf": perf, "mvp": me.get("mvp"), "stats": stats,
            "rr": dict(rr, img=_ovl_rank_img(rr.get("tier"))) if rr else None}


def _ovl_ask():
    with _il_lock:
        if not (_il["on"] and _il["status"] == "ask"):
            return None
        ask_at, agent, name = _il["askAt"], _il["agent"], _il["name"]
    with _il_popup_lock:
        popup = _il_popup["proc"]
    if ask_at == _ovl["askHidden"] or (popup and popup.poll() is None):
        return None             # weggeklickt bzw. das alte Fenster (il_popup.py) fragt schon
    return {"id": ask_at, "name": name or "Agent", "img": _ovl_agent_img(agent), "skipN": IL_FREE_SKIP}


# ---- Vorschau (Einstellungen -> "Vorschau zeigen") ----
_OVL_SAMPLE = (  # Agent, Name, Rang, RR, Peak, Level, Party
    ("add6443a-41bd-e414-f6ad-e58d267f4e95", None, 16, 47, 19, 213, 1),
    ("320b2a48-4d9b-a075-30f1-1f93a9b638fa", "Nova#1337", 17, 12, 17, 88, 1),
    ("8e253930-4c05-31dd-1b6c-968525494517", "Atlas#777", 14, 81, 21, 340, 0),
    ("1e58de9c-4950-5125-93e9-a0aee9f98746", "Mango#GG", 12, 3, 14, 41, 0),
    ("569fdd95-4d10-43ab-ca70-79becc718b46", "Echo#404", 15, 66, 15, 152, 0),
    ("f94c3b30-42be-e959-889c-5aa313dba261", "Raze Main#TR1", 19, 66, 21, 156, 2),
    ("a3bfb853-43b2-7238-a4f1-ad90e9e46bcc", "Reyna Diff#KR", 21, 15, 22, 402, 0),
    ("9f0d8ba9-4140-b941-57d3-a7ad57c6b417", "Brim#smoke", 16, 20, 16, 220, 2),
    ("eb93336a-449b-9c1b-0a54-a891f7921d69", "phoenix#1", 14, 50, 16, 63, 0),
    ("117ed9e3-49f3-6512-3ccf-0cada7e3823b", "Cypher#cam", 17, 90, 18, 97, 0),
)


def _ovl_preview_step(now):
    t = now - _ovl["previewAt"]
    if t < 0:
        return None
    for name, dur in OVL_PREVIEW:
        if t < dur:
            return name
        t -= dur
    return None


def _ovl_preview_data(step, strings):
    me_name = _self_name.get("name") or "RankYoinker#DEMO"
    rows = []
    for i, (aid, name, tier, rr, peak, level, party) in enumerate(_OVL_SAMPLE):
        rows.append({"name": name or me_name, "hidden": False, "agent": (_vapi["agents"].get(aid) or {}).get("name") or "",
                     "agentImg": _ovl_agent_img(aid), "locked": i != 2, "hover": i == 2, "me": i == 0, "tier": tier,
                     "rr": rr, "peak": peak, "level": level, "party": party, "rankImg": _ovl_rank_img(tier),
                     "kd": round(0.8 + (i * 37 % 9) / 10.0, 2), "hs": 14 + (i * 7) % 18, "wr": 44 + (i * 13) % 23,
                     "form": ["wlwwl", "wwlwl", "llwlw", "wwwlw", "lwlww"][i % 5], "enc": (0, 4, 0, 2, 0, 3)[i % 6]})
        rows[-1]["form"] = list(rows[-1]["form"])
        # Beispiel-Abzeichen (seit 2.6.7): Notiz-Tags und Waffen-Crutch
        rows[-1]["badges"] = {1: [{"kind": "good", "key": "note_tag_good"}],
                              6: [{"kind": "toxic", "key": "note_tag_toxic"}],
                              8: [{"kind": "crutch", "text": "OP 41%"}]}.get(i, [])
        rows[-1]["note"] = ""
    pid = "preview-%d" % int(_ovl["previewAt"])
    ascent = _ovl_map("/game/maps/ascent/ascent")
    if step == "pregame":
        allies = [dict(r, kd=None, hs=None) for r in rows[:5]]
        return {"pregame": {"id": pid, "map": ascent.get("name") or "Ascent", "mode": "Competitive",
                            "sideText": _ovl_tr(strings, "side_attack"), "cmp": None,
                            "mapImg": _ovl_img(ascent.get("img")) if ascent.get("img") else None,
                            "il": {"text": _ovl_tr(strings, "ovl_il_in", name=rows[0]["agent"] or "Jett", n=7)},
                            "allies": allies, "enemies": []}}
    if step == "board":
        board = [dict(r, hover=False, locked=True) for r in rows]
        a, e = _ovl_team_avg(board[:5]), _ovl_team_avg(board[5:])
        return {"board": {"id": pid, "map": ascent.get("name") or "Ascent", "mode": "Competitive", "ffa": False,
                          "mapImg": _ovl_img(ascent.get("img")) if ascent.get("img") else None,
                          "cmp": {"ally": a, "enemy": e} if a and e else None,
                          "allies": _ovl_sort(board[:5]), "enemies": _ovl_sort(board[5:])}}
    agent = rows[0]["agent"] or "Jett"
    return {"result": {"id": pid, "result": "win", "score": {"ally": 13, "enemy": 9},
                       "map": (ascent.get("name") or "Ascent") + "  ·  34 min",
                       "mapImg": _ovl_img(ascent.get("img")) if ascent.get("img") else None, "mode": "Competitive",
                       "agentImg": rows[0]["agentImg"], "grade": "A", "perf": _ovl_tr(strings, "report_perf_above", n=18),
                       "mvp": "team", "place": 2, "of": 10,
                       "highlights": [_ovl_tr(strings, "report_hl_clutch", vs=3, r=17), _ovl_tr(strings, "report_hl_4k", r=9)],
                       "stats": [{"label": "K/D/A", "value": "21/14/6"},
                                 {"label": "ACS", "value": "268", "delta": "+37", "up": True},
                                 {"label": "ADR", "value": "151", "delta": "+12", "up": True},
                                 {"label": "HS", "value": "24 %", "delta": "\u22123", "up": False}],
                       "line": "K/D 1.50  \u00b7  KAST 76 %  \u00b7  First Kills 4  \u00b7  Econ 71",
                       "rr": {"earned": 18, "tier": 16, "rr": 47, "before": 15, "img": _ovl_rank_img(16),
                              "today": {"rr": 34, "n": 4, "w": 3, "l": 1}}},
            "ask": {"id": pid, "name": agent, "img": rows[0]["agentImg"], "skipN": IL_FREE_SKIP}}


def ovl_preview(local=True, game=None):
    if not local:
        return {"ok": False, "error": "Nur am PC selbst möglich."}
    if not ovl_available():
        return {"ok": False, "error": "unavailable"}
    _ovl["crashes"] = []                    # bewusst ausprobiert -> wieder starten duerfen
    if game == "lol":
        _ovl["previewAt"] = 0.0
        _lol_ovl_preview_start()
        _ovl_wake.set()
        record_feature("lol_overlay_preview")
        return {"ok": True, "seconds": int(LOL_OVL_PREVIEW)}
    _vapi_ensure()
    _ovl["previewAt"] = time.time()
    _ovl["previewLolAt"] = 0.0
    _ovl_wake.set()
    record_feature("game_overlay_preview")
    return {"ok": True, "seconds": int(sum(d for _, d in OVL_PREVIEW))}


# ---- Was das Overlay abfragt / meldet ----
def ovl_state():
    now = time.time()
    _ovl["seen"] = now
    s = ovl_settings()
    lang = _heartbeat_lang()
    strings = _ovl_strings(lang)
    _vapi_ensure()
    out = {"ok": True, "v": 1, "settings": s, "lang": lang, "strings": strings, "phase": _game["state"],
           "preview": None, "pregame": None, "board": None, "result": None, "ask": None, "lol": None}
    if now - _ovl["previewLolAt"] < LOL_OVL_PREVIEW:
        out["preview"] = "lol"
        out["lol"] = _lol_ovl_preview_data(now)
        return out
    step = _ovl_preview_step(now)
    if step:
        out["preview"] = step
        out.update(_ovl_preview_data(step, strings))
        return out
    if s["lol"]:
        try:
            out["lol"] = lol_ovl_state()
        except Exception as e:
            report_error("lol-overlay", e)
    if not s["on"]:
        return out
    for key, want, fn in (("pregame", s["pregame"] and _game["state"] == "PREGAME", lambda: _ovl_pregame(strings)),
                          ("board", s["board"] and _game["state"] == "INGAME", _ovl_board),
                          ("result", s["result"], lambda: _ovl_result(strings)),
                          ("ask", True, _ovl_ask)):
        if not want:
            continue
        try:
            out[key] = fn()
        except RiotError:
            pass
        except Exception as e:
            report_error("game-overlay", e)
    return out


def ovl_action(body):
    body = body if isinstance(body, dict) else {}
    act = body.get("action")
    if act == "il":
        with _il_lock:
            cur = _il["askAt"]
        if body.get("id") is not None and body.get("id") != cur:
            return {"ok": False, "error": "stale"}     # Vorschau oder schon eine neue Frage
        return instalock_answer(str(body.get("answer") or ""))
    if act == "dismiss":
        if body.get("kind") == "result":
            _ovl["dismissed"] = str(body.get("id") or "")
        elif body.get("kind") == "ask":
            _ovl["askHidden"] = body.get("id")
        return {"ok": True}
    if act == "lolspell":
        return lol_ovl_spell(body)
    if act == "lolpos":
        return ovl_lol_pos_save(body)
    if act == "open":
        _ovl["dismissed"] = str(body.get("id") or "")
        threading.Thread(target=open_overlay_in_browser, daemon=True).start()
        record_feature("game_overlay_open_report")
        return {"ok": True}
    return {"ok": False, "error": "Unbekannte Aktion."}


def _ovl_alive():
    proc = _ovl["proc"]
    return bool(proc and proc.poll() is None and time.time() - _ovl["seen"] < OVL_ALIVE)


# ---- Prozess ----
def _ovl_err_tail():
    tail = ""
    try:
        with open(OVL_ERR, encoding="utf-8", errors="replace") as fh:
            tail = fh.read()[-600:]
        os.remove(OVL_ERR)
    except OSError:
        pass
    return tail.strip()


def _ovl_tail_short(tail):
    """Telemetrie schneidet nach 300 Zeichen ab - bei einem Traceback stand da
    nur der Anfang ("File ... in main"), die eigentliche Ausnahme fehlte. Darum
    zuerst die Ausnahme, dann die Stelle (letzte "File"-Zeile + Code), dann der Rest."""
    lines = [l.strip() for l in tail.splitlines() if l.strip()]
    if "Traceback (most recent call last):" not in tail or len(lines) < 2:
        return tail
    exc = lines[-1]
    where = ""
    for i in range(len(lines) - 1, -1, -1):
        if lines[i].startswith("File "):
            m = re.match(r'File "(?:.*[\\/])?([^"\\/]+)", line (\d+), in (\S+)', lines[i])
            where = ("%s:%s %s" % m.groups()) if m else lines[i]
            if i + 1 < len(lines) - 1 and not lines[i + 1].startswith("File "):
                where += " | " + lines[i + 1]
            break
    return "%s @ %s" % (exc, where) if where else exc


def _ovl_should_run(now):
    if now - _ovl["previewAt"] < sum(d for _, d in OVL_PREVIEW) + 2:
        return True
    if now - _ovl["previewLolAt"] < LOL_OVL_PREVIEW + 2:
        return True
    s = ovl_settings()
    # League-Partie laeuft (Prozessliste, 2 s gemerkt) - Spell-Timer brauchen das Fenster
    if s["lol"] and _image_running(LOL_GAME_PROC):
        return True
    # Zustand vom _game_watcher (alle 5 s, prueft game_ready) - hier kein eigenes tasklist
    return s["on"] and _game["state"] in ("MENUS", "PREGAME", "INGAME")


def _ovl_start(now):
    try:
        _save_json(OVL_CFG, {"port": PORT, "token": _ovl["token"], "parentPid": os.getpid(), "errFile": OVL_ERR})
        exe = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
        if not os.path.exists(exe):
            exe = sys.executable
        _ovl.update(stopping=False, seen=0.0, stopAt=0.0)
        _ovl["proc"] = _sp_popen([exe, OVL_FILE, OVL_CFG], cwd=BASE, creationflags=CREATE_NO_WINDOW)
    except Exception as e:
        _ovl["crashes"].append(now)
        report_error("game-overlay", e)


def _ovl_stop():
    proc = _ovl["proc"]
    _ovl["stopping"] = True
    if proc and proc.poll() is None:
        try:
            proc.terminate()
        except Exception:
            pass


def _ovl_tick(now):
    if not ovl_available():
        return
    proc = _ovl["proc"]
    if proc and proc.poll() is not None:
        code = proc.returncode
        _ovl["proc"] = proc = None
        tail = _ovl_err_tail()
        if not _ovl["stopping"] and (code != 0 or tail):
            if code != 0:
                _ovl["crashes"].append(now)
            report_error("game-overlay", RuntimeError("Overlay beendet mit Code %s %s" % (code, _ovl_tail_short(tail))))
    if _ovl_should_run(now):
        _ovl["stopAt"] = 0.0
        if not proc:
            _ovl["crashes"] = [t for t in _ovl["crashes"] if now - t < 600]
            if len(_ovl["crashes"]) < OVL_CRASHES:
                _ovl_start(now)
    elif proc:
        if not _ovl["stopAt"]:
            _ovl["stopAt"] = now + OVL_STOP_GRACE
        elif now >= _ovl["stopAt"]:
            _ovl_stop()


def _ovl_watcher():
    while True:
        _ovl_wake.wait(2.0)
        _ovl_wake.clear()
        try:
            _ovl_tick(time.time())
        except Exception as e:
            report_error("game-overlay", e)


# ============================ Account-Wechsel erkennen ============================
# Wer den Account wechselt, bekommt sonst minutenlang die Daten des alten
# Kontos zu sehen (Token, Namen, Party, Presets, Shop hängen alle an der puuid).
# Ein kleiner Wächter prüft daher im Sekundentakt, wem der Riot Client gerade
# gehört, und wirft bei einem Wechsel ALLE Caches weg.

_account = {"puuid": None, "gen": 0, "ts": 0.0, "name": None}
ACCOUNT_INTERVAL = 4.0


def _peek_subject():
    """Nur Lockfile + Entitlements — bewusst ohne das grosse ShooterGame.log."""
    try:
        if not os.path.exists(LOCKFILE):
            return None
        with open(LOCKFILE, "r", encoding="utf-8", errors="replace") as fh:
            parts = fh.read().strip().split(":")
        if len(parts) < 5:
            return None
        basic = base64.b64encode(("riot:" + parts[3]).encode()).decode()
        status, ent = _http("https://127.0.0.1:%s/entitlements/v1/token" % parts[2],
                            {"Authorization": "Basic " + basic}, timeout=5, local_unverified=True)
        if status == 200 and ent:
            return ent.get("subject")
    except Exception:
        return None
    return None


def _clear_account_caches():
    """Alles wegwerfen, was an einer puuid haengt."""
    with _auth_lock:
        _auth["data"] = None
        _auth["ts"] = 0.0
    # Besitz/Shop/Loadout liegen seit 2.5.4 je Account (acct_cached)
    with _cache_lock:
        _stats_cache.clear()
        _match_cache.clear()
        _rr_cache.clear()
    _pregame_cache["data"] = None
    _pregame_invalidate()
    _pregame_mid["id"] = None
    _pregame_mid["ts"] = 0.0
    _self_name["puuid"] = None
    _self_name["name"] = None


def note_account(puuid):
    """Von get_auth() aufgerufen: gesehene puuid festhalten (Wechsel-Generation
    fuer die Oberflaeche, siehe game_ready()/gen weiter unten)."""
    if not puuid:
        return
    if _account["puuid"] != puuid:
        if _account["puuid"] is not None:
            _account["gen"] += 1
        _account["puuid"] = puuid
        _account["name"] = None
    _account["ts"] = time.time()


def account_state():
    return {"puuid": _account["puuid"], "gen": _account["gen"]}


def _account_watcher():
    while True:
        time.sleep(ACCOUNT_INTERVAL)
        try:
            subj = _peek_subject()
            if not subj or subj == _account["puuid"]:
                continue
            first = _account["puuid"] is None
            _clear_account_caches()
            _account["puuid"] = subj
            _account["name"] = None
            _account["ts"] = time.time()
            if first:
                continue
            _account["gen"] += 1            # Oberflaeche laedt daraufhin neu

            # vry.exe selbst hält Namen, Ranks und Party des ALTEN Kontos fest
            # — es liest den Account nur beim Start. Darum bekommt es einen
            # sauberen Neustart, sonst stehen in der Lobby weiter alte Namen.
            with _proc_lock:
                if _proc["desired"] and vry_running():
                    _kill_all_vry()
                    time.sleep(1.0)
                    start_vry(force=True)
                    _proc["note"] = ("Account gewechselt — RankYoinker wurde neu gestartet, "
                                     "damit die Namen stimmen.")
        except Exception:
            pass


# ---- Skins/Shop vorladen (2.5.4) ----
# Nutzerwunsch: Die Reiter sollen schon fertig sein, wenn man sie anklickt - sonst
# gab es waehrend einer Riot-Sperre nur Fehler. Laeuft, sobald ein Account erkannt
# ist (Start oder Wechsel), holt nur, was fehlt oder veraltet ist (Shop: erst nach
# dem Tageswechsel), nie in der Agentenauswahl oder den ersten 2 Minuten eines
# Matches (die gehoeren den Spielerdaten) und in der untersten Stufe der Riot-Bremse.
WARM_RETRY = 60.0
WARM_MATCH_SETTLE = 120.0


@_bulk_priority
def _warm_account(puuid):
    """True, wenn alles frisch da ist (ein "stale" = letzter Stand nach Fehlschlag zaehlt nicht)."""
    good = lambda r: bool(r.get("ok")) and not r.get("stale")
    ok = True
    ts, ent = acct_cached(puuid, "ent")
    if not ent or time.time() - ts > WARM_ENT_MAX_AGE:
        ok = good(entitlements(force=True)) and ok
    ok = good(get_shop()) and ok                    # fragt nur, wenn der gemerkte Shop abgelaufen ist
    if not acct_cached(puuid, "loadout")[1]:
        ok = good(get_loadout()) and ok
    if not acct_cached(puuid, "agents")[1]:
        owned_agents()
    return ok


def _account_warmup():
    done, next_try = None, 0.0
    while True:
        time.sleep(5)
        try:
            puuid, now = _account["puuid"], time.time()
            if not puuid or now < next_try or not game_ready():
                continue
            st = _game["state"]
            if st == "PREGAME" or (st == "INGAME" and now - _game["since"] < WARM_MATCH_SETTLE):
                continue
            if pd_gate_state()["paused"]:
                continue
            if done == puuid:
                # schon vorgeladen: nur den Shop nach dem Tageswechsel nachholen
                ts, shop = acct_cached(puuid, "shop")
                if not shop or not _shop_expired(shop, now - ts) or st != "MENUS":
                    continue
            if get_auth()["puuid"] != puuid:
                continue
            if _warm_account(puuid):
                done = puuid
            else:
                next_try = time.time() + WARM_RETRY
        except Exception:
            next_try = time.time() + WARM_RETRY


# ============================ Log-Auswertung ============================

RE_STATE = re.compile(r"(?:first|new) game state: (\w+)")
RE_SCOREBOARD = re.compile(r"getting new (\w+) scoreboard")
RE_MMR_PLAYER = re.compile(r"/mmr/v1/players/([0-9a-f-]{36})(?!/)")
RE_CONN_ERR = re.compile(r"Connection error, retrying")
RE_PARTY = re.compile(r"retrieved party members: (\[.*\])")


def parse_progress(lines):
    """Liest aus dem Log-Ende, was vry gerade macht -> Ladefortschritt fuers Overlay."""
    tail = lines[-400:]
    info = {"phase": "idle", "state": "", "loaded": 0, "total": 0}

    recent = [l for l in tail[-12:] if l.strip()]
    if recent and any(RE_CONN_ERR.search(l) for l in recent[-6:]):
        info["phase"] = "waiting_riot"
        return info

    start_idx, state = -1, ""
    for i, line in enumerate(tail):
        m = RE_SCOREBOARD.search(line)
        if m:
            start_idx, state = i, m.group(1)
    if start_idx == -1:
        m = None
        for line in tail:
            s = RE_STATE.search(line)
            if s:
                m = s
        if m:
            info["state"] = m.group(1)
            info["phase"] = "starting"
        return info

    info["state"] = state
    after = tail[start_idx:]
    puuids = set()
    for line in after:
        m = RE_MMR_PLAYER.search(line)
        if m:
            puuids.add(m.group(1))
    total = 10 if state == "INGAME" else 5 if state == "PREGAME" else 1
    if state == "MENUS":
        for line in reversed(after):
            m = RE_PARTY.search(line)
            if m:
                total = max(1, m.group(1).count("'Subject'"))
                break
    info["loaded"] = min(len(puuids), total)
    info["total"] = total
    info["puuids"] = sorted(puuids)          # wer schon geladen ist (Lade-Ansicht hakt ab)

    if any("Traceback" in l for l in after):
        info["phase"] = "error"
    elif len(puuids) >= total:
        info["phase"] = "done"
    else:
        info["phase"] = "loading"
    return info


# ============================ Match-Wächter ============================
# vry.exe liest den Spielzustand nur, wenn es den Wechsel selbst mitbekommt.
# Startet es mitten in einem laufenden Match — oder war der Riot Client beim
# Start noch nicht bereit — bleibt die Oberfläche leer, bis man von Hand neu
# startet. Genau das nimmt dieser Wächter ab: Er fragt Riot im Hintergrund
# nach dem echten Zustand und startet vry.exe nur dann neu, wenn es
# nachweislich etwas verschlafen hat (mit Karenz- und Abklingzeit, damit
# daraus keine Neustart-Schleife wird).

_game = {"state": "unknown", "matchId": None, "ts": 0.0, "since": 0.0}
GAME_INTERVAL = 5.0
STALE_AFTER = 12.0        # so lange darf vry.exe hinterherhinken
SYNC_COOLDOWN = 90.0      # Mindestabstand zweier Nachhol-Neustarts
START_SETTLE = 25.0       # frisch gestartetes vry.exe darf erst mal laden
_sync = {"last": 0.0, "match": None, "mismatch": 0.0}
# Matchende und Dodge schneller merken (2.5.5, Nutzerwunsch). In Agentenauswahl und
# Match liest der Waechter zwischen zwei Durchlaeufen jede Sekunde die eigene
# Chat-Presence (lokale Riot-Client-API, keine Riot-Anfrage). Meldet sie einen anderen
# Zustand, laeuft der naechste Durchlauf sofort - hoechstens alle GAME_FAST_MIN s und
# nur GAME_FAST_MAX s lang, falls Presence und glz sich laenger uneinig sind (dann
# wieder der normale 5-s-Takt). Im Menue reicht der normale Takt.
GAME_FAST_STEP = 1.0
GAME_FAST_MIN = 2.0
GAME_FAST_MAX = 20.0
_game_fast = {"last": 0.0, "first": 0.0}
# Antwortet glz mit einem Fehler (Sperre 429, Riot 5xx), ist der Zustand unklar. Bis 2.5.4
# galt das als Menue - seit die Seite dem Dienst beim Matchende folgt, stuende sie dann
# mitten im Match in der Lobby. Haelt das laenger als LIVE_UNCLEAR_MAX an, doch Menue
# (sonst bliebe nach einem Match mit Riot-Stoerung ewig das alte Match stehen).
LIVE_UNCLEAR_MAX = 30.0
_live_unclear = {"since": 0.0}


def _live_state():
    """Echter Spielzustand laut Riot: INGAME / PREGAME / MENUS (unklar -> RiotError)."""
    # 2.8.2: Netzfehler (glz lehnt ab, TLS-Handshake haengt, lokaler Riot Client antwortet nicht) zaehlen
    # wie eine unklare Antwort. Bis 2.8.1 flog die Ausnahme durch: der Rueckfall unten (Presence,
    # LIVE_UNCLEAR_MAX) griff nie, der Zustand blieb z. B. auf PREGAME stehen - Telemetrie: 88 Minuten lang,
    # und das Spiel-Overlay fragte die ganze Zeit jede Sekunde die Agentenauswahl ab.
    def ask(path):
        try:
            return riot_get("glz", path % auth["puuid"])
        except (OSError, ValueError):          # URLError/Timeout/abgelehnt, kaputtes JSON
            return None, None
    try:
        auth = get_auth()
    except (OSError, ValueError):
        auth = None
    s1 = s2 = None
    if auth:
        s1, j = ask("/core-game/v1/players/%s")
        if s1 == 200 and j and j.get("MatchID"):
            _live_unclear["since"] = 0.0
            return "INGAME", j["MatchID"]
        s2, j = ask("/pregame/v1/players/%s")
        if s2 == 200 and j and j.get("MatchID"):
            _live_unclear["since"] = 0.0
            # Der Agentenauswahl-Cache bekommt die frische ID gleich mit
            _pregame_note(j["MatchID"])
            return "PREGAME", j["MatchID"]
    # Menue nur bei eindeutiger Antwort (kein Match = 404) oder wenn die eigene
    # Presence es sagt, sonst bleibt der alte Stand (siehe LIVE_UNCLEAR_MAX)
    now = time.time()
    if (s1 in (200, 404) and s2 in (200, 404)) or _presence_state() == "MENUS":
        _live_unclear["since"] = 0.0
        return "MENUS", None
    if not _live_unclear["since"]:
        _live_unclear["since"] = now
    if now - _live_unclear["since"] > LIVE_UNCLEAR_MAX:
        return "MENUS", None
    raise RiotError("Spielzustand unklar (core-game %s, pregame %s)" % (s1, s2))


def _presence_state():
    """Eigener Zustand (MENUS/PREGAME/INGAME) aus der lokalen Chat-Presence, sonst None."""
    me = _account["puuid"]
    if not me:
        return None
    try:
        status, j = _riot_local_get("/chat/v4/presences")
    except Exception:
        return None
    if status != 200 or not isinstance(j, dict):
        return None
    for pr in j.get("presences") or []:
        priv = pr.get("private")
        if pr.get("puuid") != me or pr.get("product") != "valorant" or not priv or "{" in str(priv):
            continue
        try:
            d = json.loads(base64.b64decode(priv))
        except Exception:
            continue
        if not isinstance(d, dict):
            continue
        # Riot wechselt zwischen verschachtelter und flacher Struktur (wie presences.py)
        st = (d.get("matchPresenceData") or {}).get("sessionLoopState") or d.get("sessionLoopState")
        if st in ("MENUS", "PREGAME", "INGAME"):
            return st
    return None


def _game_wait():
    """Bis zum naechsten Durchlauf warten - frueher, wenn die Presence in Agentenauswahl
    oder Match einen anderen Zustand meldet (siehe GAME_FAST_*)."""
    end = time.time() + GAME_INTERVAL
    while True:
        left = end - time.time()
        if left <= 0:
            return
        time.sleep(min(GAME_FAST_STEP, left))
        if _game["state"] not in ("PREGAME", "INGAME"):
            continue
        st = _presence_state()
        now = time.time()
        if not st or st == _game["state"]:
            _game_fast["first"] = 0.0
            continue
        if not _game_fast["first"]:
            _game_fast["first"] = now
        if now - _game_fast["first"] > GAME_FAST_MAX or now - _game_fast["last"] < GAME_FAST_MIN:
            continue
        _game_fast["last"] = now
        return


_game_roster = {"match": None, "map": "", "queue": "", "side": None, "players": []}


def game_state():
    """Spielzustand fuer die Oberflaeche — unabhaengig davon, was vry.exe sieht."""
    g, now = _pd_gate_read(), time.time()
    shard = ((_auth.get("data") or {}).get("shard")) or ""
    out = {"state": _game["state"], "matchId": _game["matchId"],
           # since: seit wann der Zustand gilt - die Seite verwirft damit Heartbeats von
           # vry.exe, die noch vor dem Matchende/Dodge gebaut wurden (2.5.5)
           "since": int(_game["since"]),
           "ready": game_ready(), "at": int(_game["ts"]), "riotPause": pd_gate_state(g),
           "snapshot": {"match": _snapshot["match"], "restored": _snapshot["restored"]},
           "pdRequests": dict(_pd_counts), "report": match_report_state(),
           # seit 2.6.7: /mmr/-Budget (Anfragen im Fenster / Obergrenze) und Verlaufs-Zaehler
           "mmrBudget": {"n": len(_pd_mmr_times(g, now)), "cap": _pd_mmr_cap(g, shard),
                         "learned": int(g.get("mmr_cap") or 0)},
           "history": dict(_hist_flags),
           "session": _session_brief(),
           "partyEval": _party_eval["last"],
           # seit 2.7.0: Spielstil - nachgeladene Karten-Matches, neu gebaute alte Kurzfassungen, laufende Nachlade-Auftraege
           "style": {"fetched": _style_more["fetched"], "upgraded": _style_more["upgraded"],
                     "pending": len(_style_more["pending"]), "errors": _style_err["n"]},
           # Diagnose: wann die Seite zuletzt /status fragte, wann vorgeladen wurde
           "page": {"seenAgo": int(time.time() - _page_seen["ts"]) if _page_seen["ts"] else None,
                    "prefetch": _prefetch_done["key"],
                    "prefetchAgo": int(time.time() - _prefetch_done["at"]) if _prefetch_done["at"] else None}}
    if _game["state"] == "INGAME" and _game_roster["match"] and _game_roster["match"] == _game["matchId"]:
        out["roster"] = {"map": _game_roster["map"], "queue": _game_roster["queue"],
                         "side": _game_roster.get("side"), "players": _game_roster["players"]}
    return out


def _vry_view():
    """Was glaubt vry.exe gerade? — aus seinem eigenen Log gelesen.

    'log' und 'lines' kommen mit, damit der Haenger-Waechter am Zeilenstand
    erkennt, ob sich ueberhaupt noch etwas tut.
    """
    path = newest_log()
    if not path:
        return {"phase": "", "state": "", "log": None, "lines": 0}
    try:
        lines, size = _log_tail(path)
    except Exception:
        return {"phase": "", "state": "", "log": None, "lines": 0}
    info = parse_progress(lines)
    info["log"] = path
    info["lines"] = size                # waechst mit jeder Zeile - fuer den Haenger-Waechter reicht das
    return info


# ---- Hänger beim Start ----
# Trotz aller Vorsicht kann vry.exe stumm stehenbleiben (beobachtet nach einem
# Kontowechsel: letzte Zeile 'opened lockfile', danach nie wieder etwas). Der
# Prozess lebt, also greift weder der Watchdog noch der Nachhol-Neustart. Von
# aussen ist das nur an einem Log zu erkennen, das nicht mehr wächst und nie
# einen Spielzustand gemeldet hat. Genau darauf wartet dieser Wächter — statt
# dass man von Hand stop_vry.bat und start_vry.bat hinterherschieben muss.

STALL_SETTLE = 20.0       # so lange darf ein frischer Start ohne Log-Zeile bleiben
STALL_AFTER = 25.0        # so lange darf das Log danach stillstehen
STALL_COOLDOWN = 45.0     # Mindestabstand zweier Entstockungs-Neustarts
_stall = {"path": None, "lines": -1, "since": 0.0, "last": 0.0}


def _vry_stalled(now, view):
    """Haengt vry.exe im Start fest?

    Zwei Bedingungen zusammen — einzeln waere jede harmlos:
      1. Das Log waechst nicht mehr.
      2. vry.exe hat noch NIE einen Spielzustand gemeldet.
    Nach dem Start ist ein ruhiges Log voellig normal (Menue ohne Ereignisse),
    darum zaehlt Punkt 2: fehlt der Zustand, ist vry.exe nie fertig geworden.
    """
    path, lines = view.get("log"), view.get("lines", 0)
    if not path:
        return False
    if path != _stall["path"] or lines != _stall["lines"]:
        _stall.update({"path": path, "lines": lines, "since": now})
        return False
    if view.get("state"):
        return False
    return now - _stall["since"] >= STALL_AFTER


def _maybe_unstick(now):
    """Startet ein stumm haengendes vry.exe neu."""
    with _proc_lock:
        if not _proc["desired"] or _proc["giveup"] or _proc["armed"]:
            return
        if now - _proc["last_start"] < max(START_GRACE, STALL_SETTLE):
            return              # frisch gestartet -> es darf noch anlaufen
    if now - _stall["last"] < STALL_COOLDOWN:
        return
    # Fehlt die Region noch im Spiel-Log, wartet vry.exe zu Recht — ein
    # Neustart würde nur erneut ins selbe Loch laufen.
    if not region_ready() or not vry_running():
        return
    if not _vry_stalled(now, _vry_view()):
        return

    _stall.update({"path": None, "lines": -1, "since": 0.0, "last": now})
    _kill_all_vry()
    time.sleep(1.0)
    res = start_vry(force=True)
    with _proc_lock:
        _proc["note"] = ("RankYoinker blieb beim Start haengen — automatisch neu gestartet."
                         if res.get("ok") else
                         "Neustart fehlgeschlagen: %s" % res.get("error", "unbekannt"))


def _resync_allowed(now):
    """Darf gerade ueberhaupt neu gestartet werden?"""
    with _proc_lock:
        if not _proc["desired"] or _proc["giveup"] or _proc["armed"]:
            return False
        if now - _proc["last_start"] < max(START_GRACE, START_SETTLE):
            return False        # frisch gestartet -> es darf noch laden
        if now - _sync["last"] < SYNC_COOLDOWN:
            return False
        return vry_running()    # laeuft nichts, ist der Watchdog zustaendig


def _maybe_resync(state, mid, now):
    """Startet vry.exe neu, wenn es den aktuellen Zustand verpasst hat."""
    if not _resync_allowed(now):
        _sync["mismatch"] = 0.0
        return

    view = _vry_view()
    seen = (view.get("state") or "").upper()
    # 1. vry hängt in der Riot-Retry-Schleife, obwohl das Spiel läuft
    stuck = view.get("phase") == "waiting_riot"
    # 2. Riot ist in einem Match, vry zeigt nachweislich etwas anderes
    behind = state in ("PREGAME", "INGAME") and seen and seen != state
    if not (stuck or behind):
        _sync["mismatch"] = 0.0
        return

    # Erst wenn der Widerspruch anhält — ein einzelner Tick während eines
    # Zustandswechsels ist völlig normal.
    if not _sync["mismatch"]:
        _sync["mismatch"] = now
        return
    if now - _sync["mismatch"] < STALE_AFTER:
        return
    # Pro Match genau ein Nachhol-Neustart. Hängt vry dagegen in der
    # Retry-Schleife, ist ein weiterer Versuch nach der Abklingzeit richtig.
    if _sync["match"] == (mid or state) and not stuck:
        return

    _sync["mismatch"] = 0.0
    _sync["match"] = mid or state
    _sync["last"] = now
    _kill_all_vry()
    time.sleep(1.0)
    res = start_vry(force=True)
    with _proc_lock:
        if not res.get("ok"):
            _proc["note"] = ("Neustart fehlgeschlagen: %s"
                             % res.get("error", "unbekannt"))
        elif stuck:
            _proc["note"] = ("RankYoinker erreichte den Riot Client nicht — neu gestartet, "
                             "das Spiel laeuft ja.")
        else:
            _proc["note"] = ("Laufendes Match erkannt (%s) — RankYoinker wurde neu gestartet, "
                             "damit es geladen wird." % state)


# ---- Spielerkarten vorladen ----
# vry.exe braucht nach dem Matchstart noch ein paar Sekunden (Namen, Loadouts,
# Raenge); erst danach zeichnet die Seite die Karten und fragt "Letzte 5
# Matches" und Partys an. Der Dienst kennt den Kader aber schon vorher - also
# holt er die Daten gleich selbst. Die Seite bekommt sie dann aus dem Cache bzw.
# haengt sich an die laufende Abfrage (_single_flight). Nur wenn die Seite
# offen ist bzw. kuerzlich war (/status kommt im 1,5-s-Takt): ohne Zuschauer
# waeren das rund 60 Riot-Anfragen pro Match fuer nichts. Bis 2.5.0-dev17 galten
# 120 s - live (2026-10-15) kamen die Gegner-"Letzte 5" dadurch erst ~3 min nach
# Matchbeginn bzw. gar nicht: Liegt das Spiel im Vordergrund, drosselt oder
# friert der Browser (Opera GX) den Hintergrund-Tab ein, oder der Tab ist zu und
# wird erst mitten im Match geoeffnet - dann fehlten die Daten beim Hinsehen.
# Jetzt: Seite in den letzten 2 h benutzt = Spielsitzung mit Overlay. Die Anfragen
# laufen im gedrosselten "Letzte 5"-Takt mit niedrigster Prioritaet.
PREFETCH_PAGE_IDLE = 2 * 3600
PREFETCH_BASICS_WAIT = 10.0
_page_seen = {"ts": 0.0}
_prefetch_done = {"key": None, "at": 0.0, "n": 0, "complete": False, "tries": 0, "running": False}
# Im Match: hat das Vorladen nicht alles geschafft (Riot-Sperre -> "Letzte 5"/Partys fehlten), spaeter
# erneut - bis 2.5.7 lief es nur einmal je Match, ohne offene Seite fragte danach niemand mehr nach
PREFETCH_RETRY_GAP = 60.0
PREFETCH_RETRIES = 5


def _prefetch_basics(roster):
    """Agentenauswahl: Namen aller Spieler und Raenge der Gegner VOR Party-Erkennung
    und "Letzte 5". Dieselben Abfragen, die /api/pregame ohnehin stellt -
    laufende werden nicht doppelt gestartet (_in_background). Live 2026-10-15
    lief die Party-Erkennung los, bevor die Seite die Gegner-Raenge angestossen hatte."""
    ids = [p["puuid"] for p in roster]
    deadline = time.time() + PREFETCH_BASICS_WAIT

    def wait(kind, keys):
        while time.time() < deadline:
            with _bg_pending_lock:
                if not any((kind, k) in _bg_pending for k in keys):
                    return
            time.sleep(0.1)

    names_for_nonblocking(ids)
    wait("names", ids)
    names, _ = _names_cached(ids, time.time())
    enemies = [p["puuid"] for p in roster if p.get("team") == "enemy" and names.get(p["puuid"])]
    for u in enemies:
        mmr_summary_nonblocking(u)
    wait("mmr", enemies)


def _prefetch_wanted():
    """Vorladen lohnt sich: Seite in den letzten 2 h offen ODER das Spiel-Overlay laeuft und zeigt
    Agentenauswahl/Tabelle (bis 2.5.7 zaehlte nur die Seite - wer nur das Spiel-Overlay nutzte,
    bekam Gegner-Raenge, Partys und "Letzte 5" dort nie vorgeladen)."""
    now = time.time()
    if now - _page_seen["ts"] <= PREFETCH_PAGE_IDLE:
        return True
    if now - _ovl["seen"] > 30:
        return False
    s = ovl_settings()
    return bool(s.get("on") and (s.get("pregame") or s.get("board")))


def _prefetch_match(state, mid):
    if not mid or not _prefetch_wanted():
        return
    key = "%s:%s" % (state, mid)
    pd_ = _prefetch_done
    # Agentenauswahl: die Gegner tauchen (wenn ueberhaupt) oft erst nach ein paar
    # Sekunden auf - solange der Kader nicht voll ist, weiter nachsehen
    retry = False
    if pd_["key"] == key and (state == "INGAME" or pd_["n"] >= 10):
        if (state != "INGAME" or pd_["complete"] or pd_["running"] or pd_["tries"] >= PREFETCH_RETRIES
                or time.time() - pd_["at"] < PREFETCH_RETRY_GAP or _pd_bulk_paused()):
            return
        retry = True
    if state == "INGAME":
        if _game_roster["match"] != mid:
            return                            # Kader noch nicht da -> naechste Runde
        # Gegner zuerst: die eigene Seite liegt meist schon aus der Agentenauswahl vor
        puuids = [p["puuid"] for p in sorted(_game_roster["players"], key=lambda p: bool(p.get("ally")))]
    else:
        try:
            _, _, roster = _lobby_roster()
        except Exception:
            return
        puuids = [p["puuid"] for p in roster]
    if not puuids or (not retry and pd_["key"] == key and len(puuids) <= pd_["n"]):
        return
    tries = pd_["tries"] + 1 if pd_["key"] == key else 1
    pd_.update({"key": key, "at": time.time(), "n": len(puuids), "complete": False, "tries": tries,
                "running": True})

    def run():
        try:
            ok = _prefetch_run(state, roster if state == "PREGAME" else None, puuids)
        finally:
            if pd_["key"] == key:
                pd_.update({"running": False, "complete": bool(ok), "at": time.time()})

    threading.Thread(target=run, daemon=True).start()


def _prefetch_run(state, roster, puuids):
    """Ein Vorlade-Lauf. True, wenn alles da ist (sonst darf _prefetch_match spaeter erneut)."""
    ok = [True]
    if state == "PREGAME":
        try:
            _prefetch_basics(roster)
        except Exception:
            pass
    # Dann die Party-Erkennung (eigener Thread): seit dev17 warten die "Letzte 5"
    # auf sie (_pd_bulk_wait) statt umgekehrt - schon ab hier (_pd_party), nicht
    # erst ab ihrer ersten Riot-Anfrage
    with _pd_count_lock:
        _pd_party["n"] += 1

    party_done = threading.Event()

    def party():
        try:
            r = premades()
            if not (isinstance(r, dict) and r.get("ok")):
                ok[0] = False
        except Exception:
            ok[0] = False
        finally:
            with _pd_count_lock:
                _pd_party["n"] -= 1
            party_done.set()
    threading.Thread(target=party, daemon=True).start()
    # Nacheinander: die Riot-Bremse laesst ohnehin nur ~3 Anfragen/s durch,
    # so ist wenigstens eine Karte nach der anderen fertig statt alle zuletzt
    for pu in puuids:
        if _pd_bulk_paused():
            return False                  # Riot-Pause: spaeter erneut (_prefetch_match)
        try:
            r = card_data(pu)
            if not isinstance(r, dict) or r.get("error"):
                ok[0] = False
        except Exception:
            ok[0] = False
    party_done.wait(120)
    # Spielstil (2.7.0): Matches auf der aktuellen Karte im Hintergrund - erst jetzt, alles andere ist wichtiger
    try:
        _style_prefetch(puuids)
    except Exception:
        pass
    return ok[0]


# ---- Stand des laufenden Matches ueber einen Neustart retten ----
# Nach einem Update oder Neustart mitten im Match fragte der Dienst fuer alle
# zehn Spieler alles neu bei Riot ab (Karten-Stats, Party-Erkennung,
# meistgespielter Agent, RR-Verlauf) - dutzende pd-Anfragen auf einmal, genau
# der Stoss, der Cloudflare-Sperren ausloest. Seit 2.4.9 liegt der gesammelte
# Stand des LAUFENDEN Matches in DATA_DIR/match-snapshot.json, immer nur fuer
# dieses eine Match (Agentenauswahl und Match haben dieselbe ID). Beim Start
# prueft der Dienst als Erstes, ob die Datei zum aktuellen Match gehoert, und
# uebernimmt sie dann; Abfragen warten so lange (_snapshot_wait). Im Menue wird
# die Datei geloescht. Gegenstueck in vry.exe: src/match_snapshot.py.
MATCH_SNAPSHOT_FILE = os.path.join(DATA_DIR, "match-snapshot.json")
_SNAPSHOT_CACHES = (("stats", _stats_cache), ("mmr", _mmr_cache), ("agents", _agent_history_cache),
                    ("hist", _hist_cache), ("rr", _rr_cache), ("names", _name_cache))
_snapshot = {"match": None, "since": 0.0, "sig": None, "restored": 0}   # restored: fuer /api/gamestate
# Format je Cache: aendert sich, WAS ein Cache-Eintrag bedeutet, hier erhoehen -
# ein Snapshot aus einer aelteren Version (Update mitten im Match) bringt diesen
# Teil dann nicht mit, der Rest bleibt. mmr 2 = Rang mit Act-Uebernahme (2.4.9).
_SNAPSHOT_FMT = {"stats": 1, "mmr": 2, "agents": 1, "hist": 1, "rr": 1, "names": 1, "premades": 1}
_snapshot_ready = threading.Event()


def _snapshot_wait():
    """Vor jeder Spielerdaten-Abfrage: erst den gespeicherten Stand pruefen lassen."""
    _snapshot_ready.wait(6.0)


def _match_current(ts):
    """Eintrag stammt aus dem LAUFENDEN Match -> gilt bis Matchende, ohne TTL.

    Die letzten Matches und Partys der zehn Spieler aendern sich waehrend des
    Matches nicht. Mit den TTLs (Karten 5 min, Party 15 min) fragte ein F5 oder
    Neustart spaeter im Match alles erneut bei Riot ab (seit 2.5.0 nicht mehr)."""
    return (bool(_snapshot["match"]) and _snapshot["match"] == _game.get("matchId")
            and _game.get("state") in ("PREGAME", "INGAME") and ts >= _snapshot["since"])


def _snapshot_clear():
    _snapshot.update(match=None, since=0.0, sig=None, restored=0)
    for path in (MATCH_SNAPSHOT_FILE, MATCH_SNAPSHOT_FILE + ".tmp"):
        try:
            os.remove(path)
        except OSError:
            pass


def _snapshot_restore():
    """Laeuft beim Start als Erstes: gehoert match-snapshot.json zum aktuellen Match?"""
    try:
        snap = _load_json(MATCH_SNAPSHOT_FILE)
        if not snap.get("match"):
            return
        state = mid = None
        deadline = time.time() + 30.0
        while time.time() < deadline:
            if game_ready():
                try:
                    state, mid = _live_state()
                    break
                except Exception:
                    pass
            time.sleep(1.0)
        if state is None:
            return                              # Spiel (noch) nicht erreichbar - Datei bleibt (_snapshot_tick)
        if state in ("PREGAME", "INGAME") and mid == snap["match"]:
            _snapshot_apply(snap, mid)
        elif state == "MENUS":
            _snapshot_clear()
    except Exception as e:
        report_error("match-snapshot", e)
    finally:
        _snapshot_ready.set()


def _snapshot_apply(snap, mid):
    """Gemerkten Stand des laufenden Matches in die Caches uebernehmen."""
    now = time.time()
    restored = 0
    fmt = snap.get("fmt") if isinstance(snap.get("fmt"), dict) else {}
    same = lambda name: fmt.get(name, 1) == _SNAPSHOT_FMT[name]
    with _cache_lock:
        for name, cache in _SNAPSHOT_CACHES:
            if not same(name):
                continue
            for key, value in (snap.get(name) or {}).items():
                # leere/verborgene Namen nicht: sie bekaemen hier einen frischen
                # Zeitstempel und sperrten die Nachfrage weitere NAME_TTL_HIDDEN
                # (live 2026-10-15: Update mitten im Match, Bericht mit "Unknown")
                if name == "names" and (not isinstance(value, str) or _name_hidden(value)):
                    continue
                cache[key] = (now, value)
                restored += 1
        pm = snap.get("premades")
        if isinstance(pm, dict) and pm.get("data") and same("premades"):
            _premade_cache.update({"match": pm.get("match"), "ts": now, "data": pm["data"]})
    _snapshot.update(match=mid, since=float(snap.get("since") or now), sig=None, restored=restored)


def _snapshot_tick(state, mid, now):
    """Aus dem Spielzustands-Takt: neues Match -> neuer Stand, Menue -> loeschen,
    sonst Geaendertes wegschreiben."""
    if not _snapshot_ready.is_set():
        return
    if state == "MENUS":
        if _snapshot["match"] or os.path.exists(MATCH_SNAPSHOT_FILE):
            _snapshot_clear()
            _digests_save(force=True)           # Match vorbei: Kurzfassungen gleich sichern
        return
    if state not in ("PREGAME", "INGAME") or not mid:
        return
    if _snapshot["match"] != mid:
        snap = _load_json(MATCH_SNAPSHOT_FILE) if os.path.exists(MATCH_SNAPSHOT_FILE) else {}
        if snap.get("match") == mid:
            # Gehoert doch zu diesem Match (beim Start war das Spiel nur noch nicht erreichbar) -
            # uebernehmen statt loeschen; bis 2.5.7 wurde hier alles neu bei Riot geholt
            _snapshot_apply(snap, mid)
            return
        _snapshot_clear()                       # Stand eines anderen Matches gilt nicht mehr
        with _pd_count_lock:
            _pd_counts.clear()
        # Vorladen und Seite koennen ein paar Sekunden vor dem ersten Takt anfangen
        _snapshot.update(match=mid, since=now - GAME_INTERVAL - 2.0, sig=None, restored=0)
    since = _snapshot["since"]
    data, newest, count = {}, 0.0, 0
    with _cache_lock:
        for name, cache in _SNAPSHOT_CACHES:
            part = {}
            for key, value in cache.items():
                if isinstance(value, tuple) and len(value) == 2 and value[0] >= since:
                    part[key] = value[1]
                    newest = max(newest, value[0])
            data[name] = part
            count += len(part)
        pc = _premade_cache
        if pc.get("data") and pc.get("ts", 0) >= since and str(pc.get("match") or "").startswith(mid + "|"):
            data["premades"] = {"match": pc["match"], "data": pc["data"]}
            newest = max(newest, pc["ts"])
            count += 1
    sig = (count, newest)
    if sig == _snapshot["sig"] or not count:
        return
    try:
        payload = dict(data, v=1, fmt=_SNAPSHOT_FMT, match=mid, since=since, savedAt=now)
        tmp = MATCH_SNAPSHOT_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, default=str)
        os.replace(tmp, MATCH_SNAPSHOT_FILE)
        _snapshot["sig"] = sig
    except Exception as e:
        report_error("match-snapshot", e)


# ============================ Oberflaeche im Browser oeffnen ============================
# Tray, Startmenue/Desktop-Symbol (open_app.vbs -> "vry_log_server.py --open-app")
# und das Oeffnen nach der Installation (setup/open_overlay.bat) oeffnen die
# Oberflaeche als ganz normale Website im Standardbrowser des Nutzers.
# 2.5.0-dev3 bis dev6 oeffneten stattdessen ein eigenes App-Fenster (Edge/Chrome
# mit --app=) - auf Wunsch des Nutzers wieder entfernt (2.5.0-dev7): zu
# eingeschraenkt, und Opera/Firefox koennen es gar nicht, dann kam ungefragt Edge.
HOSTS_FILE = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "drivers", "etc", "hosts")
DETACHED_PROCESS = 0x00000008


def _local_status_ok(port, host="127.0.0.1", timeout=1.5):
    try:
        with urllib.request.urlopen("http://%s:%d/status" % (host, port), timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def overlay_url():
    """Kurzadresse http://rankyoinker/, wenn der Installer sie eingetragen hat
    und Port 80 antwortet - sonst http://localhost:1101/."""
    try:
        with open(HOSTS_FILE, encoding="utf-8", errors="replace") as fh:
            has_host = any(re.search(r"(^|\s)rankyoinker(\s|$)", ln.split("#", 1)[0]) for ln in fh)
    except OSError:
        has_host = False
    if has_host and _local_status_ok(80):
        return "http://rankyoinker/"
    return "http://localhost:%d/" % PORT


def open_overlay_in_browser(url=None):
    url = url or overlay_url()
    try:
        webbrowser.open(url)
        return True
    except Exception as e:
        _ulog("Browser oeffnen fehlgeschlagen: %s: %s" % (type(e).__name__, e))
        return False


def _open_app_cli():
    """"vry_log_server.py --open-app" (Startmenue, Desktop, nach der Installation):
    Dienst starten, falls er nicht laeuft, dann die Seite im Standardbrowser oeffnen."""
    if not _local_status_ok(PORT, timeout=1.0):
        try:
            _sp_popen([sys.executable, os.path.abspath(__file__)], cwd=BASE, close_fds=True,
                             creationflags=DETACHED_PROCESS | CREATE_NO_WINDOW)
        except Exception as e:
            _ulog("Dienst starten fehlgeschlagen: %s: %s" % (type(e).__name__, e))
        for _ in range(24):
            time.sleep(0.5)
            if _local_status_ok(PORT, timeout=0.8):
                break
    return open_overlay_in_browser()


# ============================ Lesezeichen-Symbol ============================
# "Als App installieren" (PWA: Manifest + Service Worker) gab es von 2.5.0-dev2 bis
# dev14 - auf Wunsch des Nutzers wieder entfernt. Geblieben sind das Symbol fuer
# Lesezeichen/"Zum Home-Bildschirm" (apple-touch-icon) und der Start-Link /?d=<Token>
# (siehe do_GET), damit schon angelegte Handy-Verknuepfungen weiter koppeln.
_APP_ICONS = {
    "/apple-touch-icon.png": "iVBORw0KGgoAAAANSUhEUgAAALQAAAC0CAMAAAAKE/YAAAADAFBMVEX////+/P79+fz6+Pr5+Pr79/r59/v59/r59/n49/r79vn59vn49vn69fn49fj39fj39ff39Pj29fj29Pf19Pf68vf38/b18/f08/by8fX47vPx7vPv7vLv6/Du7fDt7PDt6/Dt6+/s6/Dt6u/s6u/r6u/45u3z5+7x5+7v6e/v5u3t6e7r6e7q6e3r5uz64+r63eTu3+Lk3uDt09fXztDmt73BtbfLlJnHf4WfkZOJenunW2LdM0JyZWdaPUD9KUH1J0B7Ji0/JSYxJyYwJSQvJCMvIiIrIiD6Fjy/ESx8EhtTERY0HB0rGxs4DREsDhAnHRwlGRgmFRUiFRUkERIiEBAkDA4kCAoeFBMdEBAdDg4fDQ0cDAwbDAwdCwsbCwsaCwseCgoeCAkcCQocCAkaCgobCQkbCAkaCAgXDw0YDQwVDQsYDAsUDAsZCwoYCwoZCwkVCwoZCgoXCgoWCgoTCgkNCgkZCQkXCQgVCQgUCQgRCQgPCQgMCQgJCQgYCAgZCAcXCAgWCAgUCAgTCAgQCAcOCAcMCAcKCAgKCAYICAe3AyBuAQhgAgpVAglKAghKAAZCAghCAAU5Awk6AQYzBAgzAgYzAQQ6AAQ0AAIuBQgrBQktAwcoBQgoBAcoAwYlBgklBQglBAclAwQvAgUuAQIuAAIrAQQpAQMmAQMiBgkgBgkiBQcfBggeBggcBggdBQcaBwgaBgcZBwcZBgcaBQcZBQYiBAciAwchBAciAwUgBAcgAwUiAQMfAQMdBAcdAwYcBAcdAwQaBAYaAwQdAQMaAQMXBwcYBgYWBwcWBgYVBwcVBgYUBwcUBgYUBgURBwcRBgcRBgYRBgUQBwYQBgcQBgYQBgUYBQYVBQYTBQYRBQYRBQURBQQQBQUXBAUXAwQVAwQWAQISBAQQBAQSAQEOBwcPBgcOBgYNBwYOBgUMBwYMBgYMBgUPBQYPBQQNBQUPBAMNBAMNAQELBwYJBwcLBgUKBwUIBwcIBgcHBwcGBgYKBQQKAgEGAwICAACBCZefAABXL0lEQVR42q29d0CU19b2PWDvsbfYS6JG7BhN5Dli1GMXsSGCdFCJHkEdijqhg7GjqPSmINJBkCYKKHVgGHoRFKR3BMQI8l5r34Oac87z/vF97wJmBiThN9dce621933fe3itzc01zXl5NXkiUXZ2tlCYnpGelpaSEh4SFh5KERT05knokydBwcGBAQExMX6PHz8OCHj8mO4f+/n54Yvd0/cahw4Famhp6Orqhujq6ujoCsyMjAwMDc3VLA3MRAaWphRWZ3F/4eI50/PnL168dOnSObrpNm3qvvTJtOsv28sI2/Pdly9fsrX5YNv9wfrTx0/df30THY1/ffyLV5+fR5FfKs4uzs5MT89ISwsPE4SEhBEvUF8Elb+IDwyMjwkO8Kfw48Ldz++Q39fHfocQj/H5mLC1wKyrqamtyzfj8w1TVS0MzIQGFiaW586ZnjUG+QWbcxfOX8THpYsM+qL1J9vuCwBHXO62vWAH6Es2+Fmn9eVuLj5+ZOyfGuv+6v6L19zcnJ2dl59dUlSSmZmVnk4qhyWHhIZD3cBAqBucFB8cEBNAuPjy8MC9h7uHp4c7F37c3SFg+x1yJ/0fawAc1DoQG9QGZqoWOgILA+E5aGxy1sqSQZteOH/+PHDP2QH0wodL3dZNny4Ra3c3vr186fIlmw82nZ1Wf/0FYsL9+JEp3dhA0DX5kBrMxcVi6AxnRISFh4M4+MWLYPggIMb/ZUxUVFRkZKSnv4cHcFm4uOCh+yF3+ta9PwDN+eSxhgapTRYJC+ELNC10+JYGENrE1MRYZApqaxPTC9Aace7S+Uu25+0ud1r1wBu2tpdsL3eadl6+3Nlp3WMH6E+dHwGND4lJOjrIHjWi/OyyEnFJtjA9MyOjqDCFvAyV44ODIbB/VJT/y1gQRz596ukJQk8PF1dXMOMWNy7u9JCT+gs3uf6xBhMb7hYYJWua62hbpPOBfM7E3JSgczno8+dtztnCEedtbDsv0AN82V62Ne28ZGvbbdNDSgP/8l+fWDB7dNjB47y8grJsIJOd04vKCwvDYeYn8UHx8QkxATFE6/8sGrwUbq5OYOXCzdnV1cnJxcXN2RO37vSBcIJZSOtA8jaNSC3dMEGYpoCvnirMNDAxtTQxF4ksLS2tCBoGuWRzzgasF21tbS/gq9OWRiJ7eLm7ugdPxRrfgrSjs8PuI6P+0IEbnri0rEwsLinOwBAsKixMgc6Jz58/T4iFJ6IjPSM9PeLcvMDr5ubm4+Pj/DXYN05Ozo7OTi4s3F2cnDzI5BKPPNbS0tHV0gM030ygSdQWliJzS5HlOUBbAvrCxYs25+wuXgJlp+0FMgfBdndaAf4vm+pPdh121pcvdf/1ydLSxMTEmqURmw+ktFicmw93ZKZnZAA5LAzWeBEfHw8fR5LAbp6ujzheCbGPs7f3N+hOboCmIGwnJ84jkhQYGKilpaUrCFPng1onVSQ0MDYVp1sgieQaS6DrTC8hh1ywsbU1tWVhZ3fZxpqY6z/ZXei2w1Pp7u4xNkDmNGXQXR9I6bySPAzC4gzyc2F4aMSTF4nPY2KIGdCkr9sjXx+O2bs/HBzw5U3wjo7OdxyJ3ZG4oTTncAl2QGCQLqBV+Xy+uUATIsPXYnNL03NWZ0wZ9HkbK4y9S+c7LtmYXrKljGd32a7BuvMvG+vP3aYdfyH5YQR+MjY4w6BBXWfH7IEhSMxFxByR+OTF8+fxUU+fMh8ziZ3BzKEC1sHhjoMk6IG3N6CZ4o6E7ero6uL0FRvWhtIhYeq6fL6RebK2sanI0MRKbGxpVW1iak3MF22sLl60BbvtRVOGbGNne9mqursaWcPqw1/nu1BmMPosLCyMTaw+IYl84qAhc3oxKgq8kRIRQdaAytHR0Z5ezBPOPt6+Pt7eDn/j/cKNcL5zx/GOIxfOPnfIKZIESKUzENAh6rohfCMzCyHf3DLH0CQX1LncQLzIoC9evNBhc/ECzH3JxsbGzjr3Q11Bj51p0yfrDuRogv7MAmmv868GZo/iTOiclgFolp2fgzk62svLS2JkKPzg7t1+ytv2+Pga7InY03O5400mcfSBWZy4bMKoHweS1KqaIQJDI2NzC765qcjI0irXIlfEPH3hvDUHbXPxoimquo3NRbs6q05rUc9F066PsAcSCtmDqD99ukyPrZvwLQ/tRkZqWnJKSlgyUh3HDJm9fH0krrj7kEHfvf3fwt7ewf6L6KS1M9Oaqc0cgnQdgk8zI0NAWxqdNc3HGKy1tKqxtCZqTunzNucJ+iKgras/Wed+vnjuwyfTeuQSgkbhMb1gZWr98a/LnzqsmT0yMzNhjpSwEKRn+DkmNuopdPZFgPku8d69e+/2PY7xJuLWzf7gVMcd9GfUdxg1GRxyu3MpG9SA5hvyjS2Q8dItreqNTG3qLa3rrUB4gZQ+D6VtLuLbCzYdVrnddbk956160EN1shSI9NFjfNbE5Aw8/anD6gMVGR7KYEZaSmFY2JPg+Phg6PyUZOZ0BjKo7vcT3/4bcj/5TU5xkpyBOzCH92sNaLR8aEGMjE0sLC1FFiZWBcagNq2uJ1sze5yHPS5Y2TTY2FjldoL5glXPB6t6O1tJXP5AveIZ00+fbKo/IIGgjKOvS4afQ548QXaO5/z8yJdDvgtPkMq3bt7iaG+wuE5fN6/j8xt2ey7uwC13HDmpiRlDUQ+13MzMQiQEtKWppeWFXAtTm1rLOlCfrzO9eOk8oK0BXQ3ohjoRMduZ1ndhTNpcumjb2Wnb3dPT2tPT88nG6tNHDro4MyOckh2XOGLB7OtGziDme9D41q17t27dunHjC+/1/xIcuH0/OOdvYB9C96ehoa6peUxTTZuaU0tTK0tLmxaTCxebQGl50abL1BrQTRfqci/anLexrDOts7bssrNs7YBjGmzgcju7S7asVfpkZ41K/lECjcQRERGR+CI+IRZj8NEjX2Q4RnyPcL8QX/tf42/o9pxTqMK7Uh8bGBwUGhKWnJyanm5gwaYBlqY2rZYXOutMG6ox+pqs0IPgGdRbQ2nLessmq/oOk4KOhsa685Ca4iL1fpcu21h96Ob6D0BTVYl48iQR1IB28/F2uC/B/Rvs1f9bfIMv4b6DjsQ9MiYmMCQoPC09XSjEvAjpDi3eBSsrq4tNmL3knrOzuni+s8n04oUGU+t6a+vqOsv6c7WW1VY5TQ1N9U02dY0NLKPYoNXrtiZmdNccNNokdElPwBwDb8Q9enifg77xlZkju/K/xt/Yr+MT0HAH1UQtqEzIIksrUyRolp5tRKYXu0zhYDvT8xcvIdldqLOqrUEKtDapNmm2qLcqqK2TBEHb2Fyy67YS2XWSNThoYUZROTEnIkNHPrqzEbH9z2345KL//n+JP/9kv/Pnn39+/cXt23c4uLlGQuSUlLTMTHFuQW59brVNHWaFSHXooi80WJleqrbuML2ImeJ5Bm1Zk1tndaHa2MqkWpRrKaquroU/6qyrL9pQ+r5oZ23V1QloNutCl0e1MCIc0M9hjke+23/9n/9r/FNy918D/NuvXL1+/2Hcy4Q35eVFRcWlYnSRubnV1XV1NjS/6shFhjt/vsMKrVIDoNHiWeOuziQv19qq2tok17jWUmwpzs3Lw3/RUF1HedDGpqM+t8vGVjJZJKWLWOcPczyPikYZfHbt1//5x3+Jf/5fg2i3X71x6/7Dhw99fR/FPUuIiCgsysjMycnJL6jJrba2ppafqLuskC3O21lfsKnmoM8D2qrWMq+gmpTOPVONXC7OFeU1N9fgqdrAIjY21UiAHXYkcyfNGLt5WYDmcod/tNcjnwe+V0HN1CTW/ifAfsT48Ih7BhCdcEF75eqNe/cpHjx84PMoLu7Zy1dJheVvs7JKxDllBQXZBH2eKYzq10XZArWwrhopw9IK+c7KxrTaMldkZXUh1yjHosZCZCHKF+XlNedVVzc12DQ2NOYW9HTYdCAJslk5OlReVnl54ZOIxOfx8SxHP7x7/9qvEuL/FhKX/OMfv/aL2x8PH/r4PoLIL1++egNvvC2uLC3FrKglH362Pt8fF20brTAU6y5YWzcC2pp6pgYryCuqBna6yDjXQiwUQumavJrmVlGuCFHfWN9kZ2fXYGfXSSsKf33iIeHB0y+eU74jfzy4x6gJ7x9/Z5fg/kpD7cpVFJ1veNGqPHpEIpPK5W/evM2qLH5NzHn5NXUQmqiplyOVobVt3QW89qbWVqyS2wDaCnymIosc49z0TGEmWPMALSxryyl711LX0NjYgCpjZ2NrZ0vTMV4RlI4gT0dBadTvB0h417Z945AvtJy4127cutcf9+/fffAAuBwwifzy1aukN2/fvq2srCx7V4aoya+prgO0NXVHNkBEMmgFJvKfNVwBaivL6tw6QGcDOz3HJD89Mz0nXyTKzqsxL2PLX/W1dU2trQ1NdjYNnTa2n9CW8DBloXqInpTS9KMHDyhN39j2bcaQiHvt1r2v4kr09WG8z0hhACclwRlv3lRStLwj6Obm+gLKt1ZW1ImakrIXTC/kotM0FeVSSUfGswS2hUgkhhHScoxF5qS0pSi/1Ky0GcFGZG1dY2NXVyPGpO0Hy/rPvKKUQi57xMQ+JVP7MOpb277FvfEt7kMWvswQcUTMgCHxqwoEnPG2vPJ1Tk5BTmVZaVluPSK3ut7qghVgTdHY0bqHpejcOVNaR0hHgTQ1sbLIRTslFlmKUsXGYnOhUJgvyi9LLiZgINfU1NbWdTXWN9R1dHR0WbX0NKGMF3LZI5ZBP/LxuctRA/fK1W/MQMBww4MHPhzwo0decXEYB7EYDAnBscGheMEiwlNSUrJSzdIx5TexMDmH23OIM2d+//3k7/g6ceLkCX184YG+mv4J/aMqeKB/1kgoEGVmZaLdFpuL03MyM/PFLeZZzfA1ckgz3dZ1NLbWNYBZVN9Tm8fLRMpLRO8RHBsbyeayJDVRI41JGiaJzKTvI+YGzrwkbEUVF72979/3cvG5r6+Pvr4Jbo4n+Xf84nu6paiqYrfhmuqpGcWZQpGZyCzHPEsoLMsWZ7VkZ2fT0iiUrsmD1q11dV1NlvU9TVY9gKb0EQrqBEjNJuDUld6/e/u+730J7t27rL3fTbFz5075ryH3b7Hhv8b6/lj3X2L9BrmDVRWhmkXJqal6Qn6xTjI/NVlQrCPOA7VYlMvAm+EzNCTG+T1ouLtQXNh6BzcNf8pNDtlU1nH9atnVsrJrVn+JVatWrlixYvGPP/7www/Tpk2bOHHiqOHDpRFSCN7/95BevU4usbdQIyVMI0UzE9DJAq0i9RyxSEjDMz+/Ji+3JremBsw5Pbming+5vCxadIwg6ODgSEjNaY3w2SnLYzhSUtL9MXzQcMSoUcBFjB49kYtJ/xmTJ08eP2HClMkTJoyfPGHy+LGTJo2fPHns+PGTJ00aTXeTJ08aj18bO3bKpEnf4Rmv3lBRcTBIK1QjTSdV949kvWJAi9HNQmwydq5VbnWtkehzfnorbM0rLqalJbYYFhPNLdG4Yqj5PPB+eHctb+G0b2PSRHxNmjiJYU4c/QV69Gg8BfZsho+ih6NGjBgyZMjAgQOHDRk2ZPCwEUMGDRo8ZNDwIcMHDhuIx0PxL0OGDBoydOAA6YEDBwwYOOi7UTyerHzFIY0QrQy9tGSk6tLkHGTuTDEdnsiGq6tz842ErTXp7a2wNaCFGYUpoRGJicHxCdGRbDC6usEiDxzu+qzjTZv4NSZ9EZVwJ43FDd2PYswEPVzCTNAjCBpwg8E3BN8PHTgUz2PYsGEjhw4dOmTg0AGDBg6SHgRiUEsPGDBmDG/GhopDurqpycjTQmE2CqMl80e2CFUnl5jrRenNNcK6HhG3hJBCi3hPMBmPjCJsV6L2feD94OV63sRvqb+NsewLwGNHTxpN4MNHIJhrRo8cQVoPHELAxAzeEUMG49HQUSMpho0YOnQAwUL1AYPBjW/HSPPWV6hrCgSpqcnm6cJ0YyNzCwsLGosYjDX5BsJmkUV9jUVdj5UllC4qorlLSsSL+MCYGLbkL1nF8/VxrviGetLEf3PtJHyMHzt6/KTx478bPWbMqDEjATxixHC6GTliECEPHDYCxEOHDMJzGDZkBOwB4BHDhg4dDKkh9gBIjodD8BQGjRjKW191kA55mKViRpmemgr27LLSnBxxfpkgHcw1ZRY1XZY5PbySYmFxUVpKYXLhi8BAzG05aFc3TMndfH1dqzZIjZpII+8boceTymxMkdZjx44fA3HxNXI0BaQeOYKpCYMMGTQU98CGJYYw7fEIMg8dOnAQvpgz4BHy/IABo7+T2vDyoLq6tra2gbaBgba2mVCY9bqkpERcapTaLEwXiy3yGy2EvfU8kTgzk6Smhelg2DqGGcTTk1bzvNy8/N9vkB71b94A8mT2SU9g/NixY8eNhdD4pAD7mJGjAT1mKLQdCVWHDwIpxh0NTQIeNpQFPZXBAzjmoYOZ7KOlfpT3OOinrqHJQpWfnl5agg+xILXMQlCa+UdOPT+9XdTCw/DMzMpKY7n6SXBgQExUVIx/ZCSVdK9oz7hnHu/lRkpPGv0FF4yTJyFpjSd/EPpY+mbMWAIeO27M2LEjR48j8pFM95FjyCmwBmQfPGwovoHQbCgOgidGDBw4eDAcAn8Q84AB3/HWxjn5adCRJk1NdXVBqkAL93opGS1CszyxWUmrgXm7SAR7lJZgLKYVpqSE9x8DQGWMArSnVzTazVj393JTpaZ8N2k80Y2lLIuHY2DnyRMAToamnIznQsxjQDtGwg/Fx44k/mEjMQJpZNIXbEIqs1GJDyQXNiYHkuTSA4ZKycXt8fPz01AnbL4gvByd89vKsnRBiaVA3GycWi8qaW1E9khLTkmOeMIOzgYHB9DRoaeRT7284qK9qOdMSAjolZORmjJy/Fh8TMbH+Mnjxk7mysPkKXge48aBHrfjx4z5juwxmoGTW0aOpOcyBrkEnMjXGIJDRowcQuhDhw5iJsFP6MFAzicDRvJW7bZ3YmuAoBaEhQYFB2popKSEFBfrZTYL0tuEmc3NrbzKyqK3b2l+VJ6YlJiUgHj2jOs26QZfSUlavfIreVPGUk0bP2H8+AlU65g9xsEY48aNGU+2GDN2PHP1SMIF9SjO5hihI2lcosjAFsgkbIwymQeR4jA9pY6Bgwh5wNBBo3nr7u92l1DrhYREhIYGhyYXFSfrFZXxBcRc01rPa21ra21pe1daXJyVUV5YlJKCMvPiOa2gBr969QydZ0Jwosb7zat5U8dC3O8g9IQJ5AfIyyr1+HFkhXHjydSQmKGCawQ9g3H4diQ9hSEYkQwXYg/FHXMIBiqYh1JthNDkEUoj0tPkvJ24RWINOtgdHBoUnpaWrJn2TlfQnplZU9Nc18DDdLmgDBmEVnyTw9mBT7wmFAEJr169fJmQlPTmTfB7BaIm3gkTSGa6Gz9hEh6Nwcc4cvMYuHj0mHGjOfaRwyD1aK6UjMAwHEY5cDD7dgjL3cwiI4eMHjF0EEmNbDiIQY/gyd694+JBK/IaWiGhgY8DAkIKC1PSS3R036Vn5uWit67j5YmbMS2iA1zFNPFCF0IfzzErCAZ00vPEpPLyN29T3h+X5U2FOcaQ0mBlGtOjceOYm5nARI0YxgbjaIg9CuoCeCilDzhj+BBK0lRohqAJoW8kCRzpY/AgKjWo7MN5G+7f4daJQ0JCXrx4ERxRhFGnqfkuI+MdTQhq63nNKJFlBXBHcWYGWwIJpzMlgp/gl5MqMOtLTMLs+m1lVu95ooYZaNzBGRPGfQdcyDuGsKnAMCOMJJ2RL8jd5JMxI4dJVB3BnDwcfEznkUNGUsKm0j+Umii4hBoSQEut2mHvCOpDfhohgXR2Q2BEaJCGXmVqSmkpQTcTdH5efn7ZOyY1Gr6IUPJ+cHliYlBSxZvEJ4hEUL/O6v0AaorpXEydPvW/xZQpU+iGPUBMnoJsjuwyiXuIn0yaMmHKlAlINCNZHqHOZPjQYSwRoqsaJC09grf+4W46kHAoIOhJEmRLLEcfWhQWlpmNbjWvpjafR+d65OfnlJWWlGRSG1KUEh4eHvGmAlOwpIqkeObu4Ig3RZXpbZ/X8f7fhdTY8UNGjKbxiUQ4nOAHo1+hbnWo9ES5B0zqgCCmtN+TICTkwoxMdKkiTAiaeTV5eZgviwtKQc2ap3I6opiY8CTiSeKbN4kU5eVFbysr2wrae79OnP7/BM2/ZFfyeGMxDlBvuBQ4eNCI0SNQzYcOkh7Ok7W3d3I55BcQHJxIUkcQc1F6BqqgZXZ+QTOvvp4mjiX5wK4sRfdUlJFWiDl1BHySWPGGJr00xS7KynrdUtDS9/8ujsvJ8saMRGFEhz2YswkG7VD0IJgg8TY8pLEYGBzAlNagSqOlg9DW1uHzDXh1kLs2Ly9bnFNSkFNSUpSRkZ6RkiIIT04OKaxCDU0h4QsBXVza1mJqRWdrWF2wspIcu7xAD2nt8IK1tek50/4wsbSwSDdCQ2xiYW5uJghLtbAQCkWWQpGJlYklQiQSve/r2yCFTDdyIM0MaGiOGDOSKjpmBsOlVuy4g2QdEBgc/zwhPjglLa0oIysr53Vx6evXpQX1vPraVloRobNrssuoxtD8i1bKUsLL3wKai6KsypKSd21t7V+jRxK9+ODuu3q66Of0j20U7/H5/n3Vu8qqqqpKWiuraqt8V0n/gt94V9bSt4E3dNxISn6UXSj1jEQikUbqG4W6eMeFjo3R6VF+wRpaWiFBIaFhyX+YoccW8RrrmpvxSRP1khykvpJMYTod3U8pTymseltemIyRm5ZSVASlS9+9a2vhiFt7/ksAuqnrm6fV/p6BV1YS9duKt28r8FVZ8baSftr+vteybz1vAqZkmD8OHTJyKGMmf6DGSC/c4e3k8fhxYHwManME5ih4xdOIorj4dRmvsbG1vgnGRuLLzsvNKRWXlCJjp6elZaSUV1XSsKSzKt6+zYJBwPyujYt+0A89TNmWtvaepqaepvqW/lfjPT7aq9hqDpjfvqmoqHj1qgLDqqqqgtR+/763p75PljdswBAq5OhPkLqRr0E9QFoaUj8kqWPYSRiBQSHhhUVFGIg5mMcUFAC6oampjgxSI4K1MbfJyaRTgzIyU5EyirNgcnxmpGcWZ5biJW1ue135Gsbi3PEBzD0ttDpaDNbW+vr6d+Ctr29pATxelzdvCBrOeFOBjuDVy7iXVVW791S8rSKle3ob+uSlUQUBPZgKJ1oUtCDSbChKrba/4+LvHoN8Swf1wjGs6GhISVlZfU09r6urrq6ePNLcnJ8rys4Xi3PwEqSnQ+5ign6LVyQLxJnFpZVlZQU17yoB8+5de09rYxegu7p6Wt9VVpZWtrW31LcwnVsI+d07/GJVcHASnPyGkJ/FxcU9evby5saNri8rAP2+t7fnczukHk9zmiGYz0DrwUOoZUXXJD1okNxDJw/3GERwMJ3USOUjOQ1iC4VCXmtXY2NTXWMzW1YViTBhzxaXZmYIS4pTS95VApgKfFYmCV1SUlZSRmikJv6LxsaOrsb69pZKTOeLAN3yGv4B7+vSUrbaCyNUJFVUvIHIQH7kG/dox7Z//Hrz1cuKysr37Ri+n3MxFicNGsAmCEPYhIZ67EGgHsVbfx8FxsPf38PdLzgoCMMwNKIwJTmDsKF0Y1NXE0ldU1OWl0trIzl0IlZJmZD+tJjlE9i8OFNcmp9X1lLWXNPSUsOeY2sjoqmppQW/947kpdt3lahFGAlos5jC8ETco0e+vg8f3t9B68fbX8W9Qi9Dlkb0bfpOmk1p0IBwDSvdgHoUTxb5w8MjMjbWH2UZ01d4BP541/a6NAfQwG6FQxrq6wFulZdnlZ2NuWTJu8zX79Fnl5SyKMkpfVdaVpaPp9bcgg8QtzY3djW01sFdEB+fZRio79oqy0nkt28oV7xirnj06JGP76N727fRIYWNcY9eVlB9badU+fnz+ZW80SNYB4smawRNIkcwqUfzYGonD393OlkxPiAgMEAjMLAwJExdWJpuzutqampsRaquxh9vbm5hqS87L7ukpDSzBNAlZSBmx3yAXFKWRxq30O81t7a1ttLQoyAbvytGEq6sLKeBB5GTXtHkh0R+8ODhw1vs+OQ//mfbPd84CXR7z2dwf17NG80WIMZwaxBookYMB/VwqZW7HZw8o2JpLpVEnWZ5eUS5X8Ch5Pb8fF4Tvcat6KzrmmqbOWcjROKCArH4fVsZ4MnL4lJUy5KygnwqRLQ4n9eCQdrWUl+AwVmQg4zCXPz2bcRbpLc3mLZJfOz74O79+9f7D6n+evU+QcPTNGJ7ac16NW8sQx4z7jvW+UHq4cOHA3rxjruOnp4uHp7u/pi4BvglFoaUBwYHFolFebwOjH9kALzOMDaJXcOw0fmJS9vbyqA5zRHEQM7OpzOWm+ubW1rwypRVtr3OyhIKKX9nFRWlvWXQiW/eQuOkVxKRH9IC/bWvR4G3P7yLDEIlBtC9vZ97Ptet5k3CdHg8unKaFY9AEz6crc1K/wBoV8/YlwmxsQnPnycmBj8JLzwUqJEmzs7nddoAu7GrrramkVI2l0byUdZrssva25nsSN/Z7HmwZXmYAc8sP78ks4ULlt6IuPJt+ZsKYgaxF9kCImP0fT1wve3e/YeP6DDj23dtKD0Yin2HZaQ4nRk0zRxGEvQgaj9uA9qFzofy9495HFSuEVQUEp6SIRYDuqOjq4MbjEgF7a1NrezoDL7E79rb3uX1Rw0mCzW5uehjy5pbWlvyy1q+RFmlxBtIF0n9+e3Bg/v37t+68g3y//x67b4EGtmGdSmtfXJSmKWN45an2KT+O27ZeBRv5fXbjm6e0QjydFJwaGFQWFEW0unrUl5nZ6dtRw9RN1BFb+2CQ941Y5w1i8ra21q+QDeDGVMzMjRSRf0X4LY2DpqNvookzhePfNnpF1e2/ePbQ3vb791/4Bv3DBNlzh49vXXoPiYP4dZ3vmPLD6O/Gz2cg1590/6Om5uLi6uLR0yMv39ieGhhGJ3irKUr4HV2d3bafehqaOpqoBGJzzpkhdrm1tY8FBFuYGJKhnwIa7TW51OugMtzCnJycrJyaAgWU5kux+B7U/HyGZB9fR4S8rXtf0f+nz9vkDviXlKapp6pB63A59VS4xnzuDHfjWcrgSOG00r3oIm8tfftvZ3daNEIGeR5jF9iUBCGThHK9DuenV1nd7ednV1XRwegUWlYOmmsb2rNrUHhA3R9c61ILK5vQn5pEZYRdCaGX0ZacnJySkpKeGFEIi3zQOOkhGjOF3RwbPuv3IHqr4a+cePeQ1+Mw6RCUvp9e09vV58cb/KYkeNodsxN6DEUR4wYDeqJqIj2zq6erk6urpGx8Qlvgv0SQ0PThJml8CXZo7uTKswHYIO7rpXVOqDnNve217cgXzTXvm7Let3eWtfTBse0SbplCrTKlUjLGH0EHU0JwxtWhsq/shMYvmH+lQ7++8AdCW84pakjt1ktNXUcm9SzWT0t+IwcPpSgpafJEbSbm6eXZ3RCgv/j8ojH5YWsQ379Gkrb2nZ3dth96GjqwZhs7GpqqKuva6xr6qpu6e1pba2po+ohTMd8q16IyUMWRQ4F7ovQs1K9TkJeioujpHyPGePXv4vMDH3j1r37vo+8Xia9oZpJDSw5euqEcRPGjZswlta5ad1v9KgRowE9mrfmnv0dRwYdHZPwIikg4E1oQEREKGZUycm87suAvtzZ0djQ0YMsAmygN4G0sa62vbW1sb6e6g4dLEayq2c5Azdl7/CBtoSrfa8SuIRx996te7eu/vnvvP/4x68//wJz3Lv76FE0G4bUMLVb9ckNmDJ5HLdkNWEyIVOdIZ1HwR337B2QPeis+MhYf/+kAP/CCHQ0aD2zMnl0Lmd3d6cNmYOYm2w6mKk7Guvqe3u7MCjrWmvrGjvq7BpqEdU1uTB1QQGa8cwszMvK4eaEl9F0AgOl5VtXt7FTWL7w/hPAa9csX7MDQt/1iYuLRkUmd7S9r+nbunLglAmTITVbgx0/HrPz78aMwzgcNEpq1Y5bDoCOZinveVJCYGFwQHhISHKynqaqOq/7L7ogptu2y67DtrOj6wPaVEJuaOyobvrcg7YECaW+sbautraOJgo1eYAugNSwx1taak18/oxKiY83IVOOI+Z/MF4OeNWyadOWbWRC+zwDNJoIckdu314YGgqzQ42TaS12/HdsoXgUuWPDPXtvbyjt6OTq5BnpH5v0pJCWo8PDQ8JS0nh2ly/bXf7Q3WlHNum0s2sgaJoZwNa9PZQEmyih1DXW1tTV1dTXVBNzQY44E4Ym5OdwhpcPnd95Y/s27jwh4v7Hr0zhhQuXLVu+fPgvN66BGYXlWewbskfVO1HfptUwNK3AYiBOILFHjx47ljsiOZG35uZNB28HR8+nntFxlPOQp588eVJYXpSFWVQmz67zsl33Xx8+XLbtpDpjS2WmscOmobHOur63h43Mpi48AxDX1tLB9ZpcQItpEBZKTjFz877N0vKX87Cg8JpVyxdOW0bEy5dPlL12DUJ7e7u9jI1l54OUtPXJyUhPHzeO1gTHTxg3dsKkMePHjiZX02FI6R/kb9nTafBPo+m0Ztfo2CT/mEKawYSEpNBARIq26/7Y/an7w2VGDWibhjo6A6eu9XMPmKnM4wd11XBIdW19bU1tfQsaVTIHmKmRQzG5/gWZAZMjCHf5MopVZI77D3zcvF4mIOFVVZb29awfNmz6FDh5Mm4m0GikAyCgZgcieRvu33RwcPZ29IyiBf6El7Hx5cGB5Uh5mEdhCgtolMSPnd0fPn1AaUSZ6fhgY9PQUIfZLqBzWnqoxMPZrS3N7Balva2MEl9hIopJ9CPvuw8fIsf9DXjhMgkui4m/3Lp+jxzt5vmSFrvTevvkaS2Tlicp2CL9hO+IeiyEHj0JM3GYw9nH29nzKV3U4REVGZkIoYMSwwuTUdNSeXbdl7th6o7uDx8+dENyuw92tkTd0WBd/7m9t/1djjg3JwezycyM1HS0osWUp9PovJbg2GgY4/a9q38SMBtzCydOIxf/LaTW3gDz7bs+j+JikxIDgt737V03QXrmVE7l/qC0N3YMxB41iSfrYH/7LqCdnb2exrEzdxL8/V7Q8m1iREpKRlYW7+Ony4T74YMdmKk62tl2NDR00YmHrZ97WwpaW+ppftLcXJJJSbr9naQ3QqaLdnO8fevKnxzw8omjJk774YcfFvaHhHnhqu3Xbt27DeW8omMDHlf07V2/kjd95lRa+p3CYXOK09r3GGJevfue/d273nQVxVNPD08PD0/PqKSo+BcvEkMjMCFPy8jiXYY/MBThabI2aY2kXWdjY/fBpuMzTE21vZZOI8rLRsPU8y6DFlYjCiOSYtwTKnyvbifgFdPGTiNgIP/w4w/95MsY97SN167duu3g7Ozm6vKyqncTkKfMYgvZU6dO/uoRQGMUjh0zibdSHp0SnXLk5eMU4+HiD+ZIj+ikmJj44CehIWECMzNznh107uqwu0zQ8MbHj3997KQLe+wu2XR97vmAUUhrOdSZotVrb0c/W4pmPzHI72XVCzmy8KRxxEtnrvwouWfwErGlf7537fqt23ccQVy1f4PsT1JT507/+xo8c8fYCRPGIvdNJeabdF0HnafvHI854vOEhMSEyMgkGg5vytnZczykaGDbXe78eJkU//ix+yOSH525Z9NI2YMluxqauNTXt1XmlIhzioueBARUVO3csHra8MnTF/VzMmIufuhXe9nENddu3Lhx8zam4Pvk1q2Ukpo+px95Sj/zlClceYE/iNnX3uEuXaji7e3jGRMVEx8fE//8eVIk+QPVBX0lUt4HSXTSSOz88NEWQl8k5A7Yo6cH00bMxDDTyi0oLSnOKcnMykrWeFVVAQLpiYsRP/64CJRMaHokof6RQS9buHDjjeu3bt2+K7dBdqW01MiZs77/fip33GPKF6UpkEAwbyHmuDt0rp+XV7RXZKS/R1RsTHwsoJ/T4n5hOYrL68pS9NPddg1dHR/sOiF4D7A7bTvZKAQ3yviHurralvqafHFuvVAnrTQns8gspKpPWU52uvQMGZlFFBLWRTPweMaiRV+kJmjpXyhz3KlaT4crZs75njtWM/2L1JLDMswj4ydM5a3e9dLRxxedv1uca3QUnT73NCY2AdAvXkREFNJ6XnFZSXYND01pA5pppA4o3UEVxvYict7FizZ1XZ8/d9XV5Bfk1uTm59YXYKKSqRNUVbVl/WrpQUtklixatGTJIknMWDSDi0US7B8JerjsDcocr+SGT5sx4/vp/UeYvvEzl0LofsKUqTxZxVdOcW6+zl6PnOMc42IpnsYyaCS7wsIUtgRZUpLH+9ABH9h1ka/B/AHFxY4uerCpq7OG0l019S05+fW5OdklZTmp/IreN3LrVkhPW7xoxjzggXlePzViNpjnfQM9bcUOgn6wZ/XwGVM5jaf/25GwfuYpk6eO462LeOniGuf2yNUT0M6xsdH4iI19TtDPoXR4YUZWZklJWXYer8sODWlDB6PuogTHLkti54fWfu5prcnNERfU52SWZFqkv+/dt0F2ovR0mcXEyPGS2Esk0LPwtYRRc/Ygc9y4dTNuHW8G0bKv/zh+N5l5Y8p06QEb3iO1uUS7eblFx3FKR0WCOh7M8WCG1EWZBJ2Xx3qPDhuq5ZjfdtjY2thegjOQqOuq8z73NOfn5hYUFOSITNo+f0aOlRq7mIgZ5CIOesmSefNm43PWLEDPnT1vySKJqaXX3iJzPNwgvWj6/3LskYbgBAKfzlsp9/6QPxqkOJdIF69op6eOz55Hka2hM4ohetLwlLSMDHFpSV4+rTDZQd6OD90fO/HIhmS2aSKha3NzP/fk5eTmFBQIzd/3mcjJLpaeuGgeA6YRN2NRv6PnzZ83ez5wZ8+eMXs+6c+YJ67acePGrdsPdq4YPWP61/g7N1FPmfr9MNj5/aGAmMhol1jPKM/IZy6xbrHxsVHRsTFsFCZGhIcXFgE6s5TWE3nMEujkepA7YO4GZuc6qoG5ot6espyS0sy2vj6FDaulh/9A+W2JjAxlOpn+WAzmBfPmzp47d/7sWTMg9JJ+6F8o2918JMtjQn8//fvv/z4WuaQ3ZcJUyLzhfUVAfGBMZKxHbGxMZFSCR+xTF/g5GswvkJ/pSCIr4Dml7/LymiXQNAy7OpDomhoaiJr6ZpGot60sRywWK8mtm4ScJS2Fm7+H9GDpyUtmz50/l8WCuWBn0KCWWkfmuPloA+9HxswFe/S3DDJ1+mCe7N6+0EA6w84j1iMhKjrSP8EjKuapE/jJ0C8SyR4RRUWoEaWlsHQZD8DUkH7o6YKj0d2hK62uqa6uqcm3yu1tzxcLhe2bNqzf8L/Gugnz5y8goRGz4Q7OHj+OWs2uLnooLzN1xgwinTVrJkHT5/Tvp36pMN+joGzofa+XGP8iODjGPdY9Piom0g+CR8VGHop/ER9PyOGwNB1gyywtLanJzm9m0B/sOrh5bQP1/hiBtOaYJyppby/JzEjPfM9OJ+7tj/cVVdxRq6qKlxVBqycznWfPnTV3AawNavj9hx+moRTevHnTWXbQohmEPPP7r/HVId9P501Yp9iXEv4mCZktAUq7x0dC6VjP+JiYFzHuLyA0WtLw8IjktAy25iHOK6tp5rE810WNEa0cYH5Ifs7Pz8/OF2W3t5UIMzLSzfkGfIGWOsXjgMDHh9zpCnG6ENjxjous1IJZJPP8+XDJ/Hlz582bg8SyWGr9res3bts/XC+1ZDrqyqxZ33PUM79QE/L3UlKym/qqwt+WJyXFJMTERMEX8f5RsIdnDHNGTPwL1kWHhqelphVllb4uK6C1Wx6s3PWhq4HQ6SKHBjCLcnOzC8Q5wsz2tsz0jLRUOoMWc9gnT9Cz0GXwsdwZ7T7Oji/XScnMmg1cGAMJBDLPo4T943DZ25ShfeUmQucZi5AOZ/ZDM09/D+bvZwFZrq8vuRDNWyIH7RHtGR/JQdPVkc+fB9MU/ElhYWFahjAzs/R1aU5+Xn4NKd3FfMGYqXWuKcgpoFOAhZXvK+mU37SUiMK3mKq8oP/Lc0KOe/SITrK2f7VB6qefOEOT0rOR8xZRWZy0WJ6uury7Z/VYlhzpH77/1h/fYxbAIZdm0AJV4vOkWNoTwD3aJcYj6qlHrCcdi4uPT4wPgKGpsNChz9JScXZBfl5NLcseDR2YbjcwazTX5BVki+ioRVZGcVsl22ggPLz8bVI5bTYQExMbF8dkfnj3/u2Hcj/M/olGIaT+CdQs5UHrxVKYmN5G5lgnvYSK0Ix5syjI2f3WnsqbIivX1lcsfktToOdoMaJioyMj3WNdoj0in3oiWcc8jQmOp5OBCuHoCDoRhSqLGPaoYXma9cx15Ofm2ua8PDFUFoszM9OKAI2SH/HkCV7BJEKmq+C93Hx9H7JrLHesGiszf8GCubNmz5m74Cek6e8JepGM1Nr7dP2qL0ohdSRULcnVX2Pm1DnrNvV9TkmuqiwvB3J0XNxTz6e0eQgVF0+CjmWtNBolOCTiSQQKS1pGpri0ND8b0xE0TI2Sa/9gjubmFozBEnGmOCszI7moilwR8QQVCQMFciA8aTGJ1p9v3borKyUz/6cF8AfcsWA+aiII58ySmb5y5y0woxROQvqbxSrlrNkSsVnMmjpna59+cmXlmzeJSZJNLVzpxiXOKRqzK8/YyNgoskd88IvEFzHo8NLQdsAdpeL87LyyMl5XY1NDHa1r1DXUNteWlRVk52fnZGVmpRUl4/9a+ATI8c9jEvACMmS6/vYurZnfvL9OWmbRknnz5/609KefoPNsyndzZk9fMkrO9+a92/ZxstKolqwngW3A3p9BEHOkZW2FWW2VmEElPGMXIzNuVxc0HW54BMEZNNoOiBYIoZGkMzPFwlIYF8Wlrt8bdTW1mFWVFYizxVlFGW+LUkIiqt5GPEnEfxrzFMjRT59ylznDGrduXb+3YTiYl8yfO2/BTz/R3ezZC9CDzF4itc4Xk2n7uA3SMvDzHE5i+H327JlfU99S3vq+sMqkhCQMak+6bsbLjdZHnbycoiG5R5SnS0I8+YPO+4p4EgR3ZNGxbrE4h0zNa6XuqBbo9c01Zfl5ZeJSOCMtA+MP0OWUMWLolFl2iQN3ZTZd/XL9xsaFMzBzmYfMPH/+T0swDuGPBXPn/DR59e57Dncd4uSm07/PmT1nxqyZLLHMonE4k3PIzJlzB8h91kqKfbXj6n0Hb++H3j79G294uULq6CgXlwQ/EjsoIiIU1OWZmVmlIM4poLVmHqxRDXc01dTn55LK4swsYUZKYUpoeGhhRdJzTCtjyMtPvWhDB7oC5jZj3rFq4mK0GfOAjMzx0wJ4esECyn2T5B7ae3vfqVjPk6GedQ5JPBd3syl1zJzFaiPgF0xZqVAeHxvts/3PG9xV27T1hqPvHTdnN08nTLQ8XaNiAgICgpGmQ8OfBKWkpoSlAI1cksNrbKpFdq6vbW5BtSnALDArqygNzKGhIREVSfHxyMtRTyM9vSTbDDjcvnfrxo1rN2SHL/5xMaDJGrA0jccFGIpLpda/tHfwRuF5g7ozbw6cga+5c2EQqMzG4kxinjlr6WDZ3sexnr7Xt/15DQXfnttQwecObOIJ6qgYpOzAgMDAoFBU8cKIEL2QkDDasyE5NVVInm6opeNBZfllJTk5WRlZWdx15KHBLyqSYlia82T7ZtCGGbclzD9LL/4B0EvmLZi/gJjnk9gLZi0dt9oJv+fj6+scpy0rLTObbEFNIJzNzD1zJseMJ7BUakOVi5fzwyv//PPKtWu0OYG9g733HWcvZ89IV6fYyChPj+DggMB4aB0eUVhcWVlZ/Prda3bpHa+BMkdNK0QuKMmmXWDosjm2m0Ng/KsEtqMK5Qw3n4fetDMCXU5+7dovExf/8MOPNGuBxCx7ABk1cdZU+Tg8O59HXm4eFb+tnDqPjcA51P8xmWfSJ8c9a870H+TjnJwd7m3/57btV65xF5w73LF3JoO4ucb6R3q4B8MgQVpamho6AnPj9PTiEjqtAHNEuma4ls7MK8spzszJzMhgJ62HP3kR7x/zKpa7GMOLtnN4SDsj0OXk165tXEYLG6Q00sd8Zo6foOcsMoezL56hF1KNe6/coFmsY51D9pAwz2Iu+Z7Ql4xYvcfR2dv++rZ/QuyrEmz73Y6O7FhLlLufu8sh9YMHDxw4onzkyNEjx08cP6F/xkSEmQsGYg1qt7gsX0xLMZkpgA5nuzkQNFnDk21OAjvfkzBjEBLyYoL+qT/IHINlXzp60Wn5T6NjYhMC+9bzls5dgEFIyWM265oIeTZzCh4i771y9HG4eZWot1+9Sh04Xd0Papb3/AL8D70ICtRUPQrkI0dUThxRUjpy/PhJU15HdX4zptx0BBaJI4M2VGGXn9H2JC9RrNgVLzQE791ml+1fu3p17XAoTdBIdUu5QYjUsWDB9zJ4vVEo6CLFhISExLDP66SIejYlkblz4AiOWmLumTNnTJJ75uRw8+Z2uix6+/arsDaJfcfJ0dHFw9MtNjDY3z2RjsOFhmmrqRwBsBLFcV4tLS2Ky0oLUAYz6fTYFDQbdD0Dpmovn7Lk7My2oGDeuHbt6pWfhy9byISWWbJoydKlS4G+gMahDEaWk1tcNHTGHDox4k1K5QXZwTKczKQ02YRY57CUMmvOjCWTVu/xvHP75rVt3MXcnEcY9Z6DB52cYmMSAtxfIOWhNS5K5wObQSvxampy8zAKS8ty6CKMZBg66AVdhEFN1zMvT4nODvck3rh69ZeJyxYu/OKOpUTNxqHM4HVVnnGQOZYdzE5MLH+T1rt35ZSfZmGEzqVyTg0scAGNsQmxZ8yQkV736o7DbWYQsghREzYdadlDcTDAzyMR6TccDXVRkcFX6PqCggLUQeo30lLgjlCmM62UPPPqZ759u59547KFDPpHgoY7CBncS5dOX6mQxJaxaDoan5CYWPjmbVqf3JSZYEVtmc1GJBpZTBVmz5tD5Z2mOIM2vLS/zRmE0/oqLGLPdjUh6H379h88lIhMHZaSglmixYnDhw8TNDHni4upptDx+ZDwF89p27boKE/POO7aRIe79/qZr2xfM62fGZ6W6Lx0KYQeJlf1+GXC09gEEENoatzfVgr7NkgtpaxB0FR+IDYmZfMpdc+mBakZMvK+RM0OgfyTo75+k3Y14aTev2/fnoNBEcCiC5gzcwzBfJhXVkDnauZA6IyUNLbp3AvoHEWXJtIGXT4SP9/kmK+snUhKE7SMxB4/MXQZqXW9fgkJsf7xgfFsJbkwpehtVmWbqG8db+nMmbPZRHIurekwsYkdrSya70Gy7nfsb968zh0dYxcjX4Otd99x3NNPvW+PqgZJTWtMr0lrHnSGn7OysjIyUmifD8ZMpfupG6Al7Ua/zjQIIfRCElpmyZJ+Uy9dsHTKaqU3wQRNZ9CFBAVBmZS3We8qS9s7ZaWWzoSLCZtIZ5NL0MaimZ0zZ94MGSr8t2/evvrPr9Sw9e7duznoPft27dq564BySASwM1KFYiWCLhOXFaDjyCyimhKKCQ5dCIXiQNBs7xqHe/f6mX+h45n97vgJyEs4gyxdOkWuV5dOxH8cGhiiq6cXhh6hqOhdZVFbwefDq8ctZdDzaF0EqKwjpJg/Z86MRT9Ok4uzv21/b/u2bRw1DHKLtCbq/fth612I/cp6YeHJqckWWcZM6dLS0ky65oxdvRXMCU0Nv5vbIxCziRVLdleubGRHByWpYzEKyxJyNMaijPT6Pq1wrSdPAh7r0vk6AkFycnpGcVr4u5Z2q75N079fQPV8riT7kTcQc+axRRKZaav3eNs73Nz4ZVOTK1dvYDB6OzuxkchB71I8opNMW98Is+DpnJJ3pVS9kwuTQyB0cHwAWqQourTP1dmXdty5fe+WJEHTIPwGWobxUu8hM1nWJC0EpggK1NCj68R0+QIz89RkvdKcvNpWKwxGTCTnUiEkbFoh4cDnzJ+3aMniFdPWvbxzbyMXbHuWKyiO1Cu6eRzas4ch79u5a5+ypoD26yk+ocjLQVnJpONsbEvCJ/GsrcO8ytPN2dlHkuxu9g/C5Yz5h8XcEiT5gnl6/iz5Kt3wED09PS0NOknITMDnG5gZmZuJRCIrqzo6GWXpLPI09dWAno1EMhc38PQSGZkVK1ds8N24cdeW3+hKdOL+k/onOvTo5urmsWcnUePmgKYOpE7L1FfklZWhfGfQTl10CRTbw42YkaGdnR/c/ZqhMQiJGaMQzD+yVVNKGriZj1LYe+CIkiJ7IRX2KR5RM7ZINzczNjG2pM1Mra0v9qGeg3oOVxlZ4puN6cO8JWBeuXL1atmNG3du3aKwd+vWLVvk5eFujtrB2dnF0/0ghIbSuxS09f5AN51xWpGXl0PXIxZlsP0qXwTTRZSsg3bjNpByoA3FuErIeYPM8SNb6oXIMlRcZEbKmhxWVNi7axf+JOK337Zs3at45LSFhfG5M2fOmZw7f6Hh/OqBP8HWGItzQTuHIc9Bfyhh/nmj/N6thy+cO3547+bftuz4c9s2GISoHZ08XfzVmT0gdYpAYJ6aAXsgRWdkFmekwByhtIEpm1yxPRG8HR72C02VcPlCztDM0fD0l8wxV2aTioKCAr2IDBmx+bdNv21VOKxvYnLm99/PnTv/++dNS6fOnTWPkvXsefD3nNmMmEMmZuh8MiNV7+Bxhc1bdtL2RFTP0V47uri4xx/koBXCBHyz1CwlBV5pDm2kmJYcRhc/0SB8KtnHAdB3uZ3b2Chc8yXbcdA/LeW6/59khm2o2q+srHpMVfUoOkhovnUzi982b917+DiYz5ma/t4nN2AW5TuyB0bhkqWMeCXtVsCYNyuczKp4Gbdjt9LWrVsh9Z+UrTGXcXRxcg8I5BLIrmMpOoKMzMOKvAJhOrJdcmFoCISOATXtsOkKQ9OWj2huUayuX7t6be3w5RI/czovQTM6H0VFRmbyuvfKun8gyaUmJ/OPKinCKBz1li2bN2/dqnicNvU4d7xvvZQM1fJZcxeQr74Qr/3ll41yW7bsVWp5mxD96O7uI3u3bN1JriZqewdnVycn/5h+6DSB2WtjBUUe2iS6YBWODgqmURjl6erp5QJo7zsOPg/gD7jj6rWfJ3Jj8Md+aFpXQmu3VGbWasVibRCnnjoAe/y2SRLwNRd7ofbJc+d+P963TloGxBgFX4gh8i8bN8rL4+kpbpHvTYr18r2jfHjrVnn4g2WQmw7OPm7O7gE0xBUU9qokm5lXHiZobk/hUGTZ4MeRmBLS5deurkh3d7wf0hSLzQmnccw/cENwMeyMzLsAmsmMletVy0hVOayw9bdNEJeoYQtFJaUTXJw8TkFbktjIDpSRaNwvMhHvZON362G5XVXR0V5uSgpbd238889/QmoainT2gsfBnehAFBT36meZZ5grAFqYmop0RzPZUPVDsHSkBzHThpUOkmnh9WtcO0otB0GT0GjrkLeAMHjdZ3Pzowp7927ZDG3JxwqHTxjT9fVGxsZnzpicOXPmJMXx349/3Lvy+7/bYqP8ToW9m9lr8tthuQ3Kr6K9Dilu3Su/8c9tVM7J1d6uru7+O3ceQGFU3GtYnP4aQh/mCaEzujtkPPWDj2NoB1bUQjearQDawR4d+o3ra7jWjvIzd2ALZqay8pPM9NWH048cVqAMu3crMt3hE2eNjY2MBNo6f+jp8Y2MDM+eOXnixHG2+8vxPrkvyOs5W4AW/y103rpl7671GzSexR7eC6G3/cnmutduoJg7uXjskd8PpRX3KViUlOiDGdDpGIahISm6ysrKgTGRlDsA7ezDtlu96+Bw+/otzAn/5ufFtNDBKstkKbn3+xSJee/evUhxxiZnzhoa6Ghp0AbK/v4aGnpGhvr65I3fTc9hMG6QIeJ1GwAsj7z422Z6njAEvUgK+zbtUydz7KBt1tA5XeFGorPLzp0HITQkLiu1UEQc5mWkpycjSWsqc9CRntG0M69EaXRLN+//Ir2M2flHSZ+0ZAmVlKUy3w9eIitnBua9FApHDI0NDQwNjQQafi6OaJHZ9nOH3BOz4JKTZ34/Z0qDccPqtf1Dj6Vz5BdFpeNKe0nrrXtpsO3aSbvIbfunxB/4n+yU38n1TftT0vahIMDTGWxrb2I+oM72QYj2xDBkCQ/QYJabtnAhl5/754WYxsrITJFauU6+9z3LcIRsZKB/mm/E19Pyc7ljf51tsXdtx277jRt3uLxta7EyNbWyKtDYLS8H4k2ci0EM8C0KCkonjitsocS+Zcuunfs2brzBTWMk0LvBjKZ6366dyuX7dxGzAi8NM8Y0gbLyEUDHU/Lw9/Kkcci2gLl7+6H8qmk/sLTxI5ef0U8ulZk7eLzsBoW+9ywrE/KZM/pqpw0FfK0AD0f769R5Y5yhx+Ratx27D2qEpRxCMyQHZMqH+G/2bt5EDtmquFdBScXE4ogiaupOxC87Hl7h5l6Uqu13y8vvoVYPSS/0AGOGPYpo2/dj0JmUpiNL0dwUnO0d6+DgJDt88Q9fyiCY0eJMlpZZJ5fRm6x0eD8xKyjpG5w6ZcDn/6FHyDep8Zbl8QZNW7Vm7c8bWeMmCdhiM8vkv+3di/G0l6gxEhUM3x9Bl68emPDy5cvdG33v3fpTMh24dnOHPAm9By3Tlv2MGVNdcx5tSUKD8MCB/WQPf3+yB/kD1A/sn62TXsxkRixhyEsGS69e/9v7KuX9Bw5jQCvsUlQxOHbMwEgQphfIkNF3r53GW74KFXTaso07vux+tPGXXUoKZAlAb1HYoqB0/Lji5k2btiqZ83d9sxXS7jjv+/eucUsKV67Rf87NunbuZAVmn8JhgYCXVpRSeOzIEbhjv0ZMrL+/v7uni6urE7na507cBujcLzMdy58uLSMrZ9pHyJTvMXAO8LW1+XxBWGign9MdUnn7z8t5C1chlq9atmY7swNCfufGjah7h7dSM7UJ3ti6V+n4EaVd+8IOyPdv1ES7Mq1d/4iOjlzZxqB3AJqbK+5iXTX+4H6BgM8rzigsVKHUcWB/ALdG6sl2THdy9nGukJvGzpJZvAjGwEx2tPTK9Zt6+4r4uoR8gKCVzA20+WZ6eiH+Ho43mZlX8aYtX76KxcRftiOzbSF1t8hv3Llp82aF43t/A/ThzTQUD5+urITIf9tVaq3shke3Qc2tlAF6Jwe9k+s+du3/g68jQPYoFBxhzFAa0P4MGthujhW7Vk4jY9A5HSTyNAy+91VamhE6SPb7jxDzETMDPPOQ0EB3yfhbwxsOZ3DMy1bBHUgJwP5ty0Z5JLgtv21VOrxZfp8icsXe46VGmxgyo5WVxJrV8r4O9+/dYFKDmpuW75RA79fT09HRhacL+fAGLL3/Me2zQwfGXDwA7eRpICvNzEzIkwetXCdX8T7poEZQqDKYlZX3YbQfEWgLQv4ICfbnnLFxDU9q+fLlK1Yw5uVrIDSUptgqv3EXqyabNx9W3HIc9fOIoYLcBglyP7As21dLdo+3w+17Vzip2dZgX5iVgzQ1NXV1kD0KtQkaJj0UTzuSeNL5na6eHk5V66TI0LDyjMFjIXJvlcahwKDAYOoDVJVpDIJZLyQ0yN/1Djlj+8/TeMsIecVKDplGIWEiG2+VQ8vM6gnmUypKikoqm/p98YVWshXYqmXr4tARX/+TQV//hnnfoeDH7PpxHmqLgQT6IKDpnSKAHRntXrVBWmbRjz/KyEyUWrJOTq+3ws8vIDgwUAtu3q95FKNw15E/dGDmAE+JM1bwFhIy2gtyxs8bd3xl/m3LHqWtyHSbgL9l54nj9Yf7ndxPvPJLrFixcMOj3bt37IBBMH/hNmGjNL3/cYAfoFX7oY8w6ANBgQFRdN6hv3+UX5XcqBmLFi1eNAgZTr6iwt89Jiog4HGgOmQ+oKeMWwXlMB29oAB3J5aZYeaJX5AXLv9543bKVpLZF1j3/i46vJnKys6dR616PvfJfTHyF2Lu9CLacm2FvP2OHTu2E/QOjhkyHwzk3qNCUxPQKcl8QBPzfvXgx4/9PegtLvwqdq4cu3jxNKnp6+SUq166u/tHR0cFPH6sjnqqHNLPLDHz1Ssb10pLS5BXrlq2fO3G7RsZMpOZy3lbFY6c2Ldzy85dyr1s97z1st+IzM3tZZawxvfHFdNkITRRbyNoxryfEQewfYNCUMZTU5nSgN4fHPCY3pcjxi/ATHbUYmkpiPy+KvaQO0pOdHTM44CDYFZlOmNqrBca2F+zl3Fm/oK8nXVxXLLjYgs1r3v27NduY9fW2n0+vu6LyGwxgtbm2ergElhSev0d+R32N7f98+qOHTvJHAe/vP2KpmZICFJeaoYylN5P1MokdUxMrF/vOt7ESbIb9lRVHDrE3hHFP8Y/IEgZnZZWiCpcvWtfSEhorEt/zpj2BXnZ2l+YMeRZpvjC/BuYd8nvpKuB6eQSG5vzfZv6RV4qCbZmDGh2Xp+c4+479lcxEol5D3sfFg2iBrOeHqCTk7VZxqPQCHzsHxDv3ruBRxmuwsvFPTqakKMCNPw00GPtDwnVPqAIpbWCJQNw+88TeVzKIGRkOTb+WNe5+euMce9eYm7/3NNeX19vbWVlXXeemxKslPnPQG82bfUetzu77bdvgz32HOLeRQbu0AjUCgkJA3RaslmYRGrEY3rvljdysut3Vb1yxazclb23CHX0h2gAa2io0ixin5+HhzMaUCazJGesWjFNgrxzyxYuafS3Hb/tQvsqLx/c+769IIfescPknKnVub71A4YNHEb70w3D/eDBwwYOHjxo+PBBtJvgRN5aLwzBa5SoHR2duHc0cXenfTP8AjR4qalmgj90JNBUFoMCHwfIH6x4dsgl+pmnF7sOKcY/NoAWp5TflOugdCru14h29Wat0c/ThjOZV6xaMVGS5XayZSYJ7g76ifzOnVu27pTf876lvb2+zgq99blz501NL37+r3tC9oe8925KfN4+bl7c0bKEhKTERDpd/Q2DTg45psQJjUZIIzjA75X/QXcPj7hXCUlsO6mkCPLxfr03KXyVI0pKijpJXg4sz63iLUM1IJUnSrIc+H7b2c+7Y/vGjUx8tttlb31TV1eXnS1t3n2RbTj8t11Ket+JhML0P3RU1SNoE84qWuilw6BPY9muSm8rK6oqaTuCtvb3vPRUc4EgTKDCmPcp49VXDo5HvoAlYl8BOCbG7+ABGnkHdNXVqQjt33cQbmYdqJR0f5excC2XmL/ou2MHeH9eu2bNKsyvkALk5QLbLft3OUXo/34G0y+ap2P+iEm7kqICC1qyO3BA/dBB1iY5ce9tw95HA3UtJCgoNDQk7A9eujlfkJys+8dRjloV9wcC4x/DxR5+6uxH+2jV8oCmrirXde/fwzUakJnczJhhZglzv77EuwaTALonbDn5KqGlKVtTOHmSWxBhcQbwQFbY2898QFtVPSjgIIN28ufeRgMo7D1LAoOCg0JCKOWlG/CTkwU6YUc4g+gpk0seBwT4+8WHHmSjbt+BI5q6mpqqjHnPHkmjId3fGy1b/vP27RuZurj/5Ssvi7Vrf16zFl3IoTRjpvFJySLO8eMnJNBKimwyj9i1S9FQYKCjqX6QBRTm3oziEL3hQEBgcLBWUCiDTi0y0+Ynp+rohBxlA/FAkDIzt7qG34s3QSFatMu/lqaqqqo661/37N59/epVShrLuNZoxcI1G2kreLLDN7ySjhPQP69as/2ec0AKmE+e1CfYE7TmxGH/fvKwwlZaruFm9Eoioaq2qjJDpjeXQrIIeIwb9mZfwcEktB5BpyWn8dVgED2dMN0DivsPKB7QVZZkEvVQdXVVfCqTMZRVcXsQzNwBI3Iz8tyK5RiAX3HXrCXg/vHPSb1m1fZrN100+MZn9BEc8RFGffIkibyFrWoTtqLaMWNDZXX8uUMHD9JbedE7B4H+MXuXFUgdFBSk1Q+dismHIOwPfMuMfSBEnXPKAVWMiQPKkgA0mHfswIRqDTefWgVzgHPNV9wvwD/3x9o10zZevX7HXcvozEmJxkeOcAY5TOtSFFs2M2QlTPos0pVJKA321mngPrjnIL2fGus7yNO6egw6NdU8LfmU/jF+Mr3hlCbL13paB/ZRB3XsKzKFhBk9KEsaK1atll0Lz65d+xWRi37eNaiRK365cs3eRcPAkJxxnH2dPHv2iOLer0urzBmHleiPlQqV6TRcDQ2o63cQicovMJD1SYQcqBEUogvoUJ55cqpZspGatooO0jWmMqqErRqkSkqrSIRm0zGMZ2Le/jOP1RMQ94v6d20Z+5o1y6dNXE55YzuYnfy09Zmbj584g0ynpLiVK+6bmcQK3GKG0hEVNWWhkbKq+uPHQbqP1ZEEDqgHsjeu09AIwOQDzFq6WmRqnrl5KrgF2mrHVNDSC/R0tdSBrRwiOALoIwwZU3ViRn262l+2V8muXfcfrF/knch4f9lOb9Zw7bq9k4bOKdpnmpLb8cN7v3YkEmIFRqx67Ngx1Sy+Om1vBeJ9lAs4ZwQCGBk6EDqT0CECnjAdSqem8rWPqagcVdXW0QvR1UARUVYPUT1A57OwOErWuE7WWI7uaNUaIP8HLeEunzZt2ap+Xu7YvL2ji7r2qTPnzpw9gWH3DbAkYTCRVdSOHVU9ihSVk04VDMT7lVW1CJ9Bk5tpEOpqkacFAl66sYWxuVmyQKB9VE3t6NEjyqosxWHgaQrMlQ4cPqB0gEETM7PGmjX/CbtsGkf7M+ywnXs7jGsEbH/HyV1D/V/6KpQm+nFpqZQJTMyK5Ao1NaisraOjrXxGierCfmhGyIClkhIQqBEYpKGlp6upF6IHbAHPwtjCAmILBHz+MTUVFRWmrKo27YWaXGmkprT/8AGMEeTnHWSNVSwJr2UZA5PXZcsWTlvI0f6yTUJLuByv06FDB5UPUIHeu1cy3Dg3KCpwRVtR6YS+4enTBgZGhganjh5Bz3tYkZBVKdNCZQ0gg52GoAa975gW+Vfvjz94JsbmsHVyMonNN1BTgSUwjpUOKB9V5ZfyBQI1OttJ+ZDjzau/TOPRBGUZt73zslWr6QnQer5E3CtXd0hwHZ1c0EQid+F/pcjFYcV/C9j4xBlDwzP40D+ixFbYENCH6pg6CR0A7AAN9l56cLkWpuF6LJKTeZbp5hbp6clmZmECgRk++NrEjb92eP+BEweUjqhBfjX1Q7tv/rJqlSQd/wJZt23vR72CRzu4YAsrqAZ4XbU0tY+p6dMrx515dJgL7nSe4yonTlDTpG9oePLEYQXJArcC2gWhEAVYFV+aWlpMYw18aJLMOhiEunw4Wu8PPZ4lkC0szM2TBcmELEDwzXQwIPmqfBFnFiWJPbZ/BZU4YceXoO6TZkZbtu7iFt0UCZDqCLLGWQowntBnVYX9T1XoAR3oZYkav35ERVtbVWSOIUXMmrq6DBvzWLKGpg79QA/genAEzwLzCGNjCzSoZiQ0rC2gJ6UnEGgKyqgksD9yYM9uyUo5Bwob7JZE/6kk6KT7D8OxVRlaV9oqycMSR3yVG0IcZk5nv3D4yAk1bXpZVCzPKmtrqmqqauhwxLT9LTFDeC1NSK2jC0A+TyyyNDE3Tzdmg5EcgmeiqysQ6PA1BS1GhoZnDU+pnVJjOW/3bjpBcffuO3cc97C3uztEjQ1XLY8i8Sgdlhz4pIUOLrnh9rffvqVn1IqSkcnS3QkVNX18qOkfBbTIGEprIg3Qe4Yii0FnXciso0lvEMm0NDMyE/AwXTCxMDc2ph0EBQJ428xIAGakcJ3UNiMjA4PTMPVpoj7UHwcPsWteMGDoyPJR5lsVNEOs8zyuRFASFftzhkRlztmc6EroRPQNqYNSUdFXOQHoYyrHjuakMmgd3PwL5Rmu0NAir9AXPKAbRhYw41kKLelN8dLTGTQsAnA8CNEFdDufb4AwPKVy4tQpNqjVub6P0qqamsExFCQV+rv6pw25Hu74cTYX4Rr8kye4BpRrRb9+4OkZnjY01FdhXR+EJq2PnVJT00ZxUSVZuf2nSV/4gqwBctDqQU18mvOEQqGFhaXQIh1qG8EdUN8MEzCBXrK2eRueHFEbnD6hpn9an2qAyjHcaP/rlMFpw9PsT7KhRZngJD5P0Lg7Lgn6B31Jw89o2Wd/0CNyxSl9fbVTBqcMDE6dOqV2rEAosYdkOErodXT0tIEk0OPrwAhGPEvLTEsLoSWmisYYkEbGxskwCkKQrJncbmRoZMDFadITf4AUOgVcfW6MEpchMgM7MKsvOaTMfUmI9en9LiTgJ06yl0Ofa6wBjWx66vQpCjX6VDuWI2Qyq39hRg6B4Ho6kFFXj29mxjczNzYjTwstSG0YBJ/GZmaYfLGCo2PebmzE58PXfEPcEPYJff0Tf9PqBEYqhTE+EIZ0TPnMSfYU2NOggHMMiZ1oT7MfGJ4Goz5QtU9BZDVIQkeaqJoXmHxRmrb6JnYdvo42ZQbKxkbGeO2NjHgikQVt6Cmkbg9ZxJwm52ZG5uYCc356O6Q3hPh05Bju/hfnCP3+V/3EaQmyhBvM3ENDVLqTZ86ewQN9wJ/G/WkICiownjp9+gypq2JApsCNNh/Q2traatra/2oxgae1MSlh3CgX1JGYIQvr4EbAh4VBbc4TiUUWZGoQozSasyqTbEYO0QG0kcFZY/ymoRFfAEBIDqLTZzCOThuePXMafwxgrHKcoS/jM1+C+8lZelZ4cBqfhoZqzGanISnxghjPgXaqxxPRPqZ97BiUbhEd09XBzyRJT0eHr60j4OtQEubDzZSk+UYCnqUIlmb+oLoIf6DOpCaj7zNH9jA3MzDCK29oxP66IXt/aAMDY+OzdHdK7V+nTnHF7iyhG7I4y/DpgPOp02w0AI9efRhCx0DbQN/AgKmqxlxMT4NeAANtFRha+7RavegYH//MP6atqa1NeYSvqW2ki9kg6gYXOkbGRjwr2tGVOYSgzY2MLWnXV2MjM2OD9HYLIyM8NDIyZliGBkbMDwIIbsAIITkdwT8LMsPTND5PqbGfM9jTNLROw7u4IcfikbYBaQuF1bhPiK2mfewoRFY5hn84dbReqMonn3DQfPo0MhLwjfDBiWws4DyNTG3CQVuYsxt6Q02walu0wxkoNsZmfKbmGUNjA9iFhMbtGZYzYJHTSNZs7J8i7tNqaihHlGFIS2QcFXoqAFXDEFQDNzBPUQutpoLkwVxxjEGrHUOebhEC9pjmMVVN/FBT24CRAtuIgwY1gyadmTvQOUFi1BmzdCFlD2MDgj6LLIhul3MBvepnMOLOGDPDErThKX2DUyqnDOhvAhL5EHd4DiCVJBskDTW1f1GOV6PfOQYoqk3HjlIcU2F3RzF1oYp1tCUL/w5mbWBTEoHkcARqHEMmdiOjdGNAo4yDG+xGNBjhB3Maj+bpfGEvvb2wCcvfZ0+D9wxe9TNnLSC1MRtrLBUY0Kuvxl7/U+QQKIpUoaL2L31UOrVTSMaAhqQ0MyL0o1/jGFqAoyrHVI/i9ig97aMtQrhCWxVCq6pqk0X4yCR8zhwC0pyymQnPVGRiIWTQJmRnS+pDjOAJ83SD9B4Tep9OQJqcMT7LJQNDY6KFpQ3IGOyTG1QkMfmW0hqeBV5rzPtUqNCTjCpkgGOsUTmqcvRvQfNDFRVVZWBCaSFEVqOHqqS2qiZlEh1tTmqBAXnFkOxhQlsscyZhXQglZnpKxnxhO+aP+DTiUpmxiQkNR0w3/kVJ6jQl39MoE/86xV52ojzGZnuSOxXJ66/GsXGs1ICyb/GlTFJzDzGvhYW1jxZkUXEhR4MbPtFUR/pAdTEAL24ESF9IYv8H4fnojK6MAtEAAAAASUVORK5CYII=",
}


# ============================ Problem melden (2.5.0) ============================
# Knopf "Problem melden" in den Einstellungen des Overlays: Beschreibung des
# Nutzers plus eine kleine Diagnose (Version, Kanal, Spielzustand, Riot-Pause,
# Fehler dieser Sitzung) und - nur wenn "Logs anhaengen" angehakt ist - das
# Ende des vry-Logs. Tokens/Passwoerter (_redact_log) und Windows-Benutzer-
# namen in Pfaden (_USER_PATH_RE) werden vorher entfernt. Ziel ist das
# admin-only Dashboard (rankyoinker.de, problem-reports.js). Hoechstens ein
# Bericht pro Minute; rankyoinker.de begrenzt zusaetzlich (3/h je Installation).
PROBLEM_REPORT_URL = "https://rankyoinker.de/api/problem-report"
PROBLEM_LOG_LINES = 400
PROBLEM_LOG_MAX = 16000
PROBLEM_MIN_GAP = 60
_problem = {"last": 0.0}
_problem_lock = threading.Lock()


def _scrub_log(text):
    return _USER_PATH_RE.sub(r"\1<user>", _redact_log(str(text)))


def problem_diagnostics(include_log):
    d = {"version": APP_VERSION, "session": _TELEMETRY_SESSION}
    try:
        cfg = _load_json(CONFIG_JSON_FILE) or {}
        d["channel"] = "dev" if str(cfg.get("updateChannel", "stable")).lower() == "dev" else "stable"
    except Exception:
        pass
    try:
        v = sys.getwindowsversion()
        d["os"] = "Windows %s.%s.%s" % (v.major, v.minor, v.build)
    except Exception:
        d["os"] = sys.platform
    for key, fn in (("activeGame", detect_active_game), ("vryRunning", vry_running)):
        try:
            d[key] = fn()
        except Exception:
            pass
    try:
        d["state"] = (game_state() or {}).get("state")
    except Exception:
        pass
    try:
        g = pd_gate_state()
        d["pdGate"] = {"paused": g["paused"], "seconds": g["seconds"]}
    except Exception:
        pass
    d["errors"] = _telemetry_snapshot()
    log = None
    if include_log:
        path = newest_log()
        if path:
            try:
                lines = _log_tail(path)[0][-PROBLEM_LOG_LINES:]
                log = _scrub_log("".join(lines))[-PROBLEM_LOG_MAX:]
            except OSError as e:
                log = "[Log nicht lesbar: %s]" % type(e).__name__
    return d, log


def problem_report_send(text, contact, include_log):
    text = str(text or "").strip()[:2000]
    contact = str(contact or "").strip()[:100]
    if not text and not include_log:
        return {"ok": False, "error": "empty"}
    with _problem_lock:
        if time.time() - _problem["last"] < PROBLEM_MIN_GAP:
            return {"ok": False, "error": "too_fast"}
        _problem["last"] = time.time()
    diag, log = problem_diagnostics(include_log)
    payload = {"clientId": _get_client_id(), "version": APP_VERSION, "lang": _heartbeat_lang(),
               "text": text, "contact": contact, "diag": diag}
    if log:
        payload["log"] = log
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    # Server nimmt hoechstens 40 KB - dann vorne am Log kuerzen (anteilig, Umlaute zaehlen doppelt)
    while len(body) > 38000 and payload.get("log"):
        keep = int(len(payload["log"]) * 38000 / len(body)) - 200
        payload["log"] = payload["log"][-keep:] if keep > 0 else None
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(PROBLEM_REPORT_URL, data=body, method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": "RankYoinker-ProblemReport"})
    try:
        with _urlopen_public(req, timeout=15) as resp:
            j = json.loads(resp.read().decode("utf-8") or "{}")
        record_feature("problemReport")
        return {"ok": bool(j.get("ok")), "id": j.get("id"), "error": j.get("error")}
    except urllib.error.HTTPError as e:
        with _problem_lock:
            _problem["last"] = 0.0     # abgelehnt -> gleich wieder erlauben
        try:
            err = json.loads(e.read().decode("utf-8") or "{}").get("error")
        except Exception:
            err = None
        return {"ok": False, "error": err or ("busy" if e.code == 429 else "http_%d" % e.code)}
    except Exception as e:
        with _problem_lock:
            _problem["last"] = 0.0
        return {"ok": False, "error": "offline", "detail": type(e).__name__}


# ============================ Live-Daten fuers Handy (2.5.3) ============================
# vry.exe schickt Spieler-Daten per WebSocket (Port 1100). Bis 2.5.2 lauschte der im
# ganzen Netz ohne Anmeldung - jede Webseite und jedes Geraet im WLAN konnte Daten und
# Ingame-Chat mitlesen. Seit 2.5.3 nur noch 127.0.0.1 mit Origin-Pruefung; vry.exe legt
# Version + letzten Heartbeat zusaetzlich in DATA_DIR/live.json ab (src/server.py), und
# das Handy holt sie hier ueber /api/live (gekoppelt, Long-Polling).
LIVE_FILE = os.path.join(DATA_DIR, "live.json")
LIVE_MAX_WAIT = 20.0
_live_running = {"at": 0.0, "v": False}


def _live_vry_running():
    now = time.time()
    if now - _live_running["at"] > 3.0:
        _live_running.update(at=now, v=vry_running())
    return _live_running["v"]


def live_state(since, wait):
    deadline = time.time() + max(0.0, min(float(wait or 0), LIVE_MAX_WAIT))
    while True:
        d = _load_json(LIVE_FILE) or {}
        seq = d.get("seq") if isinstance(d.get("seq"), int) else 0
        if seq != since or time.time() >= deadline:
            return {"ok": True, "seq": seq, "running": _live_vry_running(),
                    "version": d.get("version"), "heartbeat": d.get("heartbeat")}
        time.sleep(0.25)


# ============================ Bildspeicher (2.5.1) ============================
# Grosse Bilder (Kartenbilder, Agenten-Portraits, Champion-Splashs) holt das Overlay
# ueber /img?u=<Adresse> vom Dienst statt direkt vom CDN: gleiche Herkunft wie die
# Seite (kein CORS - live fehlten im Teilen-Banner Karte und Agent, weil
# media.valorant-api.com die Freigabe nur mit Origin und ohne "Vary: Origin" schickt),
# auf der Platte zwischengespeichert (schneller, offline, das Handy laedt uebers
# Heimnetz). Nur diese drei Server, nur https, nur echte PNG/JPEG/WEBP/GIF (Magic
# Bytes) - kein Umweg ins Internet, kein SVG (koennte Skript enthalten).
IMG_HOSTS = ("media.valorant-api.com", "cdn.communitydragon.org", "raw.communitydragon.org")
IMG_CACHE_DIR = os.path.join(DATA_DIR, "img-cache")
IMG_CACHE_MAX = 300 * 1024 * 1024
IMG_MAX_BYTES = 15 * 1024 * 1024
IMG_URL_MAX = 400
_img_sem = threading.Semaphore(6)
_img_trim = {"next": 0.0}
# CommunityDragon antwortet ohne Browser-User-Agent mit 403
_IMG_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


def _img_allowed(u):
    if not isinstance(u, str) or len(u) > IMG_URL_MAX:
        return False
    try:
        p = urllib.parse.urlsplit(u)
        port = p.port
    except ValueError:
        return False
    return (p.scheme == "https" and p.hostname in IMG_HOSTS and not p.username and not p.password
            and port in (None, 443) and not any(c in u for c in "\\\r\n\t "))


def _img_type(data):
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return None


class _ImgRedirect(urllib.request.HTTPRedirectHandler):
    """Weiterleitungen nur zu den erlaubten Servern (CDragon leitet um)."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _img_allowed(newurl):
            raise urllib.error.HTTPError(newurl, 403, "Weiterleitung nicht erlaubt", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _img_open(req, timeout):
    handlers = [_ImgRedirect()]
    try:
        return urllib.request.build_opener(*handlers).open(req, timeout=timeout)
    except urllib.error.URLError as e:
        if _CERTIFI_CTX and isinstance(e.reason, ssl.SSLError):
            return urllib.request.build_opener(urllib.request.HTTPSHandler(context=_CERTIFI_CTX),
                                               *handlers).open(req, timeout=timeout)
        raise


def _img_cache_trim():
    now = time.time()
    if now < _img_trim["next"]:
        return
    _img_trim["next"] = now + 60
    try:
        files = []
        for name in os.listdir(IMG_CACHE_DIR):
            path = os.path.join(IMG_CACHE_DIR, name)
            try:
                st = os.stat(path)
            except OSError:
                continue
            files.append((st.st_mtime, st.st_size, path))
        total = sum(f[1] for f in files)
        if total <= IMG_CACHE_MAX:
            return
        for mtime, size, path in sorted(files):          # am laengsten unbenutzt zuerst
            try:
                os.remove(path)
            except OSError:
                continue
            total -= size
            if total <= IMG_CACHE_MAX * 0.8:
                break
    except OSError:
        pass


def img_get(u):
    """(Bytes, Content-Type) fuer eine erlaubte Bildadresse - aus dem Speicher oder
    einmal vom CDN geholt. None, wenn nicht erlaubt oder nicht zu bekommen."""
    if not _img_allowed(u):
        return None
    key = hashlib.sha256(u.encode("utf-8")).hexdigest()
    path = os.path.join(IMG_CACHE_DIR, key)
    try:
        with open(path, "rb") as f:
            data = f.read()
        t = _img_type(data)
        if t:
            try:
                os.utime(path, None)                       # zuletzt benutzt (fuers Aufraeumen)
            except OSError:
                pass
            return data, t
    except OSError:
        pass

    def fetch():
        try:
            with _img_sem:
                req = urllib.request.Request(u, headers={"User-Agent": _IMG_UA, "Accept": "image/*"})
                with _img_open(req, 20) as r:
                    if r.status != 200 or not _img_allowed(r.geturl()):
                        return None
                    data = r.read(IMG_MAX_BYTES + 1)
            if len(data) > IMG_MAX_BYTES:
                return None
            t = _img_type(data)
            if not t:
                return None
            try:
                os.makedirs(IMG_CACHE_DIR, exist_ok=True)
                tmp = "%s.%d.tmp" % (path, threading.get_ident())
                with open(tmp, "wb") as f:
                    f.write(data)
                os.replace(tmp, path)
                _img_cache_trim()
            except OSError:
                pass                                       # Platte voll o. Ae.: trotzdem ausliefern
            return data, t
        except Exception:
            return None
    return _single_flight(("img", key), fetch)


# ============================ Teilen-Link (2.5.0-dev21) ============================
# "Teilen" in der Match-Analyse: Das Overlay schickt das gezeichnete Banner (PNG,
# 1600x900) hierher, der Dienst laedt es EINMAL pro Match auf rankyoinker.de hoch
# und merkt sich den Link (share-links.json) - ein zweites Teilen desselben
# Matches zeigt denselben Link ohne neuen Upload. Vorher fragt er, ob der Server
# erreichbar ist und Uploads gerade angenommen werden. Klappt etwas nicht, meldet
# er nur einen Fehlercode; das Overlay kopiert dann das Bild in die Zwischenablage.
# Der Server prueft und schreibt das PNG selbst neu (share-uploads.js) - hier
# nur eine Vorpruefung, damit nichts Unsinniges ueberhaupt rausgeht.
SHARE_STATUS_URL = "https://rankyoinker.de/api/share/status"
SHARE_UPLOAD_URL = "https://rankyoinker.de/api/share/upload"
SHARE_LINKS_FILE = os.path.join(DATA_DIR, "share-links.json")
SHARE_MAX_BYTES = 4 * 1024 * 1024
# Groesster erlaubter POST-Body ueberhaupt (vorher ungebremst: jede Laenge wurde
# erst komplett eingelesen, auch vor der Pruefung, ob der Absender darf)
POST_MAX_BYTES = SHARE_MAX_BYTES + 64 * 1024
SHARE_SIZE = (1600, 900)
SHARE_LINK_MAX_AGE = 29 * 24 * 3600          # Server loescht nach 30 Tagen
SHARE_LINKS_KEEP = 60
SHARE_LINK_RE = re.compile(r"^https://rankyoinker\.de/uploads/[A-Za-z0-9_-]{22}\.png$")
SHARE_MATCH_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_share_lock = threading.Lock()


def _share_png_ok(data):
    if not isinstance(data, (bytes, bytearray)) or not 64 <= len(data) <= SHARE_MAX_BYTES:
        return False
    if data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
        return False
    w, h = int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    return (w, h) == SHARE_SIZE


def _share_link_alive(url):
    """Gibt es das Bild noch? True/False, None = unklar (dann den Link trotzdem nehmen).
    Mit Zusatz in der Adresse, damit nicht der Cloudflare-Zwischenspeicher antwortet."""
    try:
        req = urllib.request.Request(url + "?check=%d" % int(time.time()), method="HEAD",
                                     headers={"User-Agent": "RankYoinker-Share/" + APP_VERSION})
        with _urlopen_public(req, timeout=4) as resp:
            return resp.status == 200
    except urllib.error.HTTPError as e:
        return False if e.code == 404 else None
    except Exception:
        return None


def share_upload(data, game, match_id):
    game = "lol" if game == "lol" else "val"
    match_id = str(match_id or "")
    if not SHARE_MATCH_RE.match(match_id) or not _share_png_ok(data):
        return {"ok": False, "error": "invalid"}
    key = "%s:%s" % (game, match_id)
    with _share_lock:                       # Doppelklick -> nicht zweimal hochladen
        links = _load_json(SHARE_LINKS_FILE) or {}
        hit = links.get(key)
        if isinstance(hit, dict) and SHARE_LINK_RE.match(str(hit.get("url") or "")) \
                and time.time() - float(hit.get("at") or 0) < SHARE_LINK_MAX_AGE:
            # im Dashboard geloescht -> nicht den toten Link zeigen, sondern neu hochladen
            if _share_link_alive(hit["url"]) is not False:
                return {"ok": True, "url": hit["url"], "again": True}
            links.pop(key, None)
        ua = {"User-Agent": "RankYoinker-Share/" + APP_VERSION}
        try:
            with _urlopen_public(urllib.request.Request(SHARE_STATUS_URL, headers=ua), timeout=4) as resp:
                st = json.loads(resp.read().decode("utf-8") or "{}")
        except Exception:
            return {"ok": False, "error": "offline"}
        if not st.get("ok") or not st.get("enabled"):
            return {"ok": False, "error": "disabled"}
        req = urllib.request.Request(SHARE_UPLOAD_URL, data=bytes(data), method="POST", headers=dict(ua, **{
            "Content-Type": "image/png", "X-RY-Client": _get_client_id(), "X-RY-Match": key,
            "X-RY-Version": APP_VERSION}))
        try:
            with _urlopen_public(req, timeout=20) as resp:
                j = json.loads(resp.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as e:
            try:
                err = json.loads(e.read().decode("utf-8") or "{}").get("error")
            except Exception:
                err = None
            return {"ok": False, "error": err or ("busy" if e.code == 429 else "http_%d" % e.code)}
        except Exception:
            return {"ok": False, "error": "offline"}
        url = str(j.get("url") or "")
        if not j.get("ok") or not SHARE_LINK_RE.match(url):
            return {"ok": False, "error": str(j.get("error") or "invalid")[:20]}
        links[key] = {"url": url, "at": time.time()}
        if len(links) > SHARE_LINKS_KEEP:
            newest = sorted(links.items(), key=lambda kv: -float((kv[1] or {}).get("at") or 0))
            links = dict(newest[:SHARE_LINKS_KEEP])
        _save_json(SHARE_LINKS_FILE, links)
    record_feature("shareLink")
    return {"ok": True, "url": url}


# ============================ Match-Analyse (2.5.0) ============================
# Nach dem Matchende (INGAME -> MENUS) holt der Dienst einmal die kompletten
# Match-Details (eine pd-Anfrage) und rechnet daraus die Auswertung, die das
# Overlay statt der Lobby zeigt, bis man sie wegklickt oder das naechste Match
# beginnt: ACS, ADR, KAST, HS%, First Kills/Deaths, Multikills, Clutches,
# Economy, Rundenverlauf (wie gewonnen, Kaufrunde), Seiten, Highlights und ein
# Rating relativ zur Lobby (1,00 = Durchschnitt), dazu der Vergleich mit dem
# eigenen Schnitt der letzten Matches. Liegt in DATA_DIR/match-report.json und
# uebersteht so auch einen Neustart. Riot stellt die Details oft erst nach
# einigen Sekunden bereit - darum mehrere Versuche.
MATCH_REPORT_FILE = os.path.join(DATA_DIR, "match-report.json")
REPORT_RETRY = 15.0
REPORT_TRIES = 12
_report = {"pending": None, "tries": 0, "next": 0.0, "data": None, "loaded": False, "busy": False}
_report_lock = threading.Lock()
_HALF_BY_QUEUE = {"swiftplay": 4, "spikerush": 3}


def _report_get():
    with _report_lock:
        if not _report["loaded"]:
            _report["loaded"] = True
            data = _load_json(MATCH_REPORT_FILE)
            if data.get("matchId"):
                _report["data"] = data
        return _report["data"]


def _report_current():
    """Gespeicherte Analyse - aber nur, wenn sie zum angemeldeten Konto gehoert
    (nach einem Kontowechsel zeigte die Lobby sonst das Match des anderen Kontos)."""
    data = _report_get()
    if data and data.get("puuid") and _account["puuid"] and data["puuid"] != _account["puuid"]:
        return None
    return data


def match_report_state():
    data = _report_current()
    return {"matchId": data.get("matchId") if data else None, "pending": bool(_report["pending"])}


def _report_supersede(match_id):
    """Ein neues Match beginnt: die alte Analyse verwerfen. Sie gilt nur bis zum
    naechsten Match - scheiterte dessen Analyse, stand sonst wieder die alte da."""
    if not match_id:
        return
    data = _report_get()
    with _report_lock:
        if _report["pending"] and _report["pending"] != match_id:
            _report["pending"] = None          # Analyse des alten Matches kam nicht mehr rechtzeitig
        if not data or data.get("matchId") == match_id:
            return
        _report["data"] = None
    for path in (MATCH_REPORT_FILE, MATCH_REPORT_FILE + ".tmp"):
        try:
            os.remove(path)
        except OSError:
            pass


def _report_schedule(match_id):
    with _report_lock:
        _report.update(pending=match_id, tries=0, next=time.time() + 5.0)


def _report_tick(now):
    with _report_lock:
        mid = _report["pending"]
        if not mid or _report["busy"] or now < _report["next"]:
            return
        _report["busy"] = True

    def run():
        ok = False
        try:
            data = _match_report_build(mid)
            if data:
                _save_json(MATCH_REPORT_FILE, data)
                with _report_lock:
                    _report.update(data=data, loaded=True)
                ok = True
                session_add(data)
                try:
                    _party_eval_run(mid)
                except Exception as e:
                    report_error("party-eval", e)
        except Exception as e:
            report_error("match-report", e)
        finally:
            with _report_lock:
                _report["busy"] = False
                if ok or _report["tries"] + 1 >= REPORT_TRIES:
                    if _report["pending"] == mid:
                        _report["pending"] = None
                else:
                    _report["tries"] += 1
                    _report["next"] = time.time() + REPORT_RETRY

    threading.Thread(target=run, daemon=True).start()


# ---- Session-Uebersicht (2.6.7) ----
# Nutzerwunsch: Bilanz der laufenden Session (Siege/Niederlagen, RR) in Overlay und Tray. Eine Session
# sind die eigenen Matches eines Kontos, zwischen denen hoechstens SESSION_GAP liegt. Die Daten fallen
# ohnehin an: Ergebnis aus der Match-Analyse, RR aus dem eigenen Verlauf (eine competitiveupdates-
# Abfrage nach einem Competitive-Match, dieselbe wie fuer die Ergebnis-Karte des Spiel-Overlays).
# Nur lokal in DATA_DIR/play-session.json. Route /api/playsession (/api/session ist der Riot-Login).
SESSION_FILE = os.path.join(DATA_DIR, "play-session.json")
SESSION_GAP = 3 * 3600
SESSION_MAX = 40
SESSION_RR_WINDOW = 600          # so lange nach Matchende wird das RR noch nachgetragen
_session = {"data": None}
_session_lock = threading.Lock()


def _session_data():
    if _session["data"] is None:
        root = _load_json(SESSION_FILE)
        _session["data"] = root.get("accounts") if isinstance(root.get("accounts"), dict) else {}
    return _session["data"]


def _session_save():
    try:
        _save_json(SESSION_FILE, {"v": 1, "accounts": _session["data"]})
    except Exception:
        pass


def _session_matches(puuid, now):
    """Matches der laufenden Session (aelteste zuerst) - leer, wenn sie abgelaufen ist."""
    rows = [m for m in (_session_data().get(puuid) or []) if isinstance(m, dict) and m.get("id")]
    if not rows or now - float(rows[-1].get("t") or 0) > SESSION_GAP:
        return []
    return rows


def session_add(report):
    """Eigenes Match (fertige Analyse) in die Session eintragen."""
    try:
        me, mid = report.get("puuid"), report.get("matchId")
        if not me or not mid or report.get("pov"):
            return
        now = time.time()
        row = next((p for p in report.get("players") or [] if p.get("me")), {})
        score = report.get("score") or {}
        entry = {"id": mid, "t": int(now), "s": report.get("startedAt"), "q": str(report.get("queue") or ""),
                 "r": {"win": "w", "loss": "l", "draw": "d"}.get(report.get("result"), "d"),
                 "ffa": bool(report.get("ffa")), "map": report.get("map"),
                 "sc": [score.get("ally"), score.get("enemy")], "place": score.get("place"),
                 "k": row.get("kills"), "d": row.get("deaths"), "a": row.get("assists"),
                 "agent": row.get("agent"), "rr": None, "tier": None}
        with _session_lock:
            rows = _session_matches(me, now)
            if any(m["id"] == mid for m in rows):
                return
            data = _session_data()
            data[me] = (rows + [entry])[-SESSION_MAX:]
            for pu in [k for k in data if k != me]:      # abgelaufene Sessions anderer Konten aufraeumen
                if not _session_matches(pu, now):
                    data.pop(pu, None)
            _session_save()
    except Exception as e:
        report_error("session", e)


def session_set_rr(mid, earned, tier, rr):
    me = _account.get("puuid")
    if not me or not isinstance(earned, int):
        return
    with _session_lock:
        for m in _session_data().get(me) or []:
            if m.get("id") == mid and m.get("rr") is None:
                m.update(rr=earned, tier=tier if isinstance(tier, int) else None,
                         rrNow=rr if isinstance(rr, int) else None)
                _session_save()
                break


def _session_brief():
    """Kurzform fuer /status (ohne Match-Liste)."""
    st = session_state()
    return {k: st[k] for k in ("n", "w", "l", "d", "rr", "streak")}


def session_state():
    """Fuer Overlay und Tray: Bilanz der laufenden Session des angemeldeten Kontos."""
    me, now = _account.get("puuid"), time.time()
    with _session_lock:
        rows = [dict(m) for m in _session_matches(me, now)] if me else []
    team = [m for m in rows if not m.get("ffa")]
    w = sum(1 for m in team if m.get("r") == "w")
    l = sum(1 for m in team if m.get("r") == "l")
    rr = [m["rr"] for m in rows if isinstance(m.get("rr"), int)]
    streak, kind = 0, None
    for m in reversed(team):
        if m.get("r") not in ("w", "l") or (kind and m["r"] != kind):
            break
        kind = m["r"]
        streak += 1
    return {"ok": True, "n": len(rows), "w": w, "l": l, "d": len(team) - w - l,
            "rr": sum(rr) if rr else None, "rrGames": len(rr),
            "streak": {"kind": kind, "n": streak} if streak >= 2 else None,
            "since": rows[0].get("s") or int(rows[0]["t"] * 1000) if rows else None,
            "matches": rows[::-1]}


def _session_tick(now):
    """RR des letzten Competitive-Matches nachtragen (Riot fuehrt es erst kurz nach dem Ende)."""
    me = _account.get("puuid")
    if not me or _game["state"] in ("PREGAME", "INGAME"):
        return
    with _session_lock:
        rows = _session_data().get(me) or []
        last = rows[-1] if rows else None
        want = (last and last.get("q") == "competitive" and last.get("rr") is None
                and now - float(last.get("t") or 0) < SESSION_RR_WINDOW)
        mid = last.get("id") if want else None
    if mid:
        data = _ovl_rr_get(mid)
        if data:
            session_set_rr(mid, data.get("earned"), data.get("tier"), data.get("rr"))


def _kill_time(k):
    t = k.get("roundTime")
    if t is None:
        t = k.get("timeSinceRoundStartMillis")
    return t if isinstance(t, (int, float)) else 0


_HOW = {"Elimination": "elim", "Eliminated": "elim", "Detonate": "bomb", "Bomb detonated": "bomb",
        "Defuse": "defuse", "Bomb defused": "defuse", "Surrendered": "surrender"}
_CEREMONY = {"CeremonyAce": "ace", "CeremonyTeamAce": "teamace", "CeremonyClutch": "clutch",
             "CeremonyFlawless": "flawless", "CeremonyThrifty": "thrifty", "CeremonyCloser": "closer"}


def _buy_type(avg_loadout, pistol):
    if pistol:
        return "pistol"
    if avg_loadout < 1600:
        return "eco"
    if avg_loadout < 3400:
        return "half"
    return "full"


def _report_tier_cached(puuid):
    """Ausserhalb von Competitive (Swiftplay, Unrated ...) steht in match-details
    competitiveTier 0 -> aktueller Rang aus dem MMR-Cache des Matches (keine Anfrage)."""
    with _cache_lock:
        hit = _mmr_cache.get(puuid)
    return ((hit[1] or {}).get("rank") or 0) if hit and isinstance(hit[1], dict) else 0


def _match_details_full(match_id):
    """Volle Match-Details (fuer die Analyse); legt nebenbei die Kurzfassung in den Cache."""
    status, j = riot_get("pd", "/match-details/v1/matches/" + match_id)
    if status != 200 or not isinstance(j, dict) or not j.get("players"):
        return None
    with _cache_lock:
        _cache_put(_match_cache, match_id, _digest_match(j), MATCH_CACHE_MAX)
        _digest_disk["dirty"] = True
    return j


def _match_report_build(match_id, pov=None, details=None):
    """pov (seit 2.6.2): Match eines Mitspielers, in dem man selbst nicht war -> Analyse aus dessen
    Sicht ("me" = pov, report["pov"] gesetzt). Ist das eigene Konto im Match, gilt immer die eigene Sicht."""
    j = details or _match_details_full(match_id)
    if not j:
        return None
    me = get_auth()["puuid"]
    info = j.get("matchInfo") or {}
    queue = str(info.get("queueID") or info.get("queueId") or "").lower()
    players = [p for p in (j.get("players") or []) if p.get("subject") and p.get("teamId") not in (None, "Neutral")]
    team_of = {p["subject"]: p.get("teamId") for p in players}
    if me not in team_of and pov and pov in team_of:
        me = pov
    else:
        pov = None
    my_team = team_of.get(me)
    if not my_team:
        return None
    rounds = j.get("roundResults") or []
    team_ids = sorted({t for t in team_of.values() if t})
    enemy_team = next((t for t in team_ids if t != my_team), None)
    ffa = not rounds or len(team_ids) > 2

    st = {p["subject"]: {"k": 0, "d": 0, "a": 0, "dmg": 0, "hs": 0, "body": 0, "leg": 0, "kast": 0, "rounds": 0,
                         "fk": 0, "fd": 0, "mk3": 0, "mk4": 0, "ace": 0, "clutches": [], "spent": 0, "loadout": 0,
                         "plants": 0, "defuses": 0} for p in players}
    half = _HALF_BY_QUEUE.get(queue, 12)
    first_atk = None
    for rnd in rounds[:half]:
        planter = rnd.get("bombPlanter")
        if planter in team_of:
            first_atk = team_of[planter]
            break
    if first_atk is None:
        first_atk = "Red" if "Red" in team_ids else (team_ids[0] if team_ids else None)
    other_atk = next((t for t in team_ids if t != first_atk), None)

    timeline, highlights = [], []
    side_won = {"atk": [0, 0], "def": [0, 0]}
    pistol = [0, 0]
    for i, rnd in enumerate(rounds):
        pstats = {ps.get("subject"): ps for ps in (rnd.get("playerStats") or []) if ps.get("subject") in st}
        kills = []
        for ps in pstats.values():
            for k in ps.get("kills") or []:
                kills.append(dict(k, killer=k.get("killer") or ps.get("subject")))
        kills.sort(key=_kill_time)
        alive = {t: {pu for pu in pstats if team_of.get(pu) == t} for t in team_ids}
        died, killed, assisted, traded = {}, collections.Counter(), set(), set()
        clutch = {}
        for k in kills:
            killer, victim, tk = k.get("killer"), k.get("victim"), _kill_time(k)
            if killer in st and team_of.get(killer) != team_of.get(victim):
                killed[killer] += 1
            for a in k.get("assistants") or []:
                assisted.add(a)
            if victim in st:
                died[victim] = (tk, killer)
                for t in alive.values():
                    t.discard(victim)
                for pu, (dt, dk) in list(died.items()):
                    if dk == victim and pu != victim and team_of.get(pu) == team_of.get(killer) and 0 <= tk - dt <= 5000:
                        traded.add(pu)
            for t in team_ids:
                mine = alive.get(t) or set()
                foes = sum(len(v) for tt, v in alive.items() if tt != t)
                if len(mine) == 1 and foes >= 1 and t not in clutch:
                    clutch[t] = (next(iter(mine)), foes)
        if kills:
            fk = kills[0]
            if fk.get("killer") in st:
                st[fk["killer"]]["fk"] += 1
            if fk.get("victim") in st:
                st[fk["victim"]]["fd"] += 1
        winner = rnd.get("winningTeam")
        for pu, ps in pstats.items():
            s = st[pu]
            s["rounds"] += 1
            for d in ps.get("damage") or []:
                if team_of.get(d.get("receiver")) == team_of.get(pu):
                    continue
                s["dmg"] += d.get("damage") or 0
                s["hs"] += d.get("headshots") or 0
                s["body"] += d.get("bodyshots") or 0
                s["leg"] += d.get("legshots") or 0
            eco = ps.get("economy") or {}
            s["spent"] += eco.get("spent") or 0
            s["loadout"] += eco.get("loadoutValue") or 0
            n = killed.get(pu, 0)
            if n >= 5:
                s["ace"] += 1
            elif n == 4:
                s["mk4"] += 1
            elif n == 3:
                s["mk3"] += 1
            if n or pu in assisted or pu not in died or pu in traded:
                s["kast"] += 1
        if rnd.get("bombPlanter") in st:
            st[rnd["bombPlanter"]]["plants"] += 1
        if rnd.get("bombDefuser") in st:
            st[rnd["bombDefuser"]]["defuses"] += 1
        if winner in clutch:
            pu, foes = clutch[winner]
            st[pu]["clutches"].append({"round": i + 1, "vs": foes})

        if ffa:
            continue
        if i < half:
            atk = first_atk
        elif i < 2 * half:
            atk = other_atk
        else:
            atk = first_atk if (i - 2 * half) % 2 == 0 else other_atk
        planter = rnd.get("bombPlanter")
        if planter in team_of:
            atk = team_of[planter]
        my_side = "atk" if atk == my_team else "def"

        def team_buy(t):
            vals = [((pstats[pu].get("economy") or {}).get("loadoutValue") or 0) for pu in pstats if team_of.get(pu) == t]
            return _buy_type(sum(vals) / len(vals) if vals else 0, i in (0, half))

        won = winner == my_team
        side_won[my_side][1] += 1
        if won:
            side_won[my_side][0] += 1
        if i in (0, half):
            pistol[1] += 1
            if won:
                pistol[0] += 1
        timeline.append({
            "n": i + 1,
            "win": "ally" if won else ("enemy" if winner else "none"),
            "how": _HOW.get(rnd.get("roundResultCode") or rnd.get("roundResult") or "", "time"),
            "ceremony": _CEREMONY.get(rnd.get("roundCeremony") or ""),
            "side": my_side,
            "myKills": killed.get(me, 0),
            "myDied": me in died,
            "buy": team_buy(my_team),
            "enemyBuy": team_buy(enemy_team),
            "plant": bool(rnd.get("bombPlanter")),
        })
        if won and killed.get(me, 0) >= 4:
            highlights.append({"type": "ace" if killed[me] >= 5 else "4k", "round": i + 1})
        if winner == my_team and clutch.get(my_team, (None,))[0] == me:
            highlights.append({"type": "clutch", "round": i + 1, "vs": clutch[my_team][1]})
        if won and (rnd.get("roundCeremony") == "CeremonyFlawless"):
            highlights.append({"type": "flawless", "round": i + 1})

    total_rounds = len(rounds)
    out_players = []
    for p in players:
        pu = p["subject"]
        s = st[pu]
        ps_ = p.get("stats") or {}
        rds = s["rounds"] or ps_.get("roundsPlayed") or 0
        k, d, a = ps_.get("kills") or 0, ps_.get("deaths") or 0, ps_.get("assists") or 0
        shots = s["hs"] + s["body"] + s["leg"]
        out_players.append({
            "puuid": pu, "name": ("%s#%s" % (p.get("gameName"), p.get("tagLine"))) if p.get("gameName") else None,
            "team": team_of[pu], "ally": team_of[pu] == my_team, "me": pu == me, "party": p.get("partyId"),
            "agent": p.get("characterId"), "tier": p.get("competitiveTier") or _report_tier_cached(pu),
            "level": p.get("accountLevel"),
            "kills": k, "deaths": d, "assists": a, "score": ps_.get("score") or 0, "rounds": rds,
            "acs": round((ps_.get("score") or 0) / rds, 1) if rds else None,
            "adr": round(s["dmg"] / rds, 1) if rds and not ffa else None,
            "kast": round(s["kast"] / rds * 100) if rds and not ffa else None,
            "hs": round(s["hs"] / shots * 100, 1) if shots else None,
            "kd": round(k / (d or 1), 2),
            "fk": s["fk"], "fd": s["fd"], "mk3": s["mk3"], "mk4": s["mk4"], "ace": s["ace"],
            "clutches": s["clutches"], "plants": s["plants"], "defuses": s["defuses"],
            "econ": round(s["dmg"] / (s["spent"] / 1000.0)) if s["spent"] else None,
            "avgLoadout": round(s["loadout"] / rds) if rds and not ffa else None,
        })

    # Riot liefert in match-details keine Namen mehr (gameName leer, live gesehen
    # 2026-10-15: alle 10 null) -> Namens-Cache, fuer den Rest EINE name-service-Anfrage
    missing = [x["puuid"] for x in out_players if not x["name"]]
    if missing:
        try:
            got = names_for(missing, retry_unknown=True)
        except Exception:
            got = {}
        for x in out_players:
            n = got.get(x["puuid"])
            if not x["name"] and n and not _name_hidden(n):
                x["name"] = n

    def avg(key):
        vals = [x[key] for x in out_players if x.get(key) is not None]
        return sum(vals) / len(vals) if vals else 0

    a_acs, a_adr, a_kast = avg("acs"), avg("adr"), avg("kast")
    kdr = {x["puuid"]: ((x["kills"] / x["rounds"] + 0.1) / (x["deaths"] / x["rounds"] + 0.1)) if x["rounds"] else 0
           for x in out_players}
    a_kdr = sum(kdr.values()) / len(kdr) if kdr else 0
    for x in out_players:
        parts = [(0.35, x["acs"], a_acs), (0.25, kdr[x["puuid"]], a_kdr)]
        if not ffa:
            parts += [(0.2, x["adr"], a_adr), (0.2, x["kast"], a_kast)]
        wsum = sum(w for w, v, m in parts if v is not None and m)
        x["rating"] = round(sum(w * v / m for w, v, m in parts if v is not None and m) / wsum, 2) if wsum else None
    ranked = sorted([x for x in out_players if x["rating"] is not None], key=lambda x: -x["rating"])
    if ranked:
        ranked[0]["mvp"] = "match"
        # Team-MVP = Bester des ANDEREN Teams; im Team des Match-MVP ist er das schon
        # (vorher bekam dort zusaetzlich der Zweitbeste "Team-MVP")
        for t in team_ids:
            best = next((x for x in ranked if x["team"] == t), None)
            if best and best is not ranked[0] and not ffa:
                best["mvp"] = "team"
    out_players.sort(key=lambda x: (not x["ally"], -(x["acs"] or 0)))

    teams = {t.get("teamId"): t for t in (j.get("teams") or [])}
    mine_t, enemy_t = teams.get(my_team) or {}, teams.get(enemy_team) or {}
    if ffa:
        my_row = next((x for x in out_players if x["me"]), {})
        place = 1 + sum(1 for x in out_players if (x["kills"] or 0) > (my_row.get("kills") or 0))
        result = "win" if place == 1 else "loss"
        score = {"ally": my_row.get("kills") or 0, "enemy": None, "place": place, "of": len(out_players)}
    else:
        result = "win" if mine_t.get("won") else ("loss" if enemy_t.get("won") else "draw")
        score = {"ally": mine_t.get("roundsWon") or 0, "enemy": enemy_t.get("roundsWon") or 0}

    me_row = next((x for x in out_players if x["me"]), None)
    if me_row:
        for c in me_row["clutches"]:
            if not any(h["type"] == "clutch" and h["round"] == c["round"] for h in highlights):
                highlights.append({"type": "clutch", "round": c["round"], "vs": c["vs"]})
        if me_row["fk"] >= 4:
            highlights.append({"type": "firstbloods", "n": me_row["fk"]})
        if me_row.get("mvp"):
            highlights.insert(0, {"type": "mvp", "kind": me_row["mvp"]})
    # Hoechstens 8: erst nach Gewicht auswaehlen, dann nach Runde ordnen. Live
    # (2026-10-15, 13:9) fiel sonst der eigene 4K aus Runde 21 hinter drei
    # Team-Flawless heraus.
    if len(highlights) > 8:
        weight = {"mvp": 0, "ace": 1, "clutch": 2, "4k": 3, "firstbloods": 4, "flawless": 5}
        highlights = sorted(highlights, key=lambda h: (weight.get(h["type"], 9), h.get("round") or 0))[:8]
    highlights.sort(key=lambda h: (h["type"] != "mvp", h.get("round") or 0))

    report = {
        "v": 1, "matchId": match_id, "puuid": me, "createdAt": int(time.time()),
        "map": info.get("mapId"), "queue": queue, "ffa": ffa,
        "startedAt": info.get("gameStartMillis"), "durationMs": info.get("gameLengthMillis"),
        "rounds": total_rounds, "result": result, "score": score,
        "players": out_players, "timeline": timeline, "highlights": highlights[:8],
        "sides": None if ffa else {"atk": side_won["atk"], "def": side_won["def"], "pistol": pistol},
        "myAvg": None, "pov": pov,
    }
    if pov:
        return report      # kein Schnitt fuer fremde Spieler - das kostete bis zu 10 Riot-Anfragen
    try:
        hist = player_stats(me, 10, season=False)
        rows = [r for r in (hist.get("matches") or []) if r.get("matchId") != match_id and r.get("rounds")]
        if len(rows) >= 3:
            n = len(rows)
            shots = sum((r.get("headshots") or 0) + (r.get("bodyshots") or 0) + (r.get("legshots") or 0) for r in rows)
            report["myAvg"] = {
                "games": n,
                "acs": round(sum(r.get("score") or 0 for r in rows) / sum(r["rounds"] for r in rows), 1),
                "adr": round(sum(r.get("damage") or 0 for r in rows) / sum(r["rounds"] for r in rows), 1),
                "kd": round(sum(r.get("kills") or 0 for r in rows) / (sum(r.get("deaths") or 0 for r in rows) or 1), 2),
                "hs": round(sum(r.get("headshots") or 0 for r in rows) / shots * 100, 1) if shots else None,
                "winrate": round(sum(1 for r in rows if r.get("won") is True) / n * 100),
            }
    except Exception:
        pass
    return report


# Ein einzelner tasklist-Aussetzer (z. B. beim Laden der Karte) setzte bis 2.5.7 sofort "offline":
# ein Instalock im Match bzw. mit offener Frage pausierte dann mit "VALORANT geschlossen".
# _follow_valorant und das Spiel-Overlay warten bei genau diesem Aussetzer schon ab.
GAME_GONE_GRACE = 5.0
_game_gone = {"at": 0.0}


def _game_watcher():
    while True:
        _game_wait()
        try:
            _pd_vry_blocks_tick()
        except Exception:
            pass
        try:
            _digests_save()
            now = time.time()
            if not game_ready():
                if not _game_gone["at"]:
                    _game_gone["at"] = now
                if _game["state"] != "offline" and now - _game_gone["at"] < GAME_GONE_GRACE:
                    continue        # erst nach ein paar Sekunden ohne VALORANT als geschlossen werten
                if _game["state"] != "offline":
                    _game.update({"state": "offline", "matchId": None, "since": now})
                _game["ts"] = now
                _sync["mismatch"] = 0.0
                _sync["match"] = None
                _stall.update({"path": None, "lines": -1, "since": 0.0})
                continue
            _game_gone["at"] = 0.0
            # Bewusst VOR der Riot-Abfrage: ein stumm hängendes vry.exe soll
            # auch dann wieder hochkommen, wenn gerade keine Token zu holen sind.
            _maybe_unstick(now)
            try:
                state, mid = _live_state()
            except Exception:
                continue        # Token/Region noch nicht da -> spaeter erneut
            if state != _game["state"] or mid != _game["matchId"]:
                if _game["state"] == "INGAME" and _game["matchId"] and state != "INGAME":
                    _report_schedule(_game["matchId"])     # Match vorbei -> Analyse holen
                    _stats_after_match(_game["matchId"], now)
                    _hist_after_match(_game["matchId"], now)
                    _mmr_after_match(_game["matchId"], now)
                _game.update({"state": state, "matchId": mid, "since": now})
                _game_hist.append((now, state))
            _game["ts"] = now
            _snapshot_tick(state, mid, now)
            if state in ("PREGAME", "INGAME"):
                _report_supersede(mid)
            _report_tick(now)
            _session_tick(now)
            # Begegnungen zählen, sobald der volle Kader steht (INGAME) —
            # unabhängig davon, ob die Seite gerade offen ist
            if state == "INGAME":
                record_encounter_now(mid)
                _notify_match_tracked_once("valorant", mid)
            if state in ("PREGAME", "INGAME"):
                _prefetch_match(state, mid)   # Karten-Daten holen, waehrend vry.exe noch laedt
            _maybe_resync(state, mid, now)
        except Exception:
            pass


# ============================ Kopplung (Handy im LAN) ============================
#
# Ablauf: Der PC erzeugt einen kurzlebigen Kopplungscode und zeigt ihn als
# QR-Code. Das Handy öffnet die Adresse mit ?p=<Code>, löst ihn damit ein und
# bekommt ein dauerhaftes Geräte-Token als Cookie. Der Code ist danach
# verbraucht — ein zweites Handy braucht einen neuen. Entkoppeln löscht das
# Token, das Gerät fliegt sofort raus.

PAIR_FILE = os.path.join(DATA_DIR, "vry_pair.json")
PAIR_COOKIE = "vry_dev"
PAIR_TTL = 300                  # QR-Code laeuft nach 5 Minuten ab
PAIR_MAX_AGE = 60 * 60 * 24 * 365
_pair_lock = threading.Lock()


def _pair_load():
    d = _load_json(PAIR_FILE)
    if not isinstance(d.get("devices"), list):
        d["devices"] = []
    return d


def _pair_save(d):
    _save_json(PAIR_FILE, d)


def _is_local(ip):
    """Kommt die Anfrage vom PC selbst?"""
    if ip.startswith("::ffff:"):
        ip = ip[7:]
    return ip == "::1" or ip.startswith("127.")


def _is_private(ip):
    """Grobe Pruefung auf private IPv4-Bereiche — VPN-Adressen fallen so raus."""
    parts = ip.split(".")
    if len(parts) != 4:
        return False
    try:
        a, b = int(parts[0]), int(parts[1])
    except ValueError:
        return False
    return a == 10 or (a == 172 and 16 <= b <= 31) or (a == 192 and b == 168)


def lan_ips():
    """Adressen, unter denen der PC im eigenen Netz erreichbar ist.
    Vorne steht die Adresse der Standardroute — die stimmt fast immer."""
    out = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("10.255.255.255", 1))   # kein echter Verkehr, nur Routenwahl
            out.append(s.getsockname()[0])
        finally:
            s.close()
    except Exception:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip not in out and _is_private(ip):
                out.append(ip)
    except Exception:
        pass
    return [ip for ip in out if not ip.startswith("127.")]


def _ua_name(ua):
    """Lesbarer Geraetename aus dem User-Agent — nur fuer die Anzeige."""
    ua = ua or ""
    if "iPhone" in ua:
        dev = "iPhone"
    elif "iPad" in ua:
        dev = "iPad"
    elif "Android" in ua:
        dev = "Android-Handy"
    elif "Macintosh" in ua:
        dev = "Mac"
    elif "Windows" in ua:
        dev = "Windows-PC"
    else:
        dev = "Gerät"
    for label, needle in (("Edge", "Edg/"), ("Chrome", "Chrome/"),
                          ("Firefox", "Firefox/"), ("Safari", "Safari/")):
        if needle in ua:
            return "%s · %s" % (dev, label)
    return dev


def pair_state():
    """Aktueller Stand fuer die Oberflaeche — ohne Tokens."""
    now = time.time()
    with _pair_lock:
        d = _pair_load()
        pend = d.get("pending")
        if pend and pend.get("exp", 0) <= now:
            d.pop("pending", None)
            _pair_save(d)
            pend = None
        devices = [{"id": x.get("id"), "name": x.get("name"), "ip": x.get("ip"),
                    "created": x.get("created"), "seen": x.get("seen")}
                   for x in d["devices"]]
    return {"ok": True, "devices": devices, "ips": lan_ips(), "port": PORT,
            "pending": bool(pend), "expires": (pend or {}).get("exp", 0),
            "url": (pend or {}).get("url", "")}


def pair_start(host=None):
    """Legt einen frischen Kopplungscode an. Ein alter verfaellt damit."""
    ips = lan_ips()
    if host and host not in ips:
        host = None
    host = host or (ips[0] if ips else "")
    if not host:
        return {"ok": False, "error": "Keine Netzwerkadresse gefunden — haengt der PC im WLAN/LAN?"}
    code = secrets.token_urlsafe(9)
    url = "http://%s:%d/?p=%s" % (host, PORT, code)
    with _pair_lock:
        d = _pair_load()
        d["pending"] = {"code": code, "exp": time.time() + PAIR_TTL, "url": url}
        _pair_save(d)
    out = pair_state()
    out["url"] = url
    return out


def pair_cancel():
    with _pair_lock:
        d = _pair_load()
        if d.pop("pending", None) is not None:
            _pair_save(d)
    return pair_state()


def pair_claim(code, ua, ip):
    """Loest den Code ein und liefert das Geraete-Token — oder None."""
    if not code:
        return None
    now = time.time()
    with _pair_lock:
        d = _pair_load()
        pend = d.get("pending")
        if not pend or pend.get("exp", 0) <= now:
            return None
        if not hmac.compare_digest(str(pend.get("code") or ""), str(code)):
            return None
        d.pop("pending", None)                      # Code ist verbraucht
        token = secrets.token_urlsafe(24)
        d["devices"].append({"id": secrets.token_urlsafe(6), "token": token,
                             "name": _ua_name(ua), "ip": ip,
                             "created": now, "seen": now})
        _pair_save(d)
    record_feature("phone_paired")
    return token


def pair_check(token, ip):
    """Prueft das Geraete-Token und schreibt den letzten Zugriff mit."""
    if not token:
        return False
    now = time.time()
    with _pair_lock:
        d = _pair_load()
        for dev in d["devices"]:
            if hmac.compare_digest(str(dev.get("token") or ""), str(token)):
                # Nicht bei jedem Abruf schreiben — die Seite pollt im Sekundentakt
                if now - (dev.get("seen") or 0) > 60 or dev.get("ip") != ip:
                    dev["seen"] = now
                    dev["ip"] = ip
                    _pair_save(d)
                return True
    return False


def pair_revoke(dev_id=None, all_devices=False):
    with _pair_lock:
        d = _pair_load()
        if all_devices:
            d["devices"] = []
        else:
            d["devices"] = [x for x in d["devices"] if x.get("id") != dev_id]
        d.pop("pending", None)
        _pair_save(d)
    return pair_state()


# ============================ League of Legends (LCU) ============================
# Eigener, komplett unabhängiger Zweig für League of Legends — nutzt NICHT die
# VALORANT-Tokens von oben. League hat kein Lockfile an fester Stelle (das
# Installationsverzeichnis kann überall liegen); Port und Token für die
# lokale "LCU"-API stehen stattdessen in der Kommandozeile von
# LeagueClientUx.exe (--app-port, --remoting-auth-token) — so machen es alle
# LCU-Tools, das ist der übliche Weg.
#
# Während eine Partie WIRKLICH läuft, kommen die Live-Daten (Gold, Items,
# KDA aller Spieler) nicht von der LCU, sondern von einer zweiten, komplett
# unauthentifizierten API auf Port 2999 ("Live Client Data API") — die gibt es
# nur, solange das Spiel selbst läuft.
#
# vry.exe (das externe Programm) kennt League gar nicht — alles hier ist
# reines Python gegen diese beiden lokalen APIs, ohne Riot-Entwickler-Key.

LOL_UX_PROC = "LeagueClientUx.exe"        # der Client (Lobby, Champ Select, ...)
LOL_GAME_PROC = "League of Legends.exe"   # das eigentliche Spiel (nur waehrend INGAME)


def lcu_client_present():
    return _image_running(LOL_UX_PROC)


def league_present():
    """Client ODER Spiel offen — fuer die Spiel-Erkennung reicht das."""
    return lcu_client_present() or _image_running(LOL_GAME_PROC)


class LcuError(Exception):
    pass


_lcu_lock = threading.Lock()
_lcu = {"ts": 0.0, "port": None, "headers": None, "failAt": 0.0}
# Client-Neustart aendert Port+Token: neuer Port -> Verbindungsfehler, neuer Token -> 401/403, beides
# sucht sofort neu (lcu_req). Darum reicht ein langer Takt - bis 2.5.7 alle 20 s PowerShell unter der
# Sperre, das hielt Auto-Annehmen/-Bannen/-Picken jedes Mal kurz an.
LCU_AUTH_TTL = 300.0
LCU_FAIL_TTL = 10.0     # nach einem Fehlschlag so lange nicht erneut suchen


def _lcu_detect():
    """Port + Token aus der Kommandozeile von LeagueClientUx.exe lesen."""
    ps = ("Get-CimInstance Win32_Process -Filter \"Name='%s'\" | "
          "Select-Object -First 1 -ExpandProperty CommandLine" % LOL_UX_PROC)
    try:
        out = _ps_text(ps, 10)
    except Exception:
        return None
    port_m = re.search(r"--app-port=(\d+)", out)
    token_m = re.search(r"--remoting-auth-token=([\w-]+)", out)
    if not (port_m and token_m):
        return None
    basic = base64.b64encode(("riot:" + token_m.group(1)).encode()).decode()
    return {"port": port_m.group(1),
            "headers": {"Authorization": "Basic " + basic,
                        "Content-Type": "application/json"}}


def lcu_auth(force=False):
    with _lcu_lock:
        now = time.time()
        if not force and _lcu["port"] and now - _lcu["ts"] < LCU_AUTH_TTL:
            return dict(_lcu)
        # Fehlschlag merken (bis 2.5.7 nicht): Ist nur das Spiel offen ("Client im Spiel schliessen")
        # oder der Client noch nicht bereit, startete jede LCU-Abfrage - Waechter, schneller Waechter,
        # jede /status-Abfrage der Seite - erneut PowerShell, nacheinander unter dieser Sperre
        if now - _lcu.get("failAt", 0.0) < LCU_FAIL_TTL:
            raise LcuError("League Client laeuft nicht (oder noch nicht bereit).")
        info = _lcu_detect() if lcu_client_present() else None
        if not info:
            _lcu["failAt"] = time.time()
            raise LcuError("League Client laeuft nicht (oder noch nicht bereit).")
        _lcu.update(info)
        _lcu["ts"] = time.time()
        _lcu["failAt"] = 0.0
        return dict(_lcu)


_LCU_ERR_PATH = os.path.join(DATA_DIR, "rankyoinker-lcu-error.txt")


def _note_lcu_error(url, exc):
    # lcu_req() turns every failure into the same generic LcuError for the UI;
    # keep the real cause on disk so a broken LCU connection is diagnosable.
    report_error("lcu", exc)
    try:
        with open(_LCU_ERR_PATH, "w", encoding="utf-8") as f:
            f.write("%s: %s -> %r\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), url, exc))
    except OSError:
        pass


def lcu_req(method, path, body=None, _retry=True):
    auth = lcu_auth()
    url = "https://127.0.0.1:%s%s" % (auth["port"], path)
    data = json.dumps(body) if body is not None else None
    try:
        status, j = _http(url, auth["headers"], method=method, body=data, local_unverified=True)
    except Exception as e:
        if _retry and isinstance(e, (ConnectionError, OSError)):
            # Client neu gestartet -> neuer Port: gleich neu suchen statt bis zu LCU_AUTH_TTL am toten
            # Port festzuhaengen (Token-Wechsel kommt als 401/403 unten)
            try:
                lcu_auth(force=True)
                return lcu_req(method, path, body, _retry=False)
            except LcuError:
                pass
        _note_lcu_error(url, e)
        raise LcuError("League Client nicht erreichbar.")
    if status in (401, 403) and _retry:
        lcu_auth(force=True)
        return lcu_req(method, path, body, _retry=False)
    return status, j


def lcu_get(path):
    return lcu_req("GET", path)


def lcu_post(path, body=None):
    return lcu_req("POST", path, body if body is not None else {})


def lcu_put(path, body=None):
    return lcu_req("PUT", path, body if body is not None else {})


def lcu_delete(path):
    return lcu_req("DELETE", path)


def lcu_patch(path, body=None):
    return lcu_req("PATCH", path, body if body is not None else {})


# ---- Spielzustand (Lobby/Queue/ReadyCheck/ChampSelect/Ingame) ----

LOL_PHASE_STATE = {
    "Lobby": "LOBBY", "Matchmaking": "QUEUE", "ReadyCheck": "READYCHECK",
    "ChampSelect": "CHAMPSELECT", "GameStart": "INGAME", "InProgress": "INGAME",
    "Reconnect": "INGAME", "WaitingForStats": "POSTGAME",
    "PreEndOfGame": "POSTGAME", "EndOfGame": "POSTGAME",
}


def lol_gamestate():
    """Echter League-Zustand, roh von der LCU-API — unabhaengig davon, ob die
    Seite gerade offen ist."""
    if not league_present():
        return {"ok": False, "phase": None, "state": "OFFLINE"}
    try:
        status, phase = lcu_get("/lol-gameflow/v1/gameflow-phase")
    except LcuError:
        return {"ok": False, "phase": None, "state": "OFFLINE"}
    if status != 200:
        return {"ok": False, "phase": None, "state": "OFFLINE"}
    phase = phase if isinstance(phase, str) else None
    return {"ok": True, "phase": phase,
            "state": LOL_PHASE_STATE.get(phase, "LOBBY" if phase else "NONE")}


# ---- Welches Spiel ist gerade "aktiv"? (für die automatische Umschaltung) ----
# Ein laufendes Match/Queue schlägt einen bloss geöffneten Client. Sind beide
# gleich weit (meistens: beide nur im Menü offen), bleibt die zuletzt gezeigte
# Ansicht stehen, statt bei jedem Tick hin- und herzuspringen — die Seite bietet
# daneben einen manuellen Umschalter für genau diesen Fall.

_active_game = {"game": None}


def _valorant_score():
    if not valorant_present():
        return 0
    return 3 if game_state().get("state") in ("INGAME", "PREGAME") else 1


def _league_score():
    if not league_present():
        return 0
    return 3 if lol_gamestate().get("state") in ("READYCHECK", "CHAMPSELECT", "INGAME", "QUEUE") else 1


def detect_active_game():
    """Welches Spiel AUTO zeigt. Seit 2.5.8 (Nutzerwunsch) hat VALORANT Vorrang: League nur, wenn
    es weiter ist (Queue/Champ Select/Spiel, Score 3) und VALORANT bloss offen (Score 1) oder zu.
    Beide offen oder beide im Match -> VALORANT. Bis 2.5.7 blieb ein Gleichstand unentschieden
    (game: None) und die Seite zeigte dann trotzdem die VALORANT-Ansicht mit grauem AUTO."""
    sv, sl = _valorant_score(), _league_score()
    if sv == 0 and sl == 0:
        _active_game["game"] = None
    else:
        _active_game["game"] = "league" if sl > sv else "valorant"
    return {"game": _active_game["game"],
            "valorantPresent": valorant_present(), "valorantScore": sv,
            "leaguePresent": league_present(), "leagueScore": sl}


# ---- Eigener Summoner ----

_lol_self = {"ts": 0.0, "data": None}
LOL_SELF_TTL = 30.0


def lol_current_summoner():
    now = time.time()
    if _lol_self["data"] and now - _lol_self["ts"] < LOL_SELF_TTL:
        return _lol_self["data"]
    status, j = lcu_get("/lol-summoner/v1/current-summoner")
    if status != 200 or not j:
        raise LcuError("Kein Summoner gefunden (Status %s)." % status)
    _lol_self["data"] = j
    _lol_self["ts"] = now
    return j


def lol_session():
    s = lol_current_summoner()
    return {"ok": True, "puuid": s.get("puuid"), "summonerId": s.get("summonerId"),
            "name": s.get("gameName") or s.get("displayName"),
            "tagLine": s.get("tagLine"), "level": s.get("summonerLevel"),
            "iconId": s.get("profileIconId")}


# ---- Rang ----

RANKED_QUEUES_SHOWN = ("RANKED_SOLO_5x5", "RANKED_FLEX_SR")


def lol_ranked(puuid):
    """Rang je Ranked-Warteschlange (Solo/Duo + Flex) fuer eine puuid — funktioniert
    auch fuer Mitspieler, nicht nur den eigenen Account."""
    try:
        status, j = lcu_get("/lol-ranked/v1/ranked-stats/%s" % puuid)
    except LcuError:
        return {}
    if status != 200 or not j:
        return {}
    out = {}
    for q in (j.get("queues") or []):
        qt = q.get("queueType")
        if qt not in RANKED_QUEUES_SHOWN:
            continue
        tier = q.get("tier") or ""
        # Peak der Vorsaison: die LCU liefert getrennt "höchster je erreichter
        # Rang" und "Rang beim Saisonende" — der höchste ist der eigentliche
        # Peak, fällt aber auf den Endstand zurück, falls er mal fehlt.
        prev_tier = q.get("previousSeasonHighestTier") or q.get("previousSeasonEndTier")
        prev_div = q.get("previousSeasonHighestDivision") or q.get("previousSeasonEndDivision")
        out[qt] = {
            "tier": tier or None, "division": q.get("division") or None,
            "lp": q.get("leaguePoints"), "wins": q.get("wins"), "losses": q.get("losses"),
            "provisional": bool(q.get("isProvisional")),
            "prevSeason": {"tier": prev_tier, "division": prev_div} if prev_tier else None,
        }
    return out


# ---- Warteschlangen-Namen (für die Queue-Auswahl) ----

_lol_queues = {"ts": 0.0, "map": {}, "list": []}


def _lol_queue_catalog():
    now = time.time()
    if now - _lol_queues["ts"] < 86400 and _lol_queues["list"]:
        return _lol_queues
    try:
        status, j = lcu_get("/lol-game-queues/v1/queues")
        if status == 200 and isinstance(j, list):
            items = [q for q in j
                     if q.get("id", -1) > 0 and q.get("gameMode") not in (None, "TUTORIAL")
                     and q.get("shortName")]
            _lol_queues["map"] = {q["id"]: q.get("shortName") or q.get("description") for q in items}
            _lol_queues["list"] = sorted(
                [{"id": q["id"], "name": q.get("shortName") or q.get("description")}
                 for q in items], key=lambda q: q["id"])
            _lol_queues["ts"] = now
    except Exception:
        pass
    return _lol_queues


def lol_queue_list():
    return {"ok": True, "queues": _lol_queue_catalog()["list"]}


# ---- Lobby / Party (Menü) ----

def lol_lobby():
    try:
        status, j = lcu_get("/lol-lobby/v2/lobby")
    except LcuError as e:
        return {"ok": False, "error": str(e)}
    if status != 200 or not j:
        return {"ok": False, "error": "Keine Lobby offen."}
    names = _lol_queue_catalog()["map"]
    cfg = j.get("gameConfig") or {}
    qid = cfg.get("queueId")
    raw_members = j.get("members") or []
    puuids = [m.get("puuid") for m in raw_members if m.get("puuid")]
    ranks = dict(zip(puuids, _pool.map(lol_ranked, puuids))) if puuids else {}
    last_champs = dict(zip(puuids, _pool.map(lol_last_champion, puuids))) if puuids else {}
    # Die Lobby liefert gameName/summonerName mittlerweile leer (Riot hat das
    # aus Datenschutzgründen entfernt) - genau wie in der Champion-Auswahl
    # muss der Name über die summonerId nachgeschlagen werden.
    resolved = _lol_resolve_names([m.get("summonerId") for m in raw_members])
    members = []
    for m in raw_members:
        r = ranks.get(m.get("puuid")) or {}
        info = resolved.get(m.get("summonerId")) or {}
        members.append({
            "puuid": m.get("puuid"), "summonerId": m.get("summonerId"),
            "name": info.get("name") or m.get("gameName") or m.get("summonerName") or "—",
            "tagLine": info.get("tagLine") or m.get("tagLine"),
            "leader": bool(m.get("isLeader")), "ready": bool(m.get("ready")),
            "position": m.get("firstPositionPreference") or None,
            "positionSecondary": m.get("secondPositionPreference") or None,
            "rankSolo": r.get("RANKED_SOLO_5x5"), "rankFlex": r.get("RANKED_FLEX_SR"),
            "lastChampionId": last_champs.get(m.get("puuid")),
        })
    return {"ok": True, "queueId": qid, "queueName": names.get(qid),
            "canStart": bool(j.get("canStartActivity", True)), "members": members}


_lol_queue_clock = {"start": None}


def _lol_queue_elapsed(searching, lcu_secs):
    """Sekunden in der Warteschlange. Der Dienst führt eine eigene Uhr (Start
    einmal gemerkt) und gleicht sie nur bei mehr als 2 s Abweichung an die LCU
    an - z. B. wenn das Overlay erst mitten in der Suche aufging oder eine neue
    Suche begann. Fehlt die Angabe der LCU, zählt die eigene Uhr ab dem ersten Sehen."""
    now = time.monotonic()
    if not searching:
        _lol_queue_clock["start"] = None
        return None
    cand = now - lcu_secs if _is_num(lcu_secs) and lcu_secs >= 0 else None
    start = _lol_queue_clock["start"]
    if start is None:
        start = cand if cand is not None else now
    elif cand is not None and abs(cand - start) > 2:
        start = cand
    _lol_queue_clock["start"] = start
    return round(max(0.0, now - start), 2)


def lol_search_state():
    try:
        status, j = lcu_get("/lol-lobby/v2/lobby/matchmaking/search-state")
    except LcuError:
        status, j = None, None
    if status != 200 or not j:
        _lol_queue_elapsed(False, None)
        return {"ok": True, "searching": False}
    searching = j.get("searchState") == "Searching"
    est, secs = j.get("estimatedQueueTime"), j.get("timeInQueue")
    if searching:
        # search-state nennt nur den Zustand; Wartezeit und Schätzung stehen in
        # /lol-matchmaking/v1/search. Bis 2.4.7 kam darum immer 0 an und die
        # Uhr im Overlay sprang bei jeder Abfrage auf 0:00 zurück.
        try:
            st2, mm = lcu_get("/lol-matchmaking/v1/search")
        except LcuError:
            st2, mm = None, None
        if st2 == 200 and isinstance(mm, dict):
            est = mm.get("estimatedQueueTime", est)
            secs = mm.get("timeInQueue", secs)
    return {"ok": True, "searching": searching,
            "estimatedSeconds": est if _is_num(est) and est > 0 else None,
            "timeInQueue": _lol_queue_elapsed(searching, secs),
            "readyCheck": j.get("lowPriorityData") is not None}


POSITIONS = ("TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY", "FILL", "UNSELECTED")


def lol_queue_action(action, payload=None):
    payload = payload or {}
    body = None
    try:
        if action == "setQueue":
            qid = payload.get("queueId")
            if not qid:
                return {"ok": False, "error": "Keine Queue angegeben."}
            status, body = lcu_post("/lol-lobby/v2/lobby", {"queueId": int(qid)})
        elif action == "roles":
            primary = payload.get("primary") if payload.get("primary") in POSITIONS else "UNSELECTED"
            secondary = payload.get("secondary") if payload.get("secondary") in POSITIONS else "UNSELECTED"
            status, body = lcu_put("/lol-lobby/v2/lobby/members/localMember/position-preferences",
                                {"firstPreference": primary, "secondPreference": secondary})
        elif action == "search":
            # Ranked-Warteschlangen (Solo/Duo, Flex) lehnen die Matchmaking-Suche
            # ab, wenn keine Positionspräferenz gesetzt ist. Die Lobby wird hier
            # per API angelegt (setQueue) statt über den Client-Dialog, der
            # normalerweise zur Rollenwahl zwingt - darum blieb das bisher auf
            # UNSELECTED/UNSELECTED stehen und die Suche schlug fehl. Das UI
            # schickt die vom Spieler gewählte(n) Lane(s) (Standard: FILL/FILL)
            # jetzt per "roles"-Aktion IMMER direkt vor dem Klick auf "Queue
            # starten" - hier also nichts mehr raten oder überschreiben.
            status, body = lcu_post("/lol-lobby/v2/lobby/matchmaking/search")
        elif action == "cancel":
            status, body = lcu_delete("/lol-lobby/v2/lobby/matchmaking/search")
        elif action == "leave":
            status, body = lcu_delete("/lol-lobby/v2/lobby")
        else:
            return {"ok": False, "error": "Unbekannte Aktion."}
    except LcuError as e:
        return {"ok": False, "error": str(e)}
    if status in (200, 201, 204):
        return {"ok": True}
    # Der League Client liefert bei Ablehnung meist eine JSON-Fehlermeldung
    # mit - die wurde bisher verworfen (nur der Status-Code landete in der
    # Antwort), darum sah jeder Fehler wie ein bedeutungsloses "Unbekannter
    # Fehler." aus statt den tatsächlichen Grund zu zeigen.
    msg = None
    if isinstance(body, dict):
        msg = body.get("message") or body.get("errorCode")
    return {"ok": False, "error": msg or ("League Client lehnte ab (Status %s)." % status)}


# ---- Ready-Check (automatisches Annehmen) ----
# Gleiches Prinzip wie der VALORANT-Instalock oben: Der Dienst tickt selbst im
# Hintergrund, damit ein gedrosselter/geschlossener Tab das Annehmen nicht
# verpasst. Anders als beim Instalock gibt es hier keinen Zielzustand zum
# Konfigurieren — nur ein Ein/Aus, das über Neustarts hinweg gilt.

LOL_FILE = os.path.join(DATA_DIR, "vry_lol.json")
_lol_cfg_lock = threading.Lock()
_lol_cfg = {"autoAccept": True, "autoBuild": True}


def _lol_cfg_restore():
    data = _load_json(LOL_FILE)
    with _lol_cfg_lock:
        _lol_cfg["autoAccept"] = bool(data.get("autoAccept", True))
        _lol_cfg["autoBuild"] = bool(data.get("autoBuild", True))


def _lol_cfg_save():
    with _lol_cfg_lock:
        _save_json(LOL_FILE, {"autoAccept": _lol_cfg["autoAccept"], "autoBuild": _lol_cfg["autoBuild"]})


def lol_set_auto_accept(on):
    with _lol_cfg_lock:
        _lol_cfg["autoAccept"] = bool(on)
    _lol_cfg_save()
    if on:
        record_feature("lol_auto_accept")
    return {"ok": True, "autoAccept": bool(on)}


def lol_ready_check():
    try:
        status, j = lcu_get("/lol-matchmaking/v1/ready-check")
    except LcuError:
        status, j = 0, None
    with _lol_cfg_lock:
        auto = _lol_cfg["autoAccept"]
    if status != 200 or not j:
        return {"ok": True, "state": "Invalid", "autoAccept": auto}
    return {"ok": True, "state": j.get("state"),
            "playerResponse": j.get("playerResponse"),
            "timer": j.get("timer"), "autoAccept": auto}


def lol_accept_ready_check():
    try:
        status, _ = lcu_post("/lol-matchmaking/v1/ready-check/accept")
    except LcuError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": status in (200, 204)}


LOL_WATCH_INTERVAL = 1.0
# Annehmen/Bannen/Picken laufen seit 2.5.0-dev17 in einem eigenen, schnellen Takt:
# Vorher teilten sie sich die Sekunden-Schleife mit den Auto-Builds, und deren
# Abfrage an rankyoinker.de (Matchup-Daten) hielt die ganze Schleife teils
# Sekunden auf - "Auto-Pick dauert lange" (Nutzer). Gefragt wird nur die Phase
# (ein kurzer LCU-Aufruf), Ready-Check und Champ-Select erst, wenn sie laufen.
LOL_FAST_INTERVAL = 0.35


def _lol_fast_watcher():
    while True:
        time.sleep(LOL_FAST_INTERVAL)
        try:
            if not league_present():
                time.sleep(1.0)
                continue
            status, phase = lcu_get("/lol-gameflow/v1/gameflow-phase")
            phase = phase if status == 200 and isinstance(phase, str) else ""
        except Exception:
            time.sleep(1.0)
            continue
        if phase == "ReadyCheck":
            try:
                with _lol_cfg_lock:
                    auto = _lol_cfg["autoAccept"]
                if auto:
                    status, rc = lcu_get("/lol-matchmaking/v1/ready-check")
                    if status == 200 and isinstance(rc, dict):
                        if rc.get("state") == "InProgress" and rc.get("playerResponse") == "None":
                            lcu_post("/lol-matchmaking/v1/ready-check/accept")
            except Exception:
                pass
        if phase == "ChampSelect" or _lol_auto.get("phase") is not None:
            try:
                _lol_auto_tick()
            except Exception as e:
                # Bewusst mitschreiben statt nur zu verschlucken: ein Absturz hier
                # sah bisher von aussen exakt so aus wie "tut einfach nichts" —
                # ohne Spur war das nur noch Raten.
                _lol_auto["lastCrash"] = {"error": "%s: %s" % (type(e).__name__, e), "at": time.time()}
                report_error("lol-auto", e)
        elif phase not in ("ReadyCheck", "Matchmaking"):
            time.sleep(0.65)          # Lobby/Spiel/kein Client: gemaechlicher fragen


def _lol_watcher():
    while True:
        time.sleep(LOL_WATCH_INTERVAL)
        try:
            if not league_present():
                continue
        except Exception:
            continue
        try:
            gs = lol_gamestate()
            _lol_report_track(gs.get("phase"))
            _lol_report_tick(time.time())
        except Exception as e:
            report_error("lol-match-report", e)
        try:
            _lol_autobuild_tick()
        except Exception as e:
            report_error("lol-autobuild", e)
        try:
            if lol_gamestate().get("state") == "INGAME":
                _lol_record_encounter_now()
        except Exception:
            pass


# ---- Champion-Auswahl (nur Anzeige, kein Auto-Pick) ----

def _lol_resolve_names(summoner_ids):
    """summonerId -> {puuid, name, tagLine} — die LCU kennt keinen Sammel-
    Endpunkt dafuer wie VALORANT ihn hat, darum eine Anfrage pro Spieler."""
    out = {}
    for sid in {s for s in summoner_ids if s}:
        try:
            status, j = lcu_get("/lol-summoner/v1/summoners/%s" % sid)
        except LcuError:
            continue
        if status == 200 and j:
            out[sid] = {"puuid": j.get("puuid"),
                        "name": j.get("gameName") or j.get("displayName"),
                        "tagLine": j.get("tagLine")}
    return out


def _lol_cs_summoners(j, cells):
    """{cellId: Platz-Objekt aus /lol-champ-select/v1/summoners/{slotId}} für
    die gewünschten cellIds.

    Der Pfad nimmt die PLATZNUMMER aus Sicht des Clients (0-4 = eigenes Team,
    danach die Gegner), nicht die cellId. Bis 2.4.7 wurde hier die cellId
    eingesetzt: Auf der roten Seite haben die Gegner die cellIds 0-4, also
    standen bei ihnen die Champions der eigenen Mitspieler - auch wenn sie noch
    gar nichts gewählt hatten (Nutzer-Meldung 2026-10-14). Das Objekt nennt
    seine cellId selbst; nur wenn sie fehlt, gilt die Reihenfolge myTeam, theirTeam."""
    if not cells:
        return {}
    mine = [c.get("cellId") for c in (j.get("myTeam") or [])]
    order = mine + [c.get("cellId") for c in (j.get("theirTeam") or [])]
    want = set(cells)
    found = {}

    def ask(slot):
        try:
            st, sm = lcu_get("/lol-champ-select/v1/summoners/%d" % slot)
        except LcuError:
            return None
        if st != 200 or not isinstance(sm, dict):
            return None
        cell = sm.get("cellId")
        if not isinstance(cell, int) or isinstance(cell, bool):
            cell = order[slot] if slot < len(order) else None
        team = sm.get("isOnPlayersTeam")
        if cell is None or (isinstance(team, bool) and team != (cell in mine)):
            return None                       # passt nicht zusammen - lieber nichts
        return cell, sm

    # Erst die erwarteten Plätze; stimmt die Reihenfolge nicht, alle abfragen
    guessed = sorted(order.index(c) for c in want if c in order)
    for slot in guessed:
        r = ask(slot)
        if r and r[0] in want:
            found[r[0]] = r[1]
        if r and r[0] != order[slot]:
            break
    else:
        return found
    for slot in range(len(order)):
        r = ask(slot)
        if r and r[0] in want:
            found[r[0]] = r[1]
    return found


def _lol_cs_champions(j):
    """{cellId: (championId, nur_gehovert)} für alle Plätze im Champ Select.

    Riots neuere Champ-Select-Version füllt myTeam/theirTeam[].championId nicht
    in jedem Modus zuverlässig (Nutzer-Meldung 2026-10-12: weder eigene noch
    gegnerische Picks sichtbar). Darum mehrere Quellen, erste mit Wert gewinnt:
      1. championId des Platzes,
      2. die Pick-Aktionen (gelockt bzw. gerade gehovert),
      3. /lol-champ-select/v1/summoners/{slotId} - daraus liest die
         Client-Oberfläche selbst (nur für Plätze ohne Treffer, kostet je
         Platz eine LCU-Anfrage; Platz != cellId, siehe _lol_cs_summoners),
      4. championPickIntent (Hover in Planungsphase/fremden Zügen)."""
    out = {}
    cells = (j.get("myTeam") or []) + (j.get("theirTeam") or [])
    picks = {}
    for group in (j.get("actions") or []):
        for a in (group if isinstance(group, list) else [group]):
            if not isinstance(a, dict) or a.get("type") != "pick" or not a.get("championId"):
                continue
            prev = picks.get(a.get("actorCellId"))
            # Gelockte Picks schlagen reine Hover; sonst gewinnt die spätere Aktion
            if not prev or a.get("completed") or prev[1]:
                picks[a.get("actorCellId")] = (a["championId"], not a.get("completed"))
    for c in cells:
        cid = c.get("cellId")
        if c.get("championId"):
            out[cid] = (c["championId"], bool(picks.get(cid) and picks[cid][1]))
        elif cid in picks:
            out[cid] = picks[cid]
    missing = [c for c in cells if c.get("cellId") is not None and c.get("cellId") not in out]
    for cell, sm in _lol_cs_summoners(j, [c.get("cellId") for c in missing]).items():
        if sm.get("championId"):
            out[cell] = (sm["championId"], not sm.get("isDonePicking", True) or bool(sm.get("isPickIntenting")))
    for c in missing:
        if c.get("cellId") not in out and c.get("championPickIntent"):
            out[c.get("cellId")] = (c["championPickIntent"], True)
    # Nichts gefunden, obwohl die Wahl schon durch ist -> Struktur (ohne
    # persönliche Daten) melden, damit der nächste Fall nachvollziehbar ist.
    phase = (j.get("timer") or {}).get("phase")
    if phase == "FINALIZATION" and cells and not out:
        keys = sorted((cells[0] or {}).keys())
        report_error("lol-champselect", "keine Champion-IDs: legacy=%s queue=%s actions=%s cellKeys=%s" % (
            j.get("isLegacyChampSelect"), j.get("queueId"), len(j.get("actions") or []), ",".join(keys)[:300]))
    return out


def lol_champ_select():
    try:
        status, j = lcu_get("/lol-champ-select/v1/session")
    except LcuError as e:
        return {"ok": False, "error": str(e)}
    if status != 200 or not j:
        return {"ok": False, "error": "Gerade keine Champion-Auswahl aktiv."}

    my_ids = [c.get("summonerId") for c in (j.get("myTeam") or []) if c.get("summonerId")]
    names = _lol_resolve_names(my_ids) if my_ids else {}
    # Neuere Champ-Select-Version: Name und puuid stehen direkt am Platz, die
    # summonerId kann 0 sein - dann diese Felder nehmen.
    for c in (j.get("myTeam") or []):
        sid = c.get("summonerId") or ("cell", c.get("cellId"))
        if not (names.get(sid) or {}).get("puuid") and (c.get("puuid") or c.get("gameName")):
            names[sid] = {"puuid": c.get("puuid") or None, "name": c.get("gameName") or None,
                          "tagLine": c.get("tagLine") or None}
    local_cell = j.get("localPlayerCellId")

    puuids = [info.get("puuid") for info in names.values() if info.get("puuid")]
    ranks = dict(zip(puuids, _pool.map(lol_ranked, puuids))) if puuids else {}
    champs = _lol_cs_champions(j)

    def cell(c, with_name):
        info = (names.get(c.get("summonerId") or ("cell", c.get("cellId"))) or {}) if with_name else {}
        r = ranks.get(info.get("puuid")) or {}
        return {
            "cellId": c.get("cellId"), "puuid": info.get("puuid"),
            "name": info.get("name") or ("—" if with_name else None),
            "tagLine": info.get("tagLine"),
            "championId": (champs.get(c.get("cellId")) or (None, False))[0],
            # True = nur gehovert/beabsichtigt, noch nicht gelockt
            "hovering": (champs.get(c.get("cellId")) or (None, False))[1],
            "pickIntent": c.get("championPickIntent") or None,
            # Grossschreiben: normale/Ranked-Queues liefern "TOP", Custom-Spiele
            # können es klein liefern ("top") — sonst griff weder die
            # Preset-Auswahl (Schlüssel sind gross) noch die Lane-Anzeige.
            "position": (c.get("assignedPosition") or "").upper() or None,
            "me": c.get("cellId") == local_cell,
            "rankSolo": r.get("RANKED_SOLO_5x5"), "rankFlex": r.get("RANKED_FLEX_SR"),
        }

    my_team = [cell(c, True) for c in (j.get("myTeam") or [])]
    # Das gegnerische Team ist nur in manchen Modi (z. B. ARAM) sichtbar —
    # dann fehlt summonerId und es bleibt beim Champion.
    their_team = [cell(c, False) for c in (j.get("theirTeam") or [])]

    # Die EIGENE, gerade laufende Aktion (Pick oder Ban) — nur dafür darf
    # überhaupt geklickt werden, alle anderen Aktionen sind fremde Spieler.
    my_action = None
    banned_ids = set()
    ally_cells = {c.get("cellId") for c in (j.get("myTeam") or [])}
    bans = {"ally": [], "enemy": []}
    for group in (j.get("actions") or []):
        for a in group:
            if (a.get("actorCellId") == local_cell and a.get("isInProgress")
                    and a.get("type") in ("pick", "ban")):
                my_action = {"id": a.get("id"), "type": a.get("type"),
                            "championId": a.get("championId") or None,
                            "completed": bool(a.get("completed"))}
            if a.get("type") == "ban":
                slot = _lol_ban_slot(a)
                if slot["state"] == "done":
                    banned_ids.add(slot["championId"])
                ally = a.get("isAllyAction")
                if not isinstance(ally, bool):
                    ally = a.get("actorCellId") in ally_cells
                bans["ally" if ally else "enemy"].append(slot)
    if not bans["ally"] and not bans["enemy"]:
        # Ältere/andere Modi: nur die fertigen Listen, keine Bann-Aktionen
        old = j.get("bans") or {}
        for side, key in (("ally", "myTeamBans"), ("enemy", "theirTeamBans")):
            for cid in (old.get(key) or []):
                slot = _lol_ban_slot({"championId": cid, "completed": True})
                if slot["state"] == "done":
                    banned_ids.add(slot["championId"])
                bans[side].append(slot)

    pickable, bannable = [], []
    try:
        st_p, jp = lcu_get("/lol-champ-select/v1/pickable-champion-ids")
        if st_p == 200 and isinstance(jp, list):
            pickable = jp
    except LcuError:
        pass
    try:
        st_b, jb = lcu_get("/lol-champ-select/v1/bannable-champion-ids")
        if st_b == 200 and isinstance(jb, list):
            bannable = jb
    except LcuError:
        pass

    # Mastery gibt es nur für die eigene Auswahl — die LCU verrieie die
    # Mastery-Werte anderer Spieler grundsätzlich nicht.
    me_cell = next((m for m in my_team if m["me"]), None)
    my_mastery = lol_champion_mastery(me_cell["championId"]) if me_cell else None

    timer = j.get("timer") or {}
    total = timer.get("totalTimeInPhase")
    return {"ok": True, "myTeam": my_team, "theirTeam": their_team,
            "myAction": my_action, "pickable": pickable, "bannable": bannable,
            "bannedChampionIds": sorted(banned_ids), "bans": bans,
            "myMastery": my_mastery,
            # Restzeit erst hier ausrechnen: Ränge und Mastery oben kosten Zeit
            "phase": timer.get("phase"), "timeLeft": _lol_cs_time_left(timer),
            # Länge des laufenden Zugs für den Ring (unplausibel lang -> weglassen)
            "timeTotal": total if _is_num(total) and 0 < total <= 180000 and not timer.get("isInfinite") else None}


def _is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _lol_ban_slot(a):
    """Ein Bann-Platz für die Anzeige. Ein abgeschlossener Bann ohne Champion
    (die LCU liefert dann -1 oder 0) heisst "nicht gebannt" - die -1 landete
    früher als Champion-ID in der Liste."""
    cid = a.get("championId")
    cid = cid if isinstance(cid, int) and not isinstance(cid, bool) and cid > 0 else None
    if a.get("completed"):
        return {"championId": cid, "state": "done" if cid else "none"}
    if a.get("isInProgress"):
        return {"championId": cid, "state": "active"}     # cid = Hover (beim Gegner verborgen)
    return {"championId": None, "state": "pending"}


_lol_cs_timer_seen = {"key": None, "at": 0.0}


def _lol_cs_time_left(timer):
    """Restzeit (ms) der laufenden Champ-Select-Phase, Stand JETZT.

    Die LCU schreibt "timer" nur neu, wenn sich die Session ändert (Hovern,
    Lock, neuer Zug). "adjustedTimeLeftInPhase" ist die Restzeit zum Zeitpunkt
    "internalNowInEpochMs", nicht zum Zeitpunkt der Anfrage - ohne Abzug sprang
    die Uhr im Overlay bei jedem Poll auf diesen alten Wert zurück, bis jemand
    etwas hoverte."""
    left = timer.get("adjustedTimeLeftInPhase")
    if timer.get("isInfinite") or not _is_num(left):
        return None
    snap = timer.get("internalNowInEpochMs")
    elapsed = None
    if _is_num(snap) and snap > 0:
        e = time.time() * 1000 - snap
        # Der League-Client läuft auf demselben PC, also dieselbe Uhr. Ein
        # völlig unplausibler Abstand heisst: andere Uhr - dann unten zählen.
        if -2000 <= e <= 15 * 60 * 1000:
            elapsed = max(0.0, e)
    if elapsed is None:
        key = (timer.get("phase"), snap, left)
        if _lol_cs_timer_seen["key"] != key:
            _lol_cs_timer_seen.update(key=key, at=time.monotonic())
        elapsed = (time.monotonic() - _lol_cs_timer_seen["at"]) * 1000
    return max(0, int(left - elapsed))


def lol_champ_action(action_id, champion_id, lock):
    """Hovern (lock=False) oder fest waehlen/bannen (lock=True) — ausschliesslich
    fuer die EIGENE, gerade laufende Aktion (actionId kommt von lol_champ_select).

    Bewusst "is None" statt "not action_id": die allererste Aktion einer
    Champ-Select-Sitzung hat oft die ID 0 (z. B. in kleinen Custom-Lobbys) —
    "not 0" ist in Python True, das hielt eine ganz normale Aktion faelschlich
    fuer "fehlt" und brach ab, ohne die LCU ueberhaupt zu fragen."""
    if action_id is None or not champion_id:
        return {"ok": False, "error": "Kein Champion ausgewaehlt."}
    champ_id = int(champion_id)
    path = "/lol-champ-select/v1/session/actions/%s" % action_id
    try:
        if lock:
            # Der übliche, direkte Weg: EIN PATCH mit championId UND
            # completed:true sperrt sofort, ohne Zeitfenster zwischen Hovern
            # und Sperren, in dem ein zweiter, separater Aufruf abgelehnt
            # werden könnte (das war der Bug: hoverte zuverlässig, sperrte
            # aber nie — der Spieler stand die ganze Auswahlzeit nur gehovert).
            status, _ = lcu_patch(path, {"championId": champ_id, "completed": True})
            if status in (200, 204):
                return {"ok": True, "status": status}
            # Ältere LCU-Versionen wollen stattdessen zwei getrennte Aufrufe:
            # erst hovern, dann über einen eigenen /complete-Aufruf sperren.
            status, _ = lcu_patch(path, {"championId": champ_id})
            if status not in (200, 204):
                return {"ok": False, "status": status, "error": "Riot lehnte ab (Status %s)." % status}
            status, _ = lcu_post(path + "/complete", {"championId": champ_id})
            if status not in (200, 204):
                return {"ok": False, "status": status, "error": "Sperren fehlgeschlagen (Status %s)." % status}
        else:
            status, _ = lcu_patch(path, {"championId": champ_id})
            if status not in (200, 204):
                return {"ok": False, "status": status, "error": "Riot lehnte ab (Status %s)." % status}
    except LcuError as e:
        return {"ok": False, "status": None, "error": str(e)}
    return {"ok": True, "status": status}


# ---- Presets: automatisches Bannen und Wählen nach Lane ----
# "Preset Ban" und "Preset Pick" - je ein Champion (plus Ausweich) je Lane,
# erkannt über assignedPosition - einmal eingestellt und dauerhaft
# gespeichert, wie "Automatisch annehmen" oben. Ausgelöst wird über denselben
# Wächter-Takt (_lol_watcher), damit auch hier ein Hintergrund-Tab nichts
# verpasst.

LOL_PRESETS_FILE = os.path.join(DATA_DIR, "vry_lol_presets.json")
LOL_LANES = ("TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY")
# Modi ohne Lane (Arena, ARAM, ...) liefern kein assignedPosition — dafür gibt
# es diesen zusätzlichen Slot als Ausweichlösung, siehe _lol_auto_tick().
LOL_PICK_SLOTS = LOL_LANES + ("OTHER",)
# Je Lane bis zu drei Champions in Priorität: Hauptpick + zwei Ausweichchampions,
# falls der Hauptpick gebannt oder von jemand anderem schon gewählt ist.
LOL_PICK_PRIORITIES = 3
_lol_presets_lock = threading.Lock()
_lol_presets = {
    "autoBan": False, "autoPick": False,
    # Je Lane bis zu drei Bann-Ziele in Priorität — genau wie bei Picks: Wird
    # der Hauptbann vorher schon vom Gegner-/Ally-Team gebannt (häufig bei
    # starken Champions), springt Auto-Bann sonst tatenlos ab. Siehe
    # _lol_auto_tick(). Gleiche Struktur wie "picks" (dieselbe Lane-basierte
    # Auswahl ergibt bei Bann genauso viel Sinn wie beim Pick, z.B. "gegen
    # Top will ich XY bannen, gegen Jungle etwas anderes").
    "ban": {},         # {"TOP": [{"id":..,"name":..}|None, ...bis zu 3 Eintraege], ...}
    "picks": {},       # {"TOP": [{"id":..,"name":..}|None, ...bis zu 3 Eintraege], ...}
}

# Kleine, zufällige Verzögerung vor dem Sperren, damit ein Preset nicht
# unmenschlich sofort feuert, sobald die eigene Aktion beginnt. Gehovert wird
# trotzdem sofort (siehe _lol_auto_tick) — nur das Sperren wartet. Bis dev16
# 2,0 s +/- 1,2 s ("Pick dauert lange"), seit dev17 0,4 bis 1 s.
LOL_AUTO_DELAY = 0.7
LOL_AUTO_JITTER = 0.3
# Ein Versuch je Takt des schnellen Watchers (~3x/Sekunde) statt einer Serie —
# ein einzelner abgelehnter Sperrversuch (z. B. weil die LCU kurz nach dem
# Hovern noch nicht so weit ist) darf nicht dauerhaft aufgeben. Erst nach
# LOL_AUTO_MAX_ATTEMPTS Versuchen ohne Erfolg wird's dem manuellen Klicken
# überlassen. Gezaehlt wird nur ausserhalb der Planungsphase - siehe
# _lol_auto_tick(): dort ist Sperren grundsaetzlich nicht moeglich, und
# frueher verbrannte eine lange Planungsphase das ganze Budget, bevor
# Sperren ueberhaupt erlaubt war.
LOL_AUTO_MAX_ATTEMPTS = 40       # ~14 s bei LOL_FAST_INTERVAL
LOL_AUTO_HISTORY_MAX = 20

_lol_auto = {"actionId": None, "hoveredChampionId": None, "fireAt": 0.0, "attempts": 0,
             "lastResult": None, "lastSkip": None,
             # Vorab-Pick (Absicht) auf der eigenen, noch NICHT laufenden Pick-Aktion
             "intentKey": None, "intentFailed": set(),
             "phase": None, "alert": None,
             "manualAction": None}          # Pick-Aktion, bei der der Spieler selbst gewaehlt hat
_lol_auto_history = collections.deque(maxlen=LOL_AUTO_HISTORY_MAX)
_lol_auto_history_lock = threading.Lock()


def _lol_auto_reset():
    _lol_auto.update({"actionId": None, "hoveredChampionId": None, "fireAt": 0.0, "attempts": 0})


def _lol_auto_session_reset():
    """Champion-Auswahl vorbei/nicht aktiv: auch Absicht, Phase und Hinweis vergessen."""
    _lol_auto_reset()
    _lol_auto.update({"intentKey": None, "intentFailed": set(), "phase": None, "alert": None,
                      "manualAction": None})


def _lol_auto_log(kind, action_type, action_id, champion_id, result, phase):
    """Jeder Hover/Absicht/Sperrversuch landet hier - lastResult allein zeigte
    nur den jeweils letzten Versuch, fruehere Fehlschlaege waren unsichtbar."""
    entry = {"at": time.time(), "kind": kind, "actionType": action_type, "actionId": action_id,
             "championId": champion_id, "ok": bool(result.get("ok")),
             "status": result.get("status"), "error": result.get("error"), "phase": phase}
    with _lol_auto_history_lock:
        _lol_auto_history.append(entry)


def _lol_priority_slots(entries):
    """Rohe Eintragsliste -> feste Liste mit LOL_PICK_PRIORITIES Plaetzen
    (fehlende/ungueltige Eintraege werden None)."""
    slots = [None] * LOL_PICK_PRIORITIES
    for i, e in enumerate((entries or [])[:LOL_PICK_PRIORITIES]):
        if isinstance(e, dict) and e.get("id"):
            slots[i] = {"id": e["id"], "name": e.get("name", "")}
    return slots


def _lol_priority_dict(raw):
    """Rohe {Lane: Eintragsliste}-Struktur -> bereinigtes Dict mit festen
    LOL_PICK_PRIORITIES-Plaetzen je Lane (wie bei picks). Laesst unbekannte
    Lanes und leere Eintraege weg."""
    src = raw if isinstance(raw, dict) else {}
    cleaned = {}
    for lane, entries in src.items():
        if lane not in LOL_PICK_SLOTS:
            continue
        # Aeltere Speicherstaende hatten nur einen Eintrag je Lane (ein
        # einzelnes {"id":..,"name":..} statt einer Prioritaetsliste) — der
        # wird als Slot 0 uebernommen, statt beim Laden zu verschwinden.
        if isinstance(entries, dict):
            entries = [entries]
        if not isinstance(entries, list):
            continue
        slots = _lol_priority_slots(entries)
        if any(slots):
            cleaned[lane] = slots
    return cleaned


def _lol_presets_restore():
    data = _load_json(LOL_PRESETS_FILE)
    if not isinstance(data, dict):
        return
    with _lol_presets_lock:
        _lol_presets["autoBan"] = bool(data.get("autoBan"))
        _lol_presets["autoPick"] = bool(data.get("autoPick"))
        ban = data.get("ban")
        if isinstance(ban, list):
            # Noch aelterer Speicherstand: EIN lane-uebergreifender Bann
            # (Prioritaetsliste ohne Lane-Aufteilung) statt je Lane. Wird auf
            # jede Lane uebernommen, statt beim Umstieg auf Per-Lane-Baenne
            # zu verschwinden - der Nutzer kann die Lanes danach frei
            # auseinanderziehen.
            slots = _lol_priority_slots(ban)
            _lol_presets["ban"] = {lane: list(slots) for lane in LOL_LANES} if any(slots) else {}
        else:
            _lol_presets["ban"] = _lol_priority_dict(ban)
        _lol_presets["picks"] = _lol_priority_dict(data.get("picks"))


def _lol_presets_save():
    with _lol_presets_lock:
        _save_json(LOL_PRESETS_FILE, dict(_lol_presets))


def lol_presets_state():
    with _lol_auto_history_lock:
        history = list(_lol_auto_history)
    with _lol_presets_lock:
        return {"ok": True, "autoBan": _lol_presets["autoBan"], "autoPick": _lol_presets["autoPick"],
                "ban": _lol_presets["ban"], "picks": _lol_presets["picks"],
                "lastAutoHover": _lol_auto.get("lastHover"),
                "lastAutoResult": _lol_auto.get("lastResult"),
                "lastAutoSkip": _lol_auto.get("lastSkip"),
                "lastAutoCrash": _lol_auto.get("lastCrash"),
                "autoHistory": history,
                "autoAlert": _lol_auto.get("alert")}


def lol_presets_set_ban(position, slot, champion_id, name):
    if position not in LOL_PICK_SLOTS:
        return {"ok": False, "error": "Unbekannte Lane."}
    try:
        slot = int(slot)
    except (TypeError, ValueError):
        slot = 0
    if slot not in range(LOL_PICK_PRIORITIES):
        return {"ok": False, "error": "Unbekannter Prio-Platz."}
    with _lol_presets_lock:
        entries = _lol_presets["ban"].setdefault(position, [None] * LOL_PICK_PRIORITIES)
        if champion_id:
            entries[slot] = {"id": int(champion_id), "name": name or ""}
        else:
            entries[slot] = None
        if not any(entries):
            _lol_presets["ban"].pop(position, None)
    _lol_presets_save()
    return lol_presets_state()


def lol_presets_set_pick(position, slot, champion_id, name):
    if position not in LOL_PICK_SLOTS:
        return {"ok": False, "error": "Unbekannte Lane."}
    try:
        slot = int(slot)
    except (TypeError, ValueError):
        slot = 0
    if slot not in range(LOL_PICK_PRIORITIES):
        return {"ok": False, "error": "Unbekannter Prio-Platz."}
    with _lol_presets_lock:
        entries = _lol_presets["picks"].setdefault(position, [None] * LOL_PICK_PRIORITIES)
        if champion_id:
            entries[slot] = {"id": int(champion_id), "name": name or ""}
        else:
            entries[slot] = None
        if not any(entries):
            _lol_presets["picks"].pop(position, None)
    _lol_presets_save()
    return lol_presets_state()


def lol_presets_set_auto(ban=None, pick=None):
    with _lol_presets_lock:
        if ban is not None:
            _lol_presets["autoBan"] = bool(ban)
        if pick is not None:
            _lol_presets["autoPick"] = bool(pick)
    _lol_presets_save()
    if ban:
        record_feature("lol_auto_ban")
    if pick:
        record_feature("lol_auto_pick")
    return lol_presets_state()


def _lol_priority_ids(slots):
    """Champion-IDs einer Prioritaetsliste (Hauptziel zuerst, dann die
    Ausweichchampions) — leere Slots werden uebersprungen."""
    return [s["id"] for s in (slots or []) if s and s.get("id")]


def _lol_auto_lane_candidates(entries_by_lane, lane):
    """Champion-IDs in Prioritaetsreihenfolge fuer eine Lane (Hauptziel zuerst,
    dann die Ausweichchampions) — leere Slots werden uebersprungen. Gilt
    gleichermassen fuer Baenne und Picks, beide sind {Lane: [...]} strukturiert.

    Faellt auf den lanelosen "OTHER"-Eintrag zurueck, wenn entweder die Lane
    noch gar nicht bekannt ist ODER fuer die (bekannte) Lane nichts hinterlegt
    wurde. Der erste Fall ist der Grund fuer den Bug "die ersten paar Sekunden
    von Champ-Select passiert nichts": assignedPosition steht erst fest,
    nachdem die kurze Rollentausch-Phase am Anfang durch ist - bis dahin war
    lane="" und ohne diesen Fallback blieb Auto-Ban/-Pick in der Zwischenzeit
    komplett stumm (kein Hover, kein Fehler, nichts), obwohl in dieser Zeit
    z.B. ein Team-Mitglied genau den eigenen Zielchampion wegbannen konnte."""
    primary = _lol_priority_ids(entries_by_lane.get(lane)) if lane else []
    return primary if primary else _lol_priority_ids(entries_by_lane.get("OTHER"))


def _lol_champ_select_for_auto():
    """Schlanke Variante von lol_champ_select() nur fuer _lol_auto_tick():
    die volle Funktion loest fuer JEDEN Mitspieler Namen auf (eine LCU-Anfrage
    pro Person, nacheinander) und holt zusaetzlich Raenge - Daten, die nur die
    UI-Kartenanzeige braucht, die Automatik selbst aber gar nicht. Dadurch war
    jeder einzelne Watcher-Takt spuerbar langsam (mehrere sequenzielle LCU-
    Requests), was den allerersten Hover nach Champ-Select-Start um mehrere
    Sekunden verzoegern konnte, obwohl die eigene Lane laengst feststand."""
    try:
        status, j = lcu_get("/lol-champ-select/v1/session")
    except LcuError as e:
        return {"ok": False, "error": str(e)}
    if status != 200 or not j:
        return {"ok": False, "error": "Gerade keine Champion-Auswahl aktiv."}

    local_cell = j.get("localPlayerCellId")
    raw_my_team = j.get("myTeam") or []
    me_raw = next((c for c in raw_my_team if c.get("cellId") == local_cell), None)
    mate_champs = {c.get("championId") for c in raw_my_team
                   if c.get("cellId") != local_cell and c.get("championId")}
    enemy_champs = {c.get("championId") for c in (j.get("theirTeam") or []) if c.get("championId")}
    # In der Bann-Phase steht die Wahl eines Mitspielers in championPickIntent, nicht in
    # championId - der Schutz "nicht bannen, was ein Mitspieler spielen will" griff bis 2.5.7 nie
    mate_intents = {c.get("championPickIntent") for c in raw_my_team
                    if c.get("cellId") != local_cell and c.get("championPickIntent")}
    ally_ban_hovers = set()

    my_action = None
    # Die eigene Pick-Aktion auch dann, wenn sie (noch) NICHT laeuft - in der
    # Planungsphase und waehrend fremder Zuege ist sie nicht isInProgress, und
    # nur ueber sie laesst sich vorab eine Absicht (Pre-Pick) setzen.
    my_pick_action = None
    banned_ids = set()
    locked_picks = set()
    for group in (j.get("actions") or []):
        for a in group:
            mine = a.get("actorCellId") == local_cell
            if mine and a.get("isInProgress") and a.get("type") in ("pick", "ban"):
                my_action = {"id": a.get("id"), "type": a.get("type"), "completed": bool(a.get("completed")),
                             "championId": a.get("championId") or 0}
            if mine and a.get("type") == "pick" and not a.get("completed") and my_pick_action is None:
                my_pick_action = {"id": a.get("id"), "isInProgress": bool(a.get("isInProgress"))}
            if a.get("type") == "ban" and a.get("completed") and a.get("championId"):
                banned_ids.add(a["championId"])
            if (a.get("type") == "ban" and not a.get("completed") and a.get("isAllyAction") and not mine
                    and a.get("championId")):
                ally_ban_hovers.add(a["championId"])     # Mitspieler hovert gerade diesen Bann
            if a.get("type") == "pick" and a.get("completed") and a.get("championId"):
                locked_picks.add(a["championId"])

    pickable, bannable = [], []
    try:
        st_p, jp = lcu_get("/lol-champ-select/v1/pickable-champion-ids")
        if st_p == 200 and isinstance(jp, list):
            pickable = jp
    except LcuError:
        pass
    try:
        st_b, jb = lcu_get("/lol-champ-select/v1/bannable-champion-ids")
        if st_b == 200 and isinstance(jb, list):
            bannable = jb
    except LcuError:
        pass

    return {"ok": True, "myAction": my_action, "myPickAction": my_pick_action,
            "phase": (j.get("timer") or {}).get("phase"),
            "pickable": pickable, "bannable": bannable,
            "bannedChampionIds": sorted(banned_ids), "lockedPicks": locked_picks,
            "mateChamps": mate_champs, "enemyChamps": enemy_champs,
            "mateIntents": mate_intents, "allyBanHovers": ally_ban_hovers,
            "myIntent": (me_raw.get("championPickIntent") or 0) if me_raw else 0,
            "myPosition": (me_raw.get("assignedPosition") or "").upper() or None if me_raw else None}


def _lol_ban_choice(bans, lane, cs):
    """(Ziel-ID oder None, Grund falls None) fuer die eigene Bann-Aktion."""
    candidates = _lol_auto_lane_candidates(bans, lane)
    bannable = set(cs.get("bannable") or [])
    # Ausserhalb eines beschränkten Champion-Pools (Turnier-Modus o.ä.)
    # liefert die LCU hier nur den Platzhalter [-1] statt einer echten
    # Liste - als Verbotsliste ausgelegt bannte Auto-Bann dann NIE
    # etwas, obwohl ganz normal gebannt werden kann. In dem Fall zählt
    # nur, was in dieser Session schon gebannt wurde.
    if bannable in (set(), {-1}):
        banned_ids = set(cs.get("bannedChampionIds") or [])
        bannable = set(_lol_champion_catalog()["byId"]) - banned_ids
    # nicht bannen: was ein Mitspieler hovert/angekuendigt hat oder gerade selbst bannt (doppelter Bann)
    mate_champs = ((cs.get("mateChamps") or set()) | (cs.get("mateIntents") or set())
                   | (cs.get("allyBanHovers") or set()))
    desired = next((cid for cid in candidates if cid in bannable and cid not in mate_champs), None)
    if desired is not None:
        return desired, None
    return None, (
        "Keiner der hinterlegten Bann-Champions fuer diese Lane ist gerade bannbar "
        "(schon gebannt oder von einem Team-Mitglied gehovert)." if candidates
        else "Kein Bann-Preset fuer Lane '%s' (und auch keins unter 'Andere Modi') hinterlegt." % (lane or "unbekannt"))


def _lol_pick_choice(picks, lane, cs):
    """(Ziel-ID oder None, Grund falls None, ob ueberhaupt Presets hinterlegt
    sind) - gemeinsam fuer den Vorab-Pick (Absicht) und den eigenen Zug, damit
    beide exakt dieselbe Verfuegbarkeit pruefen."""
    candidates = _lol_auto_lane_candidates(picks, lane)
    banned_ids = set(cs.get("bannedChampionIds") or [])
    locked = set(cs.get("lockedPicks") or set())
    mate_champs = cs.get("mateChamps") or set()
    enemy_champs = cs.get("enemyChamps") or set()
    pickable = set(cs.get("pickable") or [])
    # Dieselbe Riot-Eigenheit wie bei "bannable": ausserhalb eines
    # beschraenkten Champion-Pools liefert die LCU "pickable-champion-ids"
    # nach einem Bann manchmal nur kurz den Platzhalter [-1] oder eine
    # leere Liste statt der echten, aktualisierten Liste. Ohne diesen
    # Fallback war dann PLOETZLICH JEDER Kandidat "nicht pickbar", auch
    # der eigentlich freie 2./3. Ausweich. Fallback zaehlt nur, was WIRKLICH weg ist.
    if pickable in (set(), {-1}):
        pickable = set(_lol_champion_catalog()["byId"]) - banned_ids - mate_champs - enemy_champs
    avail = [cid for cid in candidates
             if cid in pickable and cid not in banned_ids and cid not in locked]
    # Erst den Ausweich bevorzugen, der nicht schon beim Gegner hängt (kein
    # Mirror-Match); hängt der Gegner an ALLEN hinterlegten Kandidaten,
    # lieber den bestplatzierten davon nehmen als am Ende gar nichts zu picken.
    desired = next((cid for cid in avail if cid not in enemy_champs), None)
    if desired is None and avail:
        desired = avail[0]
    if desired is not None:
        return desired, None, True
    return None, (
        "Keiner der hinterlegten Ausweichchampions fuer diese Lane ist gerade waehlbar." if candidates
        else "Kein Pick-Preset fuer Lane '%s' (und auch keins unter 'Andere Modi') hinterlegt." % (lane or "unbekannt")
    ), bool(candidates)


def _lol_auto_set_alert(reason, action_id):
    """Alle hinterlegten Picks sind weg - deutlich im UI melden (inkl. Ton),
    damit der Spieler rechtzeitig selbst waehlt, statt beim Timer-Ablauf aus
    der Lobby zu fliegen. Bleibt stehen, solange der Zustand anhaelt."""
    alert = _lol_auto.get("alert")
    if alert and alert.get("actionId") == action_id and alert.get("reason") == reason:
        return
    _lol_auto["alert"] = {"type": "pick", "reason": reason, "actionId": action_id, "at": time.time()}


def _lol_auto_intent(picks, lane, cs, phase):
    """Vorab-Pick: solange die eigene Pick-Aktion noch NICHT laeuft (Planungs-
    phase, fremde Zuege), das beste verfuegbare Preset als Absicht setzen
    (PATCH ohne completed) - und umstellen, sobald es weggebannt/-gepickt wird.
    Gibt False zurueck, wenn kein hinterlegter Pick mehr verfuegbar ist."""
    pa = cs.get("myPickAction")
    if not pa or pa.get("isInProgress"):
        return True     # eigener Zug laeuft (oder es gibt keinen) - das macht der Rest von _lol_auto_tick
    desired, reason, had_candidates = _lol_pick_choice(picks, lane, cs)
    if desired is None:
        if had_candidates:
            _lol_auto_set_alert(reason, pa["id"])
            return False
        return True
    key = (pa["id"], desired)
    if _lol_auto.get("intentKey") == key or key in _lol_auto["intentFailed"]:
        return True
    result = lol_champ_action(pa["id"], desired, False)
    _lol_auto_log("intent", "pick", pa["id"], desired, result, phase)
    if result.get("ok"):
        _lol_auto["intentKey"] = key
    else:
        # Nicht jede Sekunde erneut gegen dieselbe Ablehnung anrennen - ein
        # neues Ziel (z. B. nach einem Bann) wird trotzdem wieder versucht.
        # Ungetestet ist, ob die LCU die Absicht auch waehrend BAN_PICK auf
        # einer nicht laufenden Aktion annimmt; dann steht hier der Status.
        _lol_auto["intentFailed"].add(key)
    return True


def _lol_auto_tick():
    """Einmal je Watcher-Takt.

    1. Vorab-Pick: Absicht auf der eigenen, noch nicht laufenden Pick-Aktion
       setzen (siehe _lol_auto_intent).
    2. Laufende eigene Aktion (Bann oder Pick): sofort hovern; gesperrt wird
       erst nach kurzer, menschlich wirkender Verzoegerung und NUR ausserhalb
       der Planungsphase. In PLANNING kann die LCU nicht sperren - frueher
       wurde dort trotzdem jede Sekunde ein Sperrversuch gemacht, das
       verbrauchte LOL_AUTO_MAX_ATTEMPTS, bevor Sperren ueberhaupt ging
       (dann wurde nie gebannt/gepickt). Beim Wechsel aus PLANNING beginnt
       Verzoegerung und Zaehler neu.
    Die Wahl wird bei jedem Takt neu geprueft: ein Bann bricht ab, sobald ein
    Team-Mitglied den Ziel-Champion hovert, ein Pick wechselt auf den
    naechsten Ausweich, falls der Hauptpick inzwischen weg ist."""
    with _lol_presets_lock:
        auto_ban, auto_pick = _lol_presets["autoBan"], _lol_presets["autoPick"]
        bans = {k: list(v) for k, v in _lol_presets["ban"].items()}
        picks = {k: list(v) for k, v in _lol_presets["picks"].items()}
    if not auto_ban and not auto_pick:
        _lol_auto_session_reset()
        return

    cs = _lol_champ_select_for_auto()
    if not cs.get("ok"):
        _lol_auto_session_reset()
        return

    phase = cs.get("phase")
    prev_phase = _lol_auto.get("phase")
    _lol_auto["phase"] = phase
    if prev_phase == "PLANNING" and phase != "PLANNING" and _lol_auto["actionId"] is not None:
        wait = max(0.0, LOL_AUTO_DELAY + random.uniform(-LOL_AUTO_JITTER, LOL_AUTO_JITTER))
        _lol_auto.update({"fireAt": time.time() + wait, "attempts": 0})

    lane = cs.get("myPosition")
    picks_available = _lol_auto_intent(picks, lane, cs, phase) if auto_pick else True

    action = cs.get("myAction")
    if not action or action.get("completed"):
        _lol_auto_reset()
        if picks_available:
            _lol_auto["alert"] = None
        return

    desired, skip_reason = None, None
    if action.get("type") == "ban":
        if auto_ban:
            desired, skip_reason = _lol_ban_choice(bans, lane, cs)
    elif action.get("type") == "pick" and auto_pick:
        desired, skip_reason, had_candidates = _lol_pick_choice(picks, lane, cs)
        if desired is None and had_candidates:
            _lol_auto_set_alert(skip_reason, action.get("id"))
            picks_available = False
    if picks_available:
        _lol_auto["alert"] = None

    if skip_reason and (_lol_auto.get("lastSkip") or {}).get("actionId") != action.get("id"):
        _lol_auto["lastSkip"] = {"actionId": action.get("id"), "type": action.get("type"),
                                  "reason": skip_reason, "at": time.time()}

    if desired is None:
        _lol_auto_reset()
        return

    if _lol_auto.get("manualAction") == action.get("id"):
        return          # hier hat der Spieler selbst gewaehlt (siehe unten)
    if action.get("type") == "pick" and _lol_auto["actionId"] != action.get("id"):
        # Eigener Zug beginnt: hat der Spieler vorher im Client selbst einen anderen Champion
        # angekuendigt als den, den Auto-Pick gesetzt hatte, nicht ueberstimmen (bis 2.5.7 wurde
        # sofort das Preset gehovert und nach 0,4-1 s gesperrt)
        cur = action.get("championId") or cs.get("myIntent") or 0
        ours = _lol_auto.get("intentKey")
        ours = ours[1] if ours and ours[0] == action.get("id") else None
        if cur and cur != desired and cur != ours:
            _lol_auto["manualAction"] = action.get("id")
            _lol_auto["lastSkip"] = {"actionId": action.get("id"), "type": "pick", "at": time.time(),
                                     "reason": "Im Client selbst gewählt - Auto-Pick hält sich raus."}
            return

    # Neue Aktion oder ein anderes Ziel als zuletzt (z. B. Hauptpick weg,
    # jetzt Ausweich 1 dran) -> sofort hovern, Sperr-Timer neu setzen.
    if _lol_auto["actionId"] != action.get("id") or _lol_auto["hoveredChampionId"] != desired:
        hover_result = lol_champ_action(action.get("id"), desired, False)
        _lol_auto["lastHover"] = {"ok": bool(hover_result.get("ok")), "error": hover_result.get("error"),
                                   "championId": desired, "actionId": action.get("id"), "at": time.time()}
        _lol_auto_log("hover", action.get("type"), action.get("id"), desired, hover_result, phase)
        wait = max(0.0, LOL_AUTO_DELAY + random.uniform(-LOL_AUTO_JITTER, LOL_AUTO_JITTER))
        _lol_auto.update({"actionId": action.get("id"), "hoveredChampionId": desired,
                          "fireAt": time.time() + wait, "attempts": 0})
        return
    if phase == "PLANNING":
        return
    if time.time() < _lol_auto["fireAt"] or _lol_auto["attempts"] >= LOL_AUTO_MAX_ATTEMPTS:
        return
    _lol_auto["attempts"] += 1
    result = lol_champ_action(action.get("id"), desired, True)
    _lol_auto_log("lock", action.get("type"), action.get("id"), desired, result, phase)
    _lol_auto["lastResult"] = {"ok": bool(result.get("ok")), "error": result.get("error"),
                                "status": result.get("status"), "phase": phase,
                                "at": time.time(), "championId": desired, "attempts": _lol_auto["attempts"]}


# ---- Builds anwenden: Runen, Beschwörerzauber und Item-Set ----
# Kommt aus den Matchup-Builds im Overlay (Klick auf "Übernehmen"). Die früheren
# gespeicherten Champion-Setups samt automatischem Anwenden sind seit 2.4.2-dev7
# entfernt (Nutzerwunsch); eine alte vry_lol_setups.json wird nicht mehr gelesen.
# Item-Sets erscheinen im Shop im Spiel, ganz ohne Overlay.

LOL_SETUP_PAGE_PREFIX = "RankYoinker"
LOL_ITEMSET_KEEP = 8            # so viele eigene Item-Sets anderer Champions bleiben (2.8.2)


def _pos_int(v):
    try:
        v = int(v)
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


def _clean_setup(raw):
    """Prüft ein Setup und gibt die bereinigte Fassung zurück (ValueError mit
    verständlicher Meldung, wenn etwas nicht passt)."""
    if not isinstance(raw, dict):
        raise ValueError("Ungültiges Setup.")
    spells = [s for s in (_pos_int(x) for x in (raw.get("spells") or [])[:2]) if s]
    if len(spells) == 2 and spells[0] == spells[1]:
        raise ValueError("Zweimal derselbe Beschwörerzauber.")
    runes = None
    r = raw.get("runes")
    if isinstance(r, dict):
        perks = [_pos_int(x) for x in (r.get("selectedPerkIds") or [])]
        ps, ss = _pos_int(r.get("primaryStyleId")), _pos_int(r.get("subStyleId"))
        if len(perks) != 9 or not all(perks) or not ps or not ss or ps == ss:
            raise ValueError("Runenseite unvollständig (9 Runen aus zwei verschiedenen Bäumen).")
        runes = {"primaryStyleId": ps, "subStyleId": ss, "selectedPerkIds": perks}
    blocks = []
    for b in (raw.get("items") or [])[:6]:
        if not isinstance(b, dict):
            continue
        ids = [i for i in (_pos_int(x) for x in (b.get("items") or [])[:12]) if i]
        if ids:
            blocks.append({"type": str(b.get("type") or "")[:40], "items": ids})
    return {"name": str(raw.get("name") or "")[:40],
            "spells": spells if len(spells) == 2 else [],
            "runes": runes, "items": blocks}


def lol_apply_build(champion_id, raw, manual=True):
    """Wendet einen Build sofort an - Runen, Item-Set und (nur im Champ Select)
    Beschwörerzauber. Kommt aus den Matchup-Builds im Overlay: der Spieler
    wählt dort selbst einen von mehreren Vorschlägen und klickt auf
    "Übernehmen", es wird nichts automatisch erzwungen."""
    cid = _pos_int(champion_id)
    if not cid:
        return {"ok": False, "error": "Kein Champion gewählt."}
    try:
        setup = _clean_setup(raw)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    name = setup.get("name") or str(cid)
    session = None
    try:
        st, j = lcu_get("/lol-champ-select/v1/session")
        if st == 200 and isinstance(j, dict):
            session = j
    except LcuError as e:
        return {"ok": False, "error": str(e)}
    spells = list(setup["spells"])
    if session and len(spells) == 2:
        # Flash & Co. bleiben auf der Taste, auf der der Spieler sie gerade hat
        local = session.get("localPlayerCellId")
        me = next((c for c in (session.get("myTeam") or []) if c.get("cellId") == local), {})
        cur = (me.get("spell1Id"), me.get("spell2Id"))
        if spells[1] == cur[0] or spells[0] == cur[1]:
            spells.reverse()
    results = {}
    for what, fn in (("runes", lambda: _lol_apply_runes(name, setup["runes"]) if setup["runes"] else None),
                     ("spells", lambda: _lol_apply_spells(spells) if (spells and session) else None),
                     ("items", lambda: _lol_apply_itemset(cid, name, setup["items"]) if setup["items"] else None)):
        try:
            res = fn()
        except LcuError as e:
            res = {"ok": False, "status": None, "code": "client", "error": str(e)}
        if res is None:
            continue
        results[what] = res
        if res.get("ok"):
            continue
        if what == "runes" and res.get("full"):
            record_feature("lol_build_no_page")         # alle Runenseiten belegt - Hinweis steht im Overlay
        else:
            report_error("lol-build", "%s: HTTP %s %s%s" % (what, res.get("status"), res.get("error") or "",
                                                            (" | " + res["detail"]) if res.get("detail") else ""))
    if not results:
        return {"ok": False, "error": "Nichts zum Übernehmen."}
    if manual:
        # Selbst gewählt -> der Auto-Build überschreibt das in diesem Spiel nicht
        # mehr (im Champ Select wie im laufenden Spiel)
        game = session.get("gameId") if session else ((_lol_gameflow() or {}).get("gameData") or {}).get("gameId")
        if game:
            _lol_autobuild["manualGame"] = game
    record_feature("lol_build_applied" if manual else "lol_build_auto")
    return {"ok": all(r.get("ok") for r in results.values()), "results": results}


def _lol_apply_runes(champ_name, runes):
    page = dict(runes, name=("%s: %s" % (LOL_SETUP_PAGE_PREFIX, champ_name))[:30], current=True)
    st, pages = lcu_get("/lol-perks/v1/pages")
    if st != 200 or not isinstance(pages, list):
        return {"ok": False, "status": st, "code": "runes_unreadable", "error": "Runenseiten nicht lesbar."}
    # Ausschließlich die eigene Seite anfassen - Seiten des Spielers bleiben tabu.
    own = next((p for p in pages if p.get("isEditable")
                and str(p.get("name") or "").startswith(LOL_SETUP_PAGE_PREFIX)), None)
    page_id = None
    if own:
        st, _ = lcu_put("/lol-perks/v1/pages/%s" % own.get("id"), page)
        if st in (200, 201, 204):
            page_id = own.get("id")
        else:
            lcu_delete("/lol-perks/v1/pages/%s" % own.get("id"))
    if page_id is None:
        st, created = lcu_post("/lol-perks/v1/pages", page)
        if st not in (200, 201, 204):
            # 2.8.2: Alle Seiten belegt ist ein normaler Zustand beim Spieler (Telemetrie 2.8.1: 55 Meldungen, das
            # Auto-Build versuchte es je Spiel dreimal) - nur melden, was NICHT danach aussieht, mit Riots Text.
            full, why = _lol_rune_pages_full(pages, own is not None, created)
            res = {"ok": False, "status": st, "code": "no_rune_page", "full": full,
                   "error": "Keine freie Runenseite - im Client eine löschen oder eine Seite „RankYoinker“ nennen."}
            if not full:
                res["detail"] = why
            return res
        page_id = (created or {}).get("id") if isinstance(created, dict) else None
    if page_id is not None:
        lcu_put("/lol-perks/v1/currentpage", page_id)
    return {"ok": True, "status": st, "pageId": page_id}


def _lol_rune_pages_full(pages, had_own, answer):
    """(voll?, Riots Meldung) nach einem abgelehnten POST /lol-perks/v1/pages."""
    msg = ""
    if isinstance(answer, dict):
        msg = str(answer.get("message") or answer.get("errorCode") or "")[:120]
    low = msg.lower()
    if "max" in low or "limit" in low or "no more" in low:
        return True, msg
    if had_own:
        return False, msg                    # eigene Seite war da (und wurde geloescht) - Platz waere frei
    try:
        st, inv = lcu_get("/lol-perks/v1/inventory")
    except LcuError:
        return False, msg
    owned = inv.get("ownedPageCount") if (st == 200 and isinstance(inv, dict)) else None
    custom = sum(1 for p in pages if isinstance(p, dict) and p.get("isEditable") and p.get("isDeletable", True))
    if isinstance(owned, int) and owned > 0:
        return custom >= owned, "%s (Seiten %d/%d)" % (msg, custom, owned)
    return False, "%s (Seiten %d, Inventar ?)" % (msg, custom)


def _lol_apply_spells(spells):
    st, _ = lcu_patch("/lol-champ-select/v1/session/my-selection", {"spell1Id": spells[0], "spell2Id": spells[1]})
    return {"ok": st in (200, 204), "status": st, "code": None if st in (200, 204) else "rejected",
            "error": None if st in (200, 204) else "Riot lehnte ab (Status %s)." % st,
            "spells": [spells[0], spells[1]]}


def _lol_apply_itemset(champ_id, champ_name, blocks):
    summoner = lol_current_summoner()
    path = "/lol-item-sets/v1/item-sets/%s/sets" % summoner.get("summonerId")
    st, data = lcu_get(path)
    if st != 200 or not isinstance(data, dict):
        return {"ok": False, "status": st, "code": "itemsets_unreadable", "error": "Item-Sets nicht lesbar."}
    uid = "rankyoinker-%d" % champ_id
    sets = [s for s in (data.get("itemSets") or []) if isinstance(s, dict) and s.get("uid") != uid]
    # 2.8.2: je Champion kam ein eigenes Set dazu und blieb fuer immer - mit vielen Champions (oder vielen
    # Sets aus anderen Tools) lehnte der Client das Zurueckschreiben irgendwann mit 413 ab (Telemetrie 2.8.1).
    # Von den eigenen Sets anderer Champions bleiben nur die letzten LOL_ITEMSET_KEEP; Sets des Spielers bleiben.
    own = [s for s in sets if str(s.get("uid") or "").startswith("rankyoinker-")]
    drop = own[:-LOL_ITEMSET_KEEP] if len(own) > LOL_ITEMSET_KEEP else []
    sets = [s for s in sets if not any(s is d for d in drop)]
    sets.append({
        "uid": uid, "title": ("RankYoinker: %s" % champ_name)[:40], "type": "custom",
        "map": "any", "mode": "any", "sortrank": 0, "startedFrom": "blank",
        "associatedChampions": [champ_id], "associatedMaps": [11, 12], "preferredItemSlots": [],
        "blocks": [{"type": b["type"] or "Items", "items": [{"id": str(i), "count": 1} for i in b["items"]]}
                   for b in blocks],
    })
    data["itemSets"] = sets
    st, _ = lcu_put(path, data)
    if st == 413:
        # zu gross: nur noch das eigene Set dieses Champions, alle anderen eigenen raus
        data["itemSets"] = [s for s in sets if not str(s.get("uid") or "").startswith("rankyoinker-") or s.get("uid") == uid]
        st, _ = lcu_put(path, data)
    ok = st in (200, 201, 204)
    res = {"ok": ok, "status": st, "code": None if ok else "rejected",
           "error": None if ok else "Riot lehnte ab (Status %s)." % st}
    if st == 413:
        mine = sum(1 for s in data["itemSets"] if str(s.get("uid") or "").startswith("rankyoinker-"))
        res["detail"] = "%d Sets (davon %d eigene), %d KB" % (len(data["itemSets"]), mine,
                                                              len(json.dumps(data)) // 1024)
    return res


# ---- Auto-Builds (wie Blitz/Porofessor): beim Locken automatisch übernehmen ----
# Sobald der eigene Pick gelockt ist, holt der Dienst den beliebtesten Build
# gegen den (geschätzten) Lane-Gegner von rankyoinker.de und schreibt Runen,
# Zauber und Item-Set in den Client - auch ohne offenes Overlay. Lockt der
# Lane-Gegner erst später, wird nachgezogen. Abschaltbar ("autoBuild"), und wer
# im Overlay selbst einen Build übernimmt, wird in diesem Spiel nicht mehr
# überschrieben.

LOL_MATCHUP_URL = "https://rankyoinker.de/api/lol/matchup"
# Ohne eigenen User-Agent ("Python-urllib/x.y") antwortet Cloudflare mit 403 -
# deshalb kam in dev8-dev12 nie ein Auto-Build an (Telemetrie: kein einziges
# lol_build_auto). Gleiches Muster wie Heartbeat/Client-Report.
LOL_BUILDS_HEADERS = {"User-Agent": "RankYoinker-Builds"}
LOL_ROLES_URL = "https://rankyoinker.de/api/lol/roles"
LOL_LANES = ("TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY")
# ARAM, Clash-ARAM, Arena, ARAM Mayhem: andere Builds, die Statistik passt nicht
LOL_AUTOBUILD_SKIP_QUEUES = {450, 720, 1700, 1710, 2400}
_lol_autobuild = {"applied": None, "manualGame": None, "last": None,
                  "set": None,                 # was der Auto-Build zuletzt gesetzt hat: {game, pageId, spells}
                  "failKey": None, "failN": 0}
LOL_AUTOBUILD_TRIES = 3     # so oft je Build erneut versuchen, wenn das Uebernehmen scheitert
_lol_mu_cache = {}
_lol_roles_cache = {"ts": 0.0, "data": None}
_LOL_BLOCK_NAMES = {
    "de": ("Start", "Build-Reihenfolge", "Situativ"), "en": ("Starter", "Build order", "Situational"),
    "pl": ("Start", "Kolejność buildu", "Sytuacyjne"), "fr": ("Départ", "Ordre du build", "Situationnel"),
    "es": ("Inicio", "Orden del build", "Situacional"), "tr": ("Başlangıç", "Build sırası", "Duruma göre"),
    "ko": ("시작", "빌드 순서", "상황별"), "pt": ("Inicial", "Ordem da build", "Situacional"),
    "ru": ("Стартовые", "Порядок сборки", "Ситуативные"), "ja": ("スターター", "ビルド順", "状況に応じて"),
}
# Kaufweg-Blöcke (Komponenten -> fertiges Item); gleiche Titel wie im Overlay
_LOL_PATH_NAMES = {
    "de": ("Kaufweg Item {n}", "Kaufweg Stiefel"), "en": ("Path item {n}", "Path boots"),
    "pl": ("Ścieżka przedmiot {n}", "Ścieżka buty"), "fr": ("Parcours objet {n}", "Parcours bottes"),
    "es": ("Ruta objeto {n}", "Ruta botas"), "tr": ("Yol eşya {n}", "Yol botlar"),
    "ko": ("구매 경로 아이템 {n}", "구매 경로 신발"), "pt": ("Item do caminho {n}", "Botas do caminho"),
    "ru": ("Предмет {n}", "Ботинки"), "ja": ("ルートのアイテム{n}", "ルートのブーツ"),
}


def lol_set_auto_build(on):
    with _lol_cfg_lock:
        _lol_cfg["autoBuild"] = bool(on)
    _lol_cfg_save()
    return lol_auto_build_state()


def lol_auto_build_state():
    with _lol_cfg_lock:
        on = _lol_cfg.get("autoBuild", True)
    return {"ok": True, "autoBuild": on, "last": _lol_autobuild["last"]}


def _lol_roles():
    now = time.time()
    if _lol_roles_cache["data"] and now - _lol_roles_cache["ts"] < 12 * 3600:
        return _lol_roles_cache["data"]
    try:
        st, j = _http(LOL_ROLES_URL, LOL_BUILDS_HEADERS, timeout=8)
    except Exception as e:
        st, j = None, None
        report_error("lol-builds", e)
    if st not in (200, None):
        report_error("lol-builds", "roles HTTP %s" % st)
    if st == 200 and isinstance(j, dict) and j.get("ok"):
        roles = {}
        for k, v in (j.get("roles") or {}).items():
            if _pos_int(k) and isinstance(v, dict):
                roles[int(k)] = v
        _lol_roles_cache.update(ts=now, data=roles)
    return _lol_roles_cache["data"] or {}


def _lol_fetch_matchup(champ, vs, pos):
    key = (champ, vs or 0, pos)
    now = time.time()
    hit = _lol_mu_cache.get(key)
    if hit and now - hit[0] < (1800 if hit[1] else 120):
        return hit[1]
    url = "%s?champ=%d&pos=%s%s" % (LOL_MATCHUP_URL, champ, pos, "&vs=%d" % vs if vs else "")
    data = None
    try:
        st, j = _http(url, LOL_BUILDS_HEADERS, timeout=10)
        if st == 200 and isinstance(j, dict) and j.get("ok") and j.get("builds"):
            data = j
        elif st != 200:
            report_error("lol-builds", "matchup HTTP %s" % st)
    except Exception as e:
        data = None
        report_error("lol-builds", e)
    if len(_lol_mu_cache) > 300:
        _lol_mu_cache.clear()
    _lol_mu_cache[key] = (now, data)
    return data


def _lol_main_role(roles, champ):
    r = roles.get(champ) or {}
    return max(LOL_LANES, key=lambda l: r.get(l, 0))


def _lol_guess_opponent(my_pos, enemies, roles):
    """Wahrscheinlichste Verteilung der gelockten Gegner auf die Lanes - wer
    landet auf der eigenen? (gleiche Logik wie lolGuessOpponent() im Overlay)"""
    ids = [e for e in enemies if e][:5]
    if not ids or my_pos not in LOL_LANES:
        return None
    rate = lambda cid, lane: math.log((roles.get(cid) or {}).get(lane, 0) + 0.002)
    best, best_score = None, None
    for lanes in itertools.permutations(LOL_LANES, len(ids)):
        score = sum(rate(c, l) for c, l in zip(ids, lanes))
        if best_score is None or score > best_score:
            best, best_score = lanes, score
    return ids[best.index(my_pos)] if best and my_pos in best else None


def _lol_build_to_setup(name, b):
    lang = _heartbeat_lang()
    labels = _LOL_BLOCK_NAMES.get(lang, _LOL_BLOCK_NAMES["en"])
    path_names = _LOL_PATH_NAMES.get(lang, _LOL_PATH_NAMES["en"])
    path_blocks, n = [], 0
    for p in (b.get("path") or [])[:3]:
        if not isinstance(p, dict):
            continue
        if not p.get("boots"):
            n += 1
        path_blocks.append({"type": path_names[1] if p.get("boots") else path_names[0].format(n=n),
                            "items": list(p.get("steps") or [])})
    blocks = [
        {"type": labels[0], "items": b.get("start") or []},
        *path_blocks,
        # Volle Kaufreihenfolge (Server ab 2.4.2-dev9), sonst Kern + Stiefel
        {"type": labels[1], "items": b.get("order") or ((b.get("core") or []) + ([b["boots"]] if b.get("boots") else []))},
        {"type": labels[2], "items": b.get("situational") or []},
    ]
    return {"name": name, "spells": b.get("spells") if len(b.get("spells") or []) == 2 else [],
            "runes": b.get("runes"), "items": [x for x in blocks if x["items"]]}


def _lol_gameflow():
    try:
        st, j = lcu_get("/lol-gameflow/v1/session")
    except LcuError:
        return None
    return j if st == 200 and isinstance(j, dict) else None


def _lol_autobuild_user_changed(game, me):
    """Hat der Spieler nach unserem letzten Auto-Build im Client selbst umgestellt?"""
    last = _lol_autobuild.get("set") or {}
    if last.get("game") != game:
        return False
    spells = last.get("spells")
    if spells and sorted(spells) != sorted([me.get("spell1Id"), me.get("spell2Id")]):
        return True
    if last.get("pageId") is not None:
        try:
            st, cur = lcu_get("/lol-perks/v1/currentpage")
        except LcuError:
            return False
        if st == 200 and isinstance(cur, dict) and cur.get("id") is not None and cur.get("id") != last["pageId"]:
            return True
    return False


def _lol_autobuild_tick():
    with _lol_cfg_lock:
        if not _lol_cfg.get("autoBuild", True):
            return
    try:
        st, j = lcu_get("/lol-champ-select/v1/session")
    except LcuError:
        return
    if st != 200 or not isinstance(j, dict):
        # Kein Nachziehen im laufenden Spiel: League lädt Item-Sets nur beim
        # Spielstart, eine Änderung danach kommt im Shop nicht an (Test 2026-10-12).
        return
    game = j.get("gameId")
    if _lol_autobuild["manualGame"] == game or j.get("queueId") in LOL_AUTOBUILD_SKIP_QUEUES:
        return
    local = j.get("localPlayerCellId")
    champs = _lol_cs_champions(j)
    mine = champs.get(local)
    if not mine or mine[1]:
        return                       # noch nicht gelockt
    champ = mine[0]
    me = next((c for c in (j.get("myTeam") or []) if c.get("cellId") == local), {})
    roles = _lol_roles()
    pos = (me.get("assignedPosition") or "").upper()
    if pos not in LOL_LANES:
        pos = _lol_main_role(roles, champ) if roles else "TOP"
    # Nur gelockte Gegner zählen. Ist ihre Rolle sichtbar (manche Modi), ist der
    # Lane-Gegner eindeutig, sonst wird geschätzt.
    locked = [(c, champs[c.get("cellId")][0]) for c in (j.get("theirTeam") or [])
              if champs.get(c.get("cellId")) and not champs[c.get("cellId")][1]]
    direct = next((cid for c, cid in locked if (c.get("assignedPosition") or "").upper() == pos), None)
    vs = direct or _lol_guess_opponent(pos, [cid for _, cid in locked], roles)
    key = (game, champ, vs, pos)
    if _lol_autobuild["applied"] == key:
        return
    if _lol_autobuild["failKey"] == key and _lol_autobuild["failN"] >= LOL_AUTOBUILD_TRIES:
        return
    if _lol_autobuild_user_changed(game, me):
        # Seit dem letzten Auto-Build im Client selbst Runenseite oder Zauber gewechselt: nicht
        # zurueckdrehen (bis 2.5.7 setzte der Lock des Lane-Gegners alles wieder auf den Vorschlag)
        _lol_autobuild["manualGame"] = game
        return
    data = _lol_fetch_matchup(champ, vs, pos)
    if not data:
        return                       # nächster Takt versucht es erneut (Fehlschlag kurz gecacht)
    b = data["builds"][0]
    name = _lol_champion_catalog()["byId"].get(champ) or str(champ)
    res = lol_apply_build(champ, _lol_build_to_setup(name, b), manual=False)
    # Alle Runenseiten belegt aendert sich durch Wiederholen nicht (2.8.2: vorher drei Versuche je Spiel)
    settled = all(r.get("ok") or (r.get("code") == "no_rune_page" and r.get("full"))
                  for r in (res.get("results") or {}).values()) and bool(res.get("results"))
    if res.get("ok") or settled:
        _lol_autobuild.update(applied=key, failKey=None, failN=0)
    else:
        # bis 2.5.7 galt der Build auch nach einem Fehlschlag als uebernommen - nie erneut versucht
        n = _lol_autobuild["failN"] + 1 if _lol_autobuild["failKey"] == key else 1
        _lol_autobuild.update(failKey=key, failN=n)
        if n >= LOL_AUTOBUILD_TRIES:
            _lol_autobuild["applied"] = key
    rs = res.get("results") or {}
    _lol_autobuild["set"] = {"game": game,
                             "pageId": (rs.get("runes") or {}).get("pageId"),
                             "spells": (rs.get("spells") or {}).get("spells")}
    _lol_autobuild["last"] = {"gameId": game, "championId": champ, "vs": vs if not data.get("general") else None,
                              "guessedVs": vs, "pos": pos, "option": b.get("id"), "at": time.time(),
                              "ok": bool(res.get("ok")), "results": res.get("results") or {}, "error": res.get("error")}


# ---- Match-Verlauf (eigene puuid, lokale LCU-Historie — kein API-Key nötig) ----

def _lol_extract(game, puuid):
    me = None
    for ident in game.get("participantIdentities") or []:
        if (ident.get("player") or {}).get("puuid") == puuid:
            me = next((p for p in game.get("participants") or []
                       if p.get("participantId") == ident.get("participantId")), None)
            break
    if not me:
        return None
    st = me.get("stats") or {}
    kills, deaths, assists = st.get("kills") or 0, st.get("deaths") or 0, st.get("assists") or 0
    return {
        "gameId": game.get("gameId"), "queueId": game.get("queueId"),
        "startedAt": game.get("gameCreation"), "duration": game.get("gameDuration"),
        "championId": me.get("championId"), "won": bool(st.get("win")),
        "kills": kills, "deaths": deaths, "assists": assists,
        "kda": round((kills + assists) / (deaths or 1), 2),
        "cs": (st.get("totalMinionsKilled") or 0) + (st.get("neutralMinionsKilled") or 0),
        "gold": st.get("goldEarned"), "level": st.get("champLevel"),
        "visionScore": st.get("visionScore"),
    }


def lol_match_history(puuid, count=5):
    status, j = lcu_get("/lol-match-history/v1/products/lol/%s/matches?begIndex=0&endIndex=%d"
                        % (puuid, max(0, count - 1)))
    if status != 200 or not j:
        return {"ok": False, "error": "Verlauf nicht lesbar (Status %s)." % status, "matches": []}
    games = ((j.get("games") or {}).get("games") or [])[:count]
    matches = [m for m in (_lol_extract(g, puuid) for g in games) if m]
    return {"ok": True, "puuid": puuid, "matches": matches}


def lol_last_champion(puuid):
    """Champion aus dem letzten Match einer puuid, oder None. Fuer die Lobby-
    Ansicht: statt des Rang-Emblems als grosses Kartenbild zeigt eine Karte
    dort lieber den zuletzt gespielten Champion (der Rang steht sowieso schon
    separat in den Rang-Kacheln darunter)."""
    if not puuid:
        return None
    try:
        res = lol_match_history(puuid, count=1)
    except LcuError:
        return None
    matches = res.get("matches") or []
    return matches[0].get("championId") if matches else None


# ---- Saison-Übersicht (aggregiert aus derselben lokalen Historie) ----
# Kein eigener API-Aufruf nötig: einfach mehr Partien aus lol_match_history
# ziehen und zusammenfassen statt sie einzeln aufzulisten.

def lol_season_stats(puuid, count=20):
    status, j = lcu_get("/lol-match-history/v1/products/lol/%s/matches?begIndex=0&endIndex=%d"
                        % (puuid, max(0, count - 1)))
    if status != 200 or not j:
        return {"ok": False, "error": "Verlauf nicht lesbar (Status %s)." % status}
    games = ((j.get("games") or {}).get("games") or [])[:count]
    matches = [m for m in (_lol_extract(g, puuid) for g in games) if m]
    if not matches:
        return {"ok": True, "games": 0, "wins": 0, "losses": 0, "winrate": None,
                "avgKills": None, "avgDeaths": None, "avgAssists": None, "avgKda": None,
                "champs": []}

    n = len(matches)
    wins = sum(1 for m in matches if m["won"])
    avg = lambda key: round(sum(m[key] for m in matches) / n, 1)

    champ_stats = {}
    for m in matches:
        cid = m.get("championId")
        if not cid:
            continue
        cs = champ_stats.setdefault(cid, {"championId": cid, "games": 0, "wins": 0})
        cs["games"] += 1
        cs["wins"] += 1 if m["won"] else 0
    champs = sorted(champ_stats.values(), key=lambda c: c["games"], reverse=True)[:5]
    for c in champs:
        c["winrate"] = round(100 * c["wins"] / c["games"], 1)

    return {"ok": True, "games": n, "wins": wins, "losses": n - wins,
            "winrate": round(100 * wins / n, 1),
            "avgKills": avg("kills"), "avgDeaths": avg("deaths"), "avgAssists": avg("assists"),
            "avgKda": round(sum(m["kda"] for m in matches) / n, 2),
            "champs": champs}


# ============================ League-Match-Analyse (2.5.0-dev17) ============================
# Gegenstueck zur VALORANT-Analyse. Nach dem Spielende (Gameflow InProgress ->
# Nachspiel) holt der Dienst das Spiel aus der lokalen LCU-Historie
# (/lol-match-history/v1/games/<id>, dazu wenn vorhanden die Zeitleiste) und
# rechnet daraus die Auswertung: K/D/A, Kill-Beteiligung, Schaden, Gold, CS und
# Sicht je Spieler, Team-Ziele, Goldverlauf und eine Note relativ zur Lobby
# (1,00 = Schnitt, gleiche Schwellen wie bei VALORANT). Liegt in
# lol-match-report.json und gilt bis zum naechsten Spiel. Nur der lokale Client,
# keine Riot-Web-API.
LOL_MATCH_REPORT_FILE = os.path.join(DATA_DIR, "lol-match-report.json")
LOL_REPORT_RETRY = 20.0
LOL_REPORT_TRIES = 30            # ~10 min: die Historie kennt das Spiel erst nach einer Weile
LOL_REPORT_TL_TRIES = 6          # so oft auf die Zeitleiste warten, dann ohne sie
LOL_INGAME_PHASES = ("GameStart", "InProgress", "Reconnect")
_lol_report = {"current": None, "pending": None, "tries": 0, "next": 0.0, "data": None,
               "loaded": False, "busy": False,
               # Positionen aus der Live-Client-API, im Spiel gemerkt (siehe _lol_role)
               "positions": None, "posNext": 0.0, "posBusy": False}
_lol_report_lock = threading.Lock()


def _lol_report_get():
    with _lol_report_lock:
        if not _lol_report["loaded"]:
            _lol_report["loaded"] = True
            data = _load_json(LOL_MATCH_REPORT_FILE)
            if data.get("gameId"):
                _lol_report["data"] = data
        return _lol_report["data"]


def lol_match_report_state():
    data = _lol_report_get()
    return {"gameId": data.get("gameId") if data else None, "puuid": data.get("puuid") if data else None,
            "pending": bool(_lol_report["pending"])}


def _lol_report_drop(keep_game=None):
    data = _lol_report_get()
    with _lol_report_lock:
        if _lol_report["pending"] and _lol_report["pending"] != keep_game:
            _lol_report["pending"] = None
        if not data or (keep_game and data.get("gameId") == keep_game):
            return
        _lol_report["data"] = None
    for path in (LOL_MATCH_REPORT_FILE, LOL_MATCH_REPORT_FILE + ".tmp"):
        try:
            os.remove(path)
        except OSError:
            pass


def _lol_report_track(phase):
    """Aus dem League-Watcher, einmal je Sekunde: merkt sich die gameId des
    laufenden Spiels und plant nach dem Ende die Auswertung."""
    if phase == "ChampSelect":
        _lol_report_drop()                      # neues Spiel beginnt: alte Analyse weg
        return
    if phase in LOL_INGAME_PHASES:
        if not _lol_report["current"]:
            try:
                status, s = lcu_get("/lol-gameflow/v1/session")
                gid = ((s or {}).get("gameData") or {}).get("gameId") if status == 200 else None
            except LcuError:
                gid = None
            if gid:
                _lol_report["current"] = gid
                _lol_report_drop(keep_game=gid)
        gid = _lol_report["current"]
        pos = _lol_report["positions"]
        if gid and (not pos or pos.get("gameId") != gid) and not _lol_report["posBusy"] \
                and time.time() >= _lol_report["posNext"]:
            _lol_report.update(posBusy=True, posNext=time.time() + 10.0)

            def capture():
                try:
                    got = _lol_positions_capture(gid)
                    if got:
                        _lol_report["positions"] = got
                except Exception:
                    pass
                finally:
                    _lol_report["posBusy"] = False
            threading.Thread(target=capture, daemon=True).start()
        return
    gid = _lol_report["current"]
    if gid and phase:
        _lol_report["current"] = None
        with _lol_report_lock:
            _lol_report.update(pending=gid, tries=0, next=time.time() + 8.0)


def _lol_report_tick(now):
    with _lol_report_lock:
        gid = _lol_report["pending"]
        if not gid or _lol_report["busy"] or now < _lol_report["next"]:
            return
        _lol_report["busy"] = True
        attempt = _lol_report["tries"]

    def run():
        ok = False
        try:
            data = _lol_report_build(gid, attempt)
            if data:
                _save_json(LOL_MATCH_REPORT_FILE, data)
                with _lol_report_lock:
                    _lol_report.update(data=data, loaded=True)
                ok = True
        except Exception as e:
            report_error("lol-match-report", e)
        finally:
            with _lol_report_lock:
                _lol_report["busy"] = False
                if ok or _lol_report["tries"] + 1 >= LOL_REPORT_TRIES:
                    if _lol_report["pending"] == gid:
                        _lol_report["pending"] = None
                else:
                    _lol_report["tries"] += 1
                    _lol_report["next"] = time.time() + LOL_REPORT_RETRY

    threading.Thread(target=run, daemon=True).start()


def _lol_positions_capture(gid):
    """Rollen aller zehn aus der Live-Client-API (allPlayers[].position) - live
    (2026-10-16) die einzige verlaessliche Quelle; das LCU-Match-Protokoll nennt in
    participants[].timeline.lane z. B. Top-Spieler und Supporter als JUNGLE."""
    players = _live_get("/playerlist")
    if not isinstance(players, list) or not players:
        return None
    champs = _lol_champion_by_name()
    by_champ, by_riot = {}, {}
    for p in players:
        pos = str(p.get("position") or "").upper()
        if pos not in _LOL_POSITIONS:
            continue
        team = {"ORDER": 100, "CHAOS": 200}.get(str(p.get("team") or "").upper())
        cid = champs.get(str(p.get("championName") or "").lower())
        if team and cid:
            by_champ["%d:%d" % (team, cid)] = pos
        rid = str(p.get("riotId") or "")
        if rid and not rid.startswith("#"):
            by_riot[rid.lower()] = pos
    if not by_champ and not by_riot:
        return None                             # z. B. ARAM: keine Positionen
    return {"gameId": gid, "byChamp": by_champ, "byRiot": by_riot}


def _lol_report_build(game_id, attempt=0):
    status, game = lcu_get("/lol-match-history/v1/games/%s" % game_id)
    if status != 200 or not isinstance(game, dict) or not game.get("participants"):
        return None
    me = lol_current_summoner().get("puuid")
    tl = None
    try:
        st2, tl = lcu_get("/lol-match-history/v1/game-timelines/%s" % game_id)
        tl = tl if st2 == 200 and isinstance(tl, dict) and tl.get("frames") else None
    except LcuError:
        tl = None
    if tl is None and attempt < LOL_REPORT_TL_TRIES:
        return None                             # Zeitleiste kommt oft etwas spaeter
    pos = _lol_report["positions"]
    return _lol_report_from_game(game, tl, me, pos if pos and pos.get("gameId") == game_id else None)


_LOL_POSITIONS = ("TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY")
# Gegenstand der Rollen-Quest (stats.roleBoundItem) - live in beiden Teams einheitlich;
# die Botlane bekommt statt eines Platzhalters gleich ihre Stiefel (IDs ab 3000)
# Supporter haben nach erfuellter Quest 2055 (live, Spiel 8014740439, 34 min)
_LOL_ROLE_ITEM = {1220: "TOP", 1209: "JUNGLE", 1206: "MIDDLE", 1208: "UTILITY", 2055: "UTILITY"}
_LOL_SMITE = 11
_LOL_LANE_ROLE = {"TOP": "TOP", "JUNGLE": "JUNGLE", "MIDDLE": "MIDDLE", "MID": "MIDDLE"}
# Gewichte der Note je Rolle: Supporter farmen nicht und machen wenig Schaden,
# dafuer zaehlen Sicht und Kill-Beteiligung mehr
_LOL_RATING_W = {"default": {"kda": .25, "kp": .15, "dpm": .25, "gpm": .15, "cspm": .10, "vpm": .10},
                 "UTILITY": {"kda": .25, "kp": .25, "dpm": .10, "gpm": .05, "cspm": 0.0, "vpm": .35}}
# Kein Einzelwert zaehlt mehr als das 3-Fache des Schnitts (sonst traegt ein Ausreisser die ganze Note)
_LOL_RATIO_CAP = 3.0


def _lol_role(p, pl=None, positions=None):
    """Rolle in drei Stufen: im Spiel gemerkte Position (Live-Client-API), sonst das
    Rollen-Quest-Item, sonst lane/role aus dem Match-Protokoll - dort steht live
    oft JUNGLE fuer Top-Spieler und Supporter, darum zaehlt JUNGLE nur mit Smite."""
    if positions:
        rid = ("%s#%s" % (pl.get("gameName"), pl.get("tagLine"))).lower() if pl and pl.get("gameName") and pl.get("tagLine") else ""
        pos = (positions.get("byRiot") or {}).get(rid) \
            or (positions.get("byChamp") or {}).get("%s:%s" % (p.get("teamId"), p.get("championId")))
        if pos in _LOL_POSITIONS:
            return pos
    try:
        rbi = int((p.get("stats") or {}).get("roleBoundItem") or 0)
    except (TypeError, ValueError):
        rbi = 0
    if rbi in _LOL_ROLE_ITEM:
        return _LOL_ROLE_ITEM[rbi]
    if rbi >= 3000:
        return "BOTTOM"
    if _LOL_SMITE in (p.get("spell1Id"), p.get("spell2Id")):
        return "JUNGLE"
    tl = p.get("timeline") or {}
    lane, role = str(tl.get("lane") or "").upper(), str(tl.get("role") or "").upper()
    if lane in ("BOTTOM", "BOT"):
        return "UTILITY" if "SUPPORT" in role else "BOTTOM"
    if lane == "JUNGLE":
        return None                             # ohne Smite kein Jungler
    return _LOL_LANE_ROLE.get(lane)


def _lol_report_from_game(game, tl, me_puuid, positions=None):
    idents = {i.get("participantId"): (i.get("player") or {}) for i in (game.get("participantIdentities") or [])}
    parts = [p for p in (game.get("participants") or []) if p.get("participantId") in idents]
    me_pid = next((pid for pid, pl in idents.items() if me_puuid and pl.get("puuid") == me_puuid), None)
    teams_seen = sorted({p.get("teamId") for p in parts})
    if me_pid is None or len(teams_seen) != 2:
        return None                             # nur klassische 5-gegen-5-Spiele (kein Arena)
    me_p = next(p for p in parts if p.get("participantId") == me_pid)
    my_team = me_p.get("teamId")
    enemy_team = next(t for t in teams_seen if t != my_team)
    dur = max(60, int(game.get("gameDuration") or 0))
    if dur > 20000:                             # manche Clients liefern Millisekunden
        dur //= 1000
    mins = dur / 60.0
    team_kills, team_dmg = collections.Counter(), collections.Counter()
    for p in parts:
        st = p.get("stats") or {}
        team_kills[p.get("teamId")] += st.get("kills") or 0
        team_dmg[p.get("teamId")] += st.get("totalDamageDealtToChampions") or 0
    players = []
    for p in parts:
        st, pl = p.get("stats") or {}, idents.get(p.get("participantId")) or {}
        k, d, a = st.get("kills") or 0, st.get("deaths") or 0, st.get("assists") or 0
        cs = (st.get("totalMinionsKilled") or 0) + (st.get("neutralMinionsKilled") or 0)
        tid = p.get("teamId")
        gn = pl.get("gameName") or pl.get("summonerName") or ""
        dmg = st.get("totalDamageDealtToChampions") or 0
        players.append({
            "pid": p.get("participantId"), "puuid": pl.get("puuid"),
            "name": ("%s#%s" % (gn, pl.get("tagLine"))) if gn and pl.get("tagLine") else (gn or None),
            "me": p.get("participantId") == me_pid, "ally": tid == my_team, "team": tid,
            "championId": p.get("championId"), "level": st.get("champLevel"), "role": _lol_role(p, pl, positions),
            "kills": k, "deaths": d, "assists": a, "kda": round((k + a) / (d or 1), 2),
            "kp": round((k + a) / team_kills[tid] * 100) if team_kills[tid] else 0,
            "cs": cs, "csMin": round(cs / mins, 1), "gold": st.get("goldEarned") or 0,
            "goldMin": round((st.get("goldEarned") or 0) / mins), "dmg": dmg,
            "dmgMin": round(dmg / mins), "dmgShare": round(dmg / team_dmg[tid] * 100) if team_dmg[tid] else 0,
            "dmgTaken": st.get("totalDamageTaken") or 0, "vision": st.get("visionScore") or 0,
            "visionMin": round((st.get("visionScore") or 0) / mins, 2),
            "wards": st.get("wardsPlaced") or 0, "wardsKilled": st.get("wardsKilled") or 0,
            "controlWards": st.get("visionWardsBoughtInGame") or 0,
            "items": [st.get("item%d" % i) or 0 for i in range(7)],
            "spells": [p.get("spell1Id"), p.get("spell2Id")], "keystone": st.get("perk0"),
            "subStyle": st.get("perkSubStyle"),
            "multi": st.get("largestMultiKill") or 0, "doubles": st.get("doubleKills") or 0,
            "triples": st.get("tripleKills") or 0, "quadras": st.get("quadraKills") or 0,
            "pentas": st.get("pentaKills") or 0, "firstBlood": bool(st.get("firstBloodKill")),
            "turrets": st.get("turretKills") or 0, "win": bool(st.get("win")),
        })
    # Note relativ zur Lobby
    metric = {"kda": lambda x: (x["kills"] + x["assists"]) / (x["deaths"] + 1), "kp": lambda x: x["kp"],
              "dpm": lambda x: x["dmgMin"], "gpm": lambda x: x["goldMin"], "cspm": lambda x: x["csMin"],
              "vpm": lambda x: x["visionMin"]}
    avg = {m: sum(f(x) for x in players) / len(players) for m, f in metric.items()}
    # Sicht gegen dieselbe Rolle: Supporter warden von Berufs wegen mehr - gegen den
    # Lobby-Schnitt wurde live ein Supporter mit 0/9/9 Team-MVP (Sicht 2,1x = 0,74 Punkte)
    vis_by_role = collections.defaultdict(list)
    for x in players:
        if x["role"]:
            vis_by_role[x["role"]].append(x["visionMin"])
    for x in players:
        w = _LOL_RATING_W.get(x["role"]) or _LOL_RATING_W["default"]
        base = dict(avg)
        peers = vis_by_role.get(x["role"]) or []
        if len(peers) >= 2 and sum(peers) > 0:
            base["vpm"] = sum(peers) / len(peers)
        parts_ = [(w[m], min(_LOL_RATIO_CAP, metric[m](x) / base[m])) for m in metric if w[m] and base[m]]
        ws = sum(wt for wt, _ in parts_)
        x["rating"] = round(sum(wt * v for wt, v in parts_) / ws, 2) if ws else None
    ranked = sorted([x for x in players if x["rating"] is not None], key=lambda x: -x["rating"])
    if ranked:
        ranked[0]["mvp"] = "match"
        for t in teams_seen:                    # Team-MVP nur im anderen Team (siehe VALORANT)
            best = next((x for x in ranked if x["team"] == t), None)
            if best and best is not ranked[0]:
                best["mvp"] = "team"
    players.sort(key=lambda x: (not x["ally"], ["TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY", None].index(x["role"])))

    def team_obj(tid):
        t = next((t for t in (game.get("teams") or []) if t.get("teamId") == tid), {}) or {}
        return {"kills": team_kills[tid], "towers": t.get("towerKills") or 0, "inhibs": t.get("inhibitorKills") or 0,
                "dragons": t.get("dragonKills") or 0, "barons": t.get("baronKills") or 0,
                "heralds": t.get("riftHeraldKills") or 0, "grubs": t.get("hordeKills"),
                "firstBlood": bool(t.get("firstBlood")), "firstTower": bool(t.get("firstTower")),
                "firstDragon": bool(t.get("firstDargon") or t.get("firstDragon")), "firstBaron": bool(t.get("firstBaron")),
                "win": str(t.get("win") or "").lower() in ("win", "true")}
    ally_o, enemy_o = team_obj(my_team), team_obj(enemy_team)
    me = next(x for x in players if x["me"])
    result = "win" if me["win"] else "loss"
    if dur < 300 and not ally_o["towers"] and not enemy_o["towers"]:
        result = "remake"

    highlights = []
    if me.get("mvp"):
        highlights.append({"type": "mvp", "kind": me["mvp"]})
    for key, n in (("pentas", 5), ("quadras", 4), ("triples", 3)):
        if me[key]:
            highlights.append({"type": "multi", "n": n, "count": me[key]})
            break
    if me["firstBlood"]:
        highlights.append({"type": "firstblood"})
    if me["dmg"] and me["dmg"] == max(x["dmg"] for x in players):
        highlights.append({"type": "topdamage", "value": me["dmg"]})
    if me["vision"] and me["vision"] == max(x["vision"] for x in players):
        highlights.append({"type": "topvision", "value": me["vision"]})
    if me["cs"] and me["cs"] == max(x["cs"] for x in players):
        highlights.append({"type": "topcs", "value": me["cs"]})
    if me["deaths"] == 0 and mins >= 15:
        highlights.append({"type": "deathless"})

    return {
        "v": 1, "game": "lol", "gameId": game.get("gameId"), "puuid": me_puuid, "createdAt": int(time.time()),
        "queueId": game.get("queueId"), "mode": game.get("gameMode"), "mapId": game.get("mapId"),
        "startedAt": game.get("gameCreation"), "duration": dur, "result": result,
        "score": {"ally": ally_o["kills"], "enemy": enemy_o["kills"]},
        "teams": {"ally": ally_o, "enemy": enemy_o},
        "players": players, "highlights": highlights[:8],
        "timeline": _lol_report_timeline(tl, idents, parts, my_team, me_pid) if tl else None,
    }


def _lol_report_timeline(tl, idents, parts, my_team, me_pid):
    """Je Minute: Goldvorsprung des eigenen Teams, eigenes Gold/CS und was passiert
    ist (Drachen, Baron, Herold, Tuerme, Inhibitoren, eigene Kills/Tode)."""
    team_of = {p.get("participantId"): p.get("teamId") for p in parts}
    out = []
    for f in tl.get("frames") or []:
        pf = f.get("participantFrames") or {}
        ally = enemy = 0
        mine = {}
        for key, v in pf.items():
            try:
                pid = int(v.get("participantId") or key)
            except (TypeError, ValueError):
                continue
            g = v.get("totalGold") or 0
            if team_of.get(pid) == my_team:
                ally += g
            else:
                enemy += g
            if pid == me_pid:
                mine = v
        ev = []
        mk = md = ma = 0
        for e in f.get("events") or []:
            typ = e.get("type")
            if typ == "CHAMPION_KILL":
                if e.get("killerId") == me_pid:
                    mk += 1
                if e.get("victimId") == me_pid:
                    md += 1
                if me_pid in (e.get("assistingParticipantIds") or []):
                    ma += 1
            elif typ == "ELITE_MONSTER_KILL":
                mt = str(e.get("monsterType") or "").upper()
                kind = {"DRAGON": "dragon", "BARON_NASHOR": "baron", "RIFTHERALD": "herald", "HORDE": "grub"}.get(mt)
                # killerTeamId fehlt im LCU (live immer None) -> Team des Killers;
                # killerId 0 / unbekannt: gar nicht zuordnen statt "Gegner"
                killer_team = e.get("killerTeamId") or team_of.get(e.get("killerId"))
                if kind and killer_team in (100, 200):
                    ev.append({"t": kind, "side": "ally" if killer_team == my_team else "enemy"})
            elif typ == "BUILDING_KILL":
                kind = {"TOWER_BUILDING": "tower", "INHIBITOR_BUILDING": "inhib"}.get(str(e.get("buildingType") or ""))
                lost_team = e.get("teamId")
                if kind and lost_team:
                    ev.append({"t": kind, "side": "enemy" if lost_team == my_team else "ally"})
        row = {"m": int(round((f.get("timestamp") or 0) / 60000.0)), "lead": ally - enemy,
               "gold": mine.get("totalGold") or 0,
               "cs": (mine.get("minionsKilled") or 0) + (mine.get("jungleMinionsKilled") or 0),
               "lvl": mine.get("level") or 0, "k": mk, "d": md, "a": ma, "ev": ev}
        # Der letzte Frame ist das Spielende (live 34:00 und 34:25 -> zweimal "34"):
        # in dieselbe Minute zusammenfassen, Stand = der spaetere
        if out and row["m"] <= out[-1]["m"]:
            prev = out[-1]
            for key in ("k", "d", "a"):
                row[key] += prev[key]
            row["ev"] = prev["ev"] + row["ev"]
            row["m"] = prev["m"]
            out[-1] = row
        else:
            out.append(row)
    return out


# ---- Champion-Katalog (Name -> numerische ID, für Portraits) ----
# Die Live-Client-API unten kennt nur Champion-NAMEN, keine IDs — Community
# Dragon (Riots eigenes, öffentliches CDN für Spieldaten-Assets, kein Login
# nötig) liefert einmal täglich die Zuordnung, daraus baut sich dann die
# Portrait-URL (".../champion/{id}/splash-art/centered").

CHAMPION_SUMMARY_URL = ("https://raw.communitydragon.org/latest/plugins/"
                        "rcp-be-lol-game-data/global/default/v1/champion-summary.json")
_lol_champs = {"ts": 0.0, "byName": {}, "byId": {}, "byAlias": {}}


def _lol_champion_catalog():
    now = time.time()
    if now - _lol_champs["ts"] < 86400 and _lol_champs["byName"]:
        return _lol_champs
    try:
        # Ohne Browser-User-Agent antwortet Community Dragon mit 403 (blockt den
        # Standard-urllib-Header) — gleicher Trick wie beim VALORANT-Riot-Client oben.
        status, j = _http(CHAMPION_SUMMARY_URL,
                          {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"},
                          timeout=10)
        if status == 200 and isinstance(j, list):
            # Manche Einträge sind Spielmodus-Varianten desselben Namens (z. B.
            # Arena) mit einer zusätzlichen, viel grösseren ID — bei doppeltem
            # Namen gewinnt darum immer die kleinere (die "echte") ID.
            by_name, display, by_alias = {}, {}, {}
            for c in j:
                name, cid = c.get("name"), c.get("id")
                if not name or not isinstance(cid, int) or cid < 0:
                    continue
                alias = str(c.get("alias") or "").lower()
                if alias and (alias not in by_alias or cid < by_alias[alias]):
                    by_alias[alias] = cid      # "MonkeyKing" - unabhaengig von der Spielsprache
                key = name.lower()
                if key not in by_name or cid < by_name[key]:
                    by_name[key] = cid
                    display[key] = name        # Original-Schreibweise ("Kai'Sa", "Dr. Mundo", ...)
            by_id = {cid: display[key] for key, cid in by_name.items()}
            _lol_champs.update({"byName": by_name, "byId": by_id, "byAlias": by_alias, "ts": now})
    except Exception:
        pass
    return _lol_champs


def _lol_champion_by_name():
    return _lol_champion_catalog()["byName"]


def lol_champion_list():
    cat = _lol_champion_catalog()
    champs = [{"id": cid, "name": name} for cid, name in cat["byId"].items()]
    champs.sort(key=lambda c: c["name"])
    return {"ok": True, "champions": champs}


# ---- Champion Mastery (nur die eigene — die LCU gibt Mastery-Werte anderer
# Spieler grundsätzlich nicht her, das bräuchte den offiziellen Riot-API-Key) ----

def lol_champion_mastery(champion_id):
    if not champion_id:
        return None
    try:
        status, j = lcu_get("/lol-champion-mastery/v1/local-player/champion-mastery/%s" % champion_id)
    except LcuError:
        return None
    if status != 200 or not j:
        return None
    return {"level": j.get("championLevel"), "points": j.get("championPoints")}


# ---- Live-Daten während einer laufenden Partie (Port 2999, ohne Auth) ----
# Komplett unabhängig von der LCU: Diese API gibt es nur, solange eine Partie
# WIRKLICH läuft, dafür ganz ohne Anmeldung — jedes Programm auf dem PC darf
# sie während eines Matches abfragen (macht z. B. auch der Spiel-Client selbst
# für manche Overlays).

LIVE_URL = "https://127.0.0.1:2999/liveclientdata"


def _live_get(path):
    try:
        status, j = _http(LIVE_URL + path, {}, timeout=4, local_unverified=True)
    except Exception:
        return None
    return j if status == 200 else None


def _lol_live_puuid_map():
    """championId -> puuid, direkt aus der Gameflow-Sitzung. Zuverlaessiger als
    der Namens-Abgleich ueber die Live-Client-API: klappt auch bei Leerzeichen/
    Sonderzeichen im Namen (das liess vorher manche echten Spieler ohne Rang
    dastehen) und liefert sogar fuer Bots eine puuid."""
    try:
        status, j = lcu_get("/lol-gameflow/v1/session")
    except LcuError:
        return {}
    if status != 200 or not j:
        return {}
    sels = (j.get("gameData") or {}).get("playerChampionSelections") or []
    return {s.get("championId"): s.get("puuid") for s in sels if s.get("championId") and s.get("puuid")}


def _lol_live_squad_map():
    """puuid -> Arena-Teilteam-ID (teamParticipantId, meist 3 Spieler je Team).
    Die Live-Client-API kennt fuer Arena nur die zwei technischen Alt-Teams
    ORDER/CHAOS (Restbestand der 2-Team-Engine) — die tatsaechliche Gruppierung
    in kleine Teams steht nur in der Gameflow-Sitzung. Team-Groessen koennen je
    nach Arena-Variante wechseln (2er, 3er, ...), daher keine feste Zahl hier."""
    try:
        status, j = lcu_get("/lol-gameflow/v1/session")
    except LcuError:
        return {}
    if status != 200 or not j:
        return {}
    game_data = j.get("gameData") or {}
    out = {}
    for entry in (game_data.get("teamOne") or []) + (game_data.get("teamTwo") or []):
        puuid, tid = entry.get("puuid"), entry.get("teamParticipantId")
        if puuid and tid is not None and puuid not in out:
            out[puuid] = tid
    return out


def lol_live_game():
    active = _live_get("/activeplayer")
    players = _live_get("/playerlist")
    if active is None or players is None:
        return {"ok": False, "error": "Keine laufende Partie erreichbar."}

    # Beobachtet in Arena: die Live-Client-API liefert denselben Spieler
    # (identischer riotId + Champion) manchmal doppelt in derselben Antwort.
    # Ohne Entduplizierung baute die Seite bei jedem Poll eine weitere
    # Geisterkarte für genau diesen Spieler.
    seen, deduped = set(), []
    for p in players:
        key = (p.get("riotId") or "", p.get("championName") or "")
        if key in seen:
            continue
        seen.add(key)
        deduped.append(p)
    players = deduped

    me_id = active.get("riotId") or active.get("summonerName")
    champs = _lol_champion_by_name()
    puuid_by_champ = _lol_live_puuid_map()
    # Arena ("Cherry") hat mehr als zwei Teams — nur dort überhaupt nach der
    # Teilteam-Zuordnung fragen, das ist ein zusätzlicher LCU-Aufruf.
    stats = _live_get("/gamestats") or {}
    is_arena = stats.get("gameMode") == "CHERRY"
    squads = _lol_live_squad_map() if is_arena else {}

    # "isBot" aus der Live-Client-API ist NICHT verlässlich — echte Spieler mit
    # verstecktem Namen ("privater Modus") kommen genauso mit riotId "#" und
    # isBot=false daher wie tatsächliche Bots. Die Gameflow-Sitzung kennt aber
    # in beiden Fällen die puuid; darum wird der Rang IMMER versucht (fehlt er
    # wirklich, bleibt die Kachel bei "Unranked" — kein Sonderfall nötig).
    puuids = [puuid_by_champ.get(champs.get((p.get("championName") or "").lower()))
             for p in (players or [])]
    puuids = [pu for pu in puuids if pu]
    ranks = dict(zip(puuids, _pool.map(lol_ranked, puuids))) if puuids else {}

    out = []
    for p in players or []:
        sc = p.get("scores") or {}
        is_bot = bool(p.get("isBot"))
        champ_name = p.get("championName")
        champ_id = champs.get((champ_name or "").lower())
        riot_id = p.get("riotId") or ""
        hidden = not riot_id or riot_id == "#"
        if is_bot:
            pid = (champ_name or "Bot") + " (Bot)"
        elif hidden:
            # Name versteckt (Bot oder private Anzeige) — Riot liefert hier meist
            # den Champion-Namen als Platzhalter, das reicht als Anzeige.
            pid = p.get("summonerName") or champ_name or "Unbekannt"
        else:
            pid = riot_id
        puuid = puuid_by_champ.get(champ_id)
        r = ranks.get(puuid) or {}
        out.append({
            "name": pid, "puuid": puuid, "champion": champ_name, "isBot": is_bot,
            "championId": champ_id,
            "team": p.get("team"), "position": (p.get("position") or "").upper() or None,
            "level": p.get("level"), "isDead": bool(p.get("isDead")),
            "kills": sc.get("kills"), "deaths": sc.get("deaths"),
            "assists": sc.get("assists"), "cs": sc.get("creepScore"),
            "me": (not hidden) and riot_id == me_id,
            "rankSolo": r.get("RANKED_SOLO_5x5"), "rankFlex": r.get("RANKED_FLEX_SR"),
            "squad": squads.get(puuid) if is_arena else None,
        })
    my_champ_id = next((p["championId"] for p in out if p["me"]), None)
    # gameTime (Sekunden) und gameMode für den Kopf der Ansicht (Spieluhr, Kartenname)
    return {"ok": True, "players": out, "gold": active.get("currentGold"),
            "level": active.get("level"), "myMastery": lol_champion_mastery(my_champ_id),
            "arena": is_arena, "gameTime": stats.get("gameTime"), "gameMode": stats.get("gameMode")}


# ---- Spiel-Overlay fuer League: Summoner-Spell-Timer der Gegner (2.7.2-dev1) ----
# Wie bei Blitz: oben rechts die 5 Gegner mit ihren beiden Summoner Spells. Ein Klick auf einen
# Spell startet dessen Cooldown (Flash gesehen -> klicken), das Overlay zaehlt herunter und zeigt,
# wann er wieder da ist. Riot verraet den Einsatz eines Spells nirgends - der Klick ist die Quelle.
# Daten: Live Client Data API (Port 2999, /allgamedata, hoechstens 1x je LOL_OVL_FETCH) - Gegner,
# Spells, Items (Ionische Stiefel = Summoner Spell Haste) und die Spielzeit. Timer laufen in
# SPIELZEIT (gameTime), nicht in Echtzeit; gespeichert hier im Dienst (ueberlebt einen
# Overlay-Neustart), das Overlay rechnet die Spielzeit zwischen zwei Abfragen selbst weiter.
# Nicht sichtbar: die Rune "Kosmische Einsicht" (+18 Haste) - die Live-API nennt bei anderen
# Spielern nur Schluesselrune und Baeume. Timer mit dieser Rune laufen darum etwas zu lang.
LOL_OVL_FETCH = 1.0             # so alt darf /allgamedata sein
LOL_OVL_FAIL = 3.0              # nach einem Fehlschlag so lange nicht erneut fragen
LOL_OVL_PREVIEW = 25.0          # Vorschau-Dauer (Sekunden)
LOL_OVL_HOLD = 10.0             # so lange haelt der Dienst den letzten Stand, wenn /allgamedata mal nicht antwortet
                                # (bis 2.7.2-dev2 verschwand das Fenster samt Timern bei jedem Aussetzer fuer 3 s)
LOL_ULT_MIN_CD = 20.0           # kuerzere Ultimates (Jayce, Elise, Udyr ...) lohnen keinen Timer
LOL_ITEMS_URL = ("https://raw.communitydragon.org/latest/plugins/rcp-be-lol-game-data/"
                 "global/default/v1/items.json")
LOL_CHAMP_URL = ("https://raw.communitydragon.org/latest/plugins/rcp-be-lol-game-data/"
                 "global/default/v1/champions/%d.json")
LOL_GAME_EXE = LOL_GAME_PROC
# Summoner Spell Haste aus Items (Werte aus Data Dragon 16.23, Stand 2026-12-04)
LOL_SSH_ITEMS = {3158: 10, 3171: 20, 223158: 10}
# Interne Namen aus rawDisplayName ("GeneratedTip_SummonerSpell_SummonerFlash_DisplayName") -> Spell-ID
LOL_SPELL_KEYS = {"SummonerBoost": 1, "SummonerExhaust": 3, "SummonerFlash": 4, "SummonerHaste": 6,
                  "SummonerHeal": 7, "SummonerSmite": 11, "SummonerTeleport": 12, "SummonerMana": 13,
                  "SummonerDot": 14, "SummonerBarrier": 21, "SummonerSnowball": 32,
                  "SummonerSnowURFSnowball_Mark": 39, "SummonerCherryHold": 2201, "SummonerCherryFlash": 2202}
# Rueckfall ohne CommunityDragon (Sekunden, ohne Haste)
LOL_SPELL_CD = {1: 240, 3: 240, 4: 300, 6: 240, 7: 240, 11: 90, 12: 300, 13: 240, 14: 180, 21: 180,
                32: 80, 39: 80}
# Smite: zwei Ladungen, der Datenwert (15 s) ist nur der Abstand zwischen zwei Einsaetzen
LOL_SPELL_CD_FIX = {11: 90}
LOL_POS_ORDER = {"TOP": 0, "JUNGLE": 1, "MIDDLE": 2, "BOTTOM": 3, "UTILITY": 4}
LOL_SPELLS_URL = ("https://raw.communitydragon.org/latest/plugins/rcp-be-lol-game-data/"
                  "global/default/v1/summoner-spells.json")
LOL_CD_ASSETS = "https://raw.communitydragon.org/latest/plugins/rcp-be-lol-game-data/global/default/"
_lol_spells = {"ts": 0.0, "byId": {}, "busy": False}
# Item-Haste aus den Item-Texten von CommunityDragon: id -> (Summoner Spell Haste, Ability Haste, Ultimate Haste)
_lol_items = {"ts": 0.0, "byId": {}, "busy": False}
_lol_ults = {}                  # Champion-ID -> {"cds": [...], "icon": url} oder {"fail": Zeit}
_lol_ults_busy = set()
_lol_ovl = {"id": None, "timers": {}, "data": None, "ts": 0.0, "failAt": 0.0, "lastGt": None,
            "preview": {}, "names": set()}
_lol_ovl_lock = threading.Lock()


def _lol_spell_catalog():
    """id -> {name, cd, icon} aus CommunityDragon, einmal am Tag im Hintergrund."""
    now = time.time()
    if (now - _lol_spells["ts"] < 86400 and _lol_spells["byId"]) or _lol_spells["busy"]:
        return _lol_spells["byId"]
    if _lol_spells["byId"] and now - _lol_spells["ts"] < 600:
        return _lol_spells["byId"]
    _lol_spells["busy"] = True

    def run():
        try:
            status, j = _http(LOL_SPELLS_URL, {"User-Agent": _IMG_UA}, timeout=10)
            if status == 200 and isinstance(j, list):
                out = {}
                for sp in j:
                    sid = sp.get("id")
                    if not isinstance(sid, int) or sid <= 0 or sid >= 100000:
                        continue
                    path = str(sp.get("iconPath") or "")
                    icon = (LOL_CD_ASSETS + re.sub(r"(?i)^/lol-game-data/assets/", "", path).lower()) if path else None
                    cd = sp.get("cooldown")
                    out[sid] = {"name": sp.get("name") or "", "icon": icon,
                                "cd": float(cd) if isinstance(cd, (int, float)) and cd > 0 else None}
                if out:
                    _lol_spells["byId"] = out
            _lol_spells["ts"] = time.time()
        except Exception:
            _lol_spells["ts"] = time.time() - 86400 + 600       # in 10 Minuten noch einmal
        finally:
            _lol_spells["busy"] = False

    threading.Thread(target=run, daemon=True).start()
    return _lol_spells["byId"]


def _lol_spell_id(sp):
    raw = str((sp or {}).get("rawDisplayName") or "")
    m = re.search(r"SummonerSpell_(.+?)_DisplayName", raw)
    key = m.group(1) if m else ""
    if key in LOL_SPELL_KEYS:
        return LOL_SPELL_KEYS[key]
    if "Teleport" in key:            # S12_SummonerTeleportUpgrade ("Entfesselter Teleport")
        return 12
    if key.startswith("SummonerSmite"):
        return 11
    name = str((sp or {}).get("displayName") or "").strip().lower()
    for sid, info in _lol_spell_catalog().items():
        if name and (info.get("name") or "").lower() == name:
            return sid
    return None


def _lol_spell_base_cd(sid):
    if sid in LOL_SPELL_CD_FIX:
        return float(LOL_SPELL_CD_FIX[sid])
    info = _lol_spell_catalog().get(sid) or {}
    return info.get("cd") or (float(LOL_SPELL_CD[sid]) if sid in LOL_SPELL_CD else None)


def _lol_item_catalog():
    """Haste-Werte je Item (einmal am Tag im Hintergrund). Ability Haste steht im <stats>-Block,
    Ultimate- und Summoner-Spell-Haste im Passiv-Text ("Gain 20 Ultimate Ability Haste")."""
    now = time.time()
    if (now - _lol_items["ts"] < 86400 and _lol_items["byId"]) or _lol_items["busy"]:
        return _lol_items["byId"]
    if now - _lol_items["ts"] < 600:
        return _lol_items["byId"]
    _lol_items["busy"] = True

    def num(rx, text):
        return sum(int(x) for x in re.findall(rx, text))

    def run():
        try:
            status, j = _http(LOL_ITEMS_URL, {"User-Agent": _IMG_UA}, timeout=10)
            if status == 200 and isinstance(j, list):
                out = {}
                for it in j:
                    iid, desc = it.get("id"), str(it.get("description") or "")
                    if not isinstance(iid, int):
                        continue
                    st = re.search(r"<stats>(.*?)</stats>", desc, re.S)
                    ah = num(r"<attention>\s*(\d+)</attention>\s*Ability Haste", st.group(1)) if st else 0
                    uah = num(r"Gain (\d+) Ultimate (?:Ability )?Haste", desc)
                    ssh = num(r"Gain (\d+) Summoner Spell Haste", desc)
                    if ah or uah or ssh:
                        out[iid] = (ssh, ah, uah)
                if out:
                    _lol_items["byId"] = out
            _lol_items["ts"] = time.time()
        except Exception:
            _lol_items["ts"] = time.time() - 86400 + 600
        finally:
            _lol_items["busy"] = False

    threading.Thread(target=run, daemon=True).start()
    return _lol_items["byId"]


def _lol_haste(items):
    """(Summoner Spell Haste, Ability Haste, Ultimate Haste) aus den sichtbaren Items."""
    cat = _lol_item_catalog()
    ssh = ah = uah = 0
    for it in items or []:
        try:
            iid = int(it.get("itemID"))
        except (TypeError, ValueError, AttributeError):
            continue
        h = cat.get(iid)
        if h:
            ssh, ah, uah = ssh + h[0], ah + h[1], uah + h[2]
        else:
            ssh += LOL_SSH_ITEMS.get(iid, 0)       # Rueckfall, solange der Katalog fehlt
    return ssh, ah, uah


def _lol_champ_id(raw_name, name):
    cat = _lol_champion_catalog()
    alias = re.sub(r"^game_character_displayname_", "", str(raw_name or ""), flags=re.I).lower()
    return cat.get("byAlias", {}).get(alias) or cat["byName"].get(str(name or "").lower())


def _lol_ult_info(cid):
    """Cooldowns je Stufe + Symbol der Ultimate (CommunityDragon, je Champion einmal im Hintergrund)."""
    if not cid:
        return None
    info = _lol_ults.get(cid)
    if info and "cds" in info:
        return info
    if (info and time.time() - info.get("fail", 0) < 600) or cid in _lol_ults_busy:
        return None
    _lol_ults_busy.add(cid)

    def run():
        try:
            status, j = _http(LOL_CHAMP_URL % cid, {"User-Agent": _IMG_UA}, timeout=10)
            sp = (j.get("spells") or [None] * 4)[3] if status == 200 and isinstance(j, dict) else None
            cds = [float(x) for x in (sp or {}).get("cooldownCoefficients") or [] if isinstance(x, (int, float))]
            if not cds:
                raise ValueError("keine Cooldowns")
            path = str(sp.get("abilityIconPath") or "")
            icon = (LOL_CD_ASSETS + re.sub(r"(?i)^/lol-game-data/assets/", "", path).lower()) if path else None
            _lol_ults[cid] = {"cds": cds[:3], "icon": icon}
        except Exception:
            _lol_ults[cid] = {"fail": time.time()}
        finally:
            _lol_ults_busy.discard(cid)

    threading.Thread(target=run, daemon=True).start()
    return None


def _lol_ult_view(cid, level, haste, end):
    """Dritter "Spell" je Gegner: die Ultimate. Stufe aus dem Level geschaetzt (6/11/16), Haste aus Items -
    Runen wie Ultimate Hunter sind fuer Gegner nicht sichtbar (Timer dann etwas zu lang)."""
    info = _lol_ult_info(cid)
    if not info:
        return None
    lv = level if isinstance(level, int) else 0
    rank = 3 if lv >= 16 else 2 if lv >= 11 else 1 if lv >= 6 else 0
    base = info["cds"][min(rank, len(info["cds"])) - 1] if rank else None
    if rank and (not base or base < LOL_ULT_MIN_CD):
        return None
    return {"slot": 3, "ult": True, "name": "R", "img": _ovl_img(info["icon"]) if info.get("icon") else None,
            "cd": round(base * 100.0 / (100.0 + haste), 1) if base else None, "end": end if rank else None,
            "locked": not rank}


def _lol_champ_img(raw_name, name):
    cid = _lol_champ_id(raw_name, name)
    return _ovl_img("https://cdn.communitydragon.org/latest/champion/%d/square" % cid) if cid else None


def _lol_spell_view(sid, haste, slot, end):
    base = _lol_spell_base_cd(sid) if sid else None
    info = _lol_spell_catalog().get(sid) or {}
    return {"slot": slot, "id": sid, "name": info.get("name") or "",
            "img": _ovl_img(info["icon"]) if info.get("icon") else None,
            "cd": round(base * 100.0 / (100.0 + haste), 1) if base else None, "end": end}


def _lol_ovl_build(j, now):
    """Gegnerliste fuers Overlay aus /allgamedata (oder None, wenn nichts Sinnvolles da ist)."""
    gd = j.get("gameData") or {}
    if gd.get("gameMode") == "CHERRY":
        return None                  # Arena: viele kleine Teams, Flash ohne Cooldown - nichts zu zaehlen
    gt = gd.get("gameTime")
    if not isinstance(gt, (int, float)):
        return None
    active = j.get("activePlayer") or {}
    me = active.get("riotId") or active.get("summonerName")
    players = [p for p in (j.get("allPlayers") or []) if isinstance(p, dict)]
    if not me or not players:
        return None                  # Zuschauer-Modus: kein eigener Spieler
    mine = next((p.get("team") for p in players if me in (p.get("riotId"), p.get("summonerName"))), None)
    if not mine:
        return None
    # Neue Partie nur, wenn die Spielzeit deutlich zurueckspringt oder kaum noch jemand von vorher dabei ist.
    # Bis 2.7.2-dev2 loeschte JEDE Aenderung an Team/Champion/Riot-ID aller 10 Spieler alle Timer (z. B. wenn ein
    # Name erst spaeter geliefert wird) - und die Timer hingen am Champion-Namen.
    names = {str(p.get("riotId") or p.get("summonerName") or "") for p in players} - {""}
    with _lol_ovl_lock:
        last, prev = _lol_ovl["lastGt"], _lol_ovl["names"]
        new_game = (_lol_ovl["id"] is None or (last is not None and gt + 30 < last)
                    or (prev and names and len(prev & names) * 2 < min(len(prev), len(names))))
        if new_game:
            sig = hashlib.sha256(json.dumps(sorted(names) + [round(gt)]).encode("utf-8")).hexdigest()[:16]
            _lol_ovl.update(id=sig, timers={})
        sig = _lol_ovl["id"]
        _lol_ovl["lastGt"], _lol_ovl["names"] = gt, names or prev
        timers = {k: v for k, v in _lol_ovl["timers"].items() if v > gt - 60}
        _lol_ovl["timers"] = timers
    enemies, seen = [], {}
    for p in players:
        if p.get("team") == mine:
            continue
        base_key = str(p.get("riotId") or p.get("summonerName") or "") or str(p.get("rawChampionName") or
                                                                             p.get("championName"))
        seen[base_key] = seen.get(base_key, 0) + 1
        key = base_key if seen[base_key] == 1 else "%s|%d" % (base_key, seen[base_key])
        ssh, ah, uah = _lol_haste(p.get("items"))
        sps = p.get("summonerSpells") or {}
        spells = []
        for slot, name in ((1, "summonerSpellOne"), (2, "summonerSpellTwo")):
            sid = _lol_spell_id(sps.get(name))
            spells.append(_lol_spell_view(sid, ssh, slot, timers.get("%s#%d" % (key, slot))))
        ult = _lol_ult_view(_lol_champ_id(p.get("rawChampionName"), p.get("championName")), p.get("level"),
                            ah + uah, timers.get("%s#3" % key))
        if ult:
            spells.append(ult)
        dead = bool(p.get("isDead"))
        rt = p.get("respawnTimer")
        enemies.append({"key": key, "champ": p.get("championName") or "",
                        "img": _lol_champ_img(p.get("rawChampionName"), p.get("championName")),
                        "level": p.get("level"), "dead": dead, "haste": ssh,
                        "respawnAt": round(gt + rt, 1) if dead and isinstance(rt, (int, float)) and rt > 0 else None,
                        "pos": str(p.get("position") or "").upper(), "spells": spells})
    if not enemies:
        return None
    if all(e["pos"] in LOL_POS_ORDER for e in enemies):
        enemies.sort(key=lambda e: LOL_POS_ORDER[e["pos"]])
    return {"id": sig, "gameTime": round(gt, 2), "at": now, "mode": gd.get("gameMode"), "enemies": enemies}


def lol_ovl_state():
    """Fuer /api/ovl/state - None, solange keine League-Partie laeuft."""
    now = time.time()
    if not _image_running(LOL_GAME_EXE):
        _lol_ovl.update(data=None, ts=0.0)
        return None
    if _lol_ovl["data"] is not None and now - _lol_ovl["ts"] < LOL_OVL_FETCH:
        data = _lol_ovl["data"]
        with _lol_ovl_lock:              # ein Klick soll nicht bis zur naechsten Abfrage warten
            for e in data["enemies"]:
                for sp in e["spells"]:
                    sp["end"] = _lol_ovl["timers"].get("%s#%d" % (e["key"], sp["slot"]))
        return data
    if now - _lol_ovl["failAt"] < LOL_OVL_FAIL:
        return _lol_ovl_held(now)
    try:
        status, j = _http(LIVE_URL + "/allgamedata", {}, timeout=2, local_unverified=True)
    except Exception:
        status, j = 0, None
    data = _lol_ovl_build(j, now) if status == 200 and isinstance(j, dict) else None
    if data is None:
        _lol_ovl.update(failAt=now)
        return _lol_ovl_held(now)
    _lol_ovl.update(data=data, ts=now, failAt=0.0)
    return data


def _lol_ovl_held(now):
    """Letzter guter Stand mit weitergezaehlter Spielzeit - ein kurzer Aussetzer der Live-API (Ladespitzen,
    Timeout) laesst das Fenster und die Timer nicht mehr verschwinden."""
    data = _lol_ovl["data"]
    if data is None or now - _lol_ovl["ts"] > LOL_OVL_HOLD:
        _lol_ovl.update(data=None, ts=0.0)
        return None
    out = dict(data, gameTime=round(data["gameTime"] + (now - data["at"]), 2), at=now)
    with _lol_ovl_lock:
        for e in out["enemies"]:
            for sp in e["spells"]:
                sp["end"] = _lol_ovl["timers"].get("%s#%d" % (e["key"], sp["slot"]))
    return out


def lol_ovl_spell(body):
    """Klick im Overlay: Timer setzen ("end" = Spielzeit, wann der Spell wieder da ist) oder loeschen."""
    mid, key, slot, end = body.get("id"), str(body.get("key") or ""), body.get("slot"), body.get("end")
    if slot not in (1, 2, 3) or not key:
        return {"ok": False, "error": "bad"}
    preview = isinstance(mid, str) and mid.startswith("preview")
    with _lol_ovl_lock:
        if preview:
            timers = _lol_ovl["preview"]
        elif mid == _lol_ovl["id"]:
            timers = _lol_ovl["timers"]
        else:
            return {"ok": False, "error": "stale"}
        tkey = "%s#%d" % (key, slot)
        if end is None:
            timers.pop(tkey, None)
            return {"ok": True}
        if not isinstance(end, (int, float)) or isinstance(end, bool) or not 0 < end < 6 * 3600:
            return {"ok": False, "error": "bad"}
        timers[tkey] = round(float(end), 2)
    if not preview:
        record_feature("lol_ult_timer" if slot == 3 else "lol_spell_timer")
    return {"ok": True}


# Vorschau: fuenf Beispiel-Gegner, einer mit laufendem Flash - Klicks funktionieren wie im Spiel
_LOL_SAMPLE = ((122, "Darius", 11, (4, 12), 0), (64, "Lee Sin", 10, (4, 11), 0), (103, "Ahri", 12, (4, 14), 0),
               (222, "Jinx", 11, (4, 7), 10), (412, "Thresh", 9, (4, 3), 0))


def _lol_ovl_preview_start():
    now = time.time()
    _lol_champion_catalog()
    _lol_spell_catalog()
    for cid, *_ in _LOL_SAMPLE:
        _lol_ult_info(cid)
    with _lol_ovl_lock:
        _lol_ovl["preview"] = {"Darius#1": 600.0 + 187.0, "Thresh#1": 600.0 + 9.0, "Ahri#3": 600.0 + 64.0}
    _ovl["previewLolAt"] = now


def _lol_ovl_preview_data(now):
    gt = 600.0 + (now - _ovl["previewLolAt"])
    with _lol_ovl_lock:
        timers = dict(_lol_ovl["preview"])
    enemies = []
    for cid, name, level, spells, haste in _LOL_SAMPLE:
        img = _ovl_img("https://cdn.communitydragon.org/latest/champion/%d/square" % cid)
        sps = [_lol_spell_view(sid, haste, i + 1, timers.get("%s#%d" % (name, i + 1))) for i, sid in enumerate(spells)]
        ult = _lol_ult_view(cid, level, 0, timers.get("%s#3" % name))
        if ult:
            sps.append(ult)
        enemies.append({"key": name, "champ": name, "img": img, "level": level, "haste": haste,
                        "dead": name == "Lee Sin", "respawnAt": 600.0 + 14 if name == "Lee Sin" else None,
                        "pos": "", "spells": sps})
    return {"id": "preview-%d" % int(_ovl["previewLolAt"]), "gameTime": round(gt, 2), "at": now,
            "mode": "CLASSIC", "enemies": enemies, "preview": True}


# ---- Begegnungen (eigenes League-Konto) ----
# Gleiches Prinzip wie bei VALORANT oben (siehe encounters_record), aber in
# einer eigenen Datei und mit einer eigenen "Wer bin ich" — die LCU kennt kein
# get_auth()/Lockfile, die puuid kommt hier von lol_current_summoner(). Statt
# einer Karte (die es bei League nicht gibt) wird die Warteschlange notiert.

LOL_ENCOUNTERS_FILE = os.path.join(DATA_DIR, "vry_lol_encounters.json")
_lol_enc_lock = threading.Lock()
LOL_ENC_LOG_MAX = 20


def _lol_enc_account():
    me = lol_current_summoner().get("puuid")
    root = _load_json(LOL_ENCOUNTERS_FILE)
    acc = root.get(me)
    if not isinstance(acc, dict):
        acc = {"players": {}, "matches": []}
        root[me] = acc
    acc.setdefault("players", {})
    acc.setdefault("matches", [])
    return root, acc, me


def lol_encounters_for(puuids):
    try:
        with _lol_enc_lock:
            _, acc, _ = _lol_enc_account()
            out = {p: acc["players"][p] for p in puuids if p in acc["players"]}
        return {"ok": True, "players": out}
    except LcuError as e:
        return {"ok": False, "error": str(e), "players": {}}


def lol_encounters_record(match_id, players, meta=None):
    if not match_id or not isinstance(players, list):
        return {"ok": False, "error": "match_id oder Spielerliste fehlt."}
    meta = meta or {}
    try:
        with _lol_enc_lock:
            root, acc, me = _lol_enc_account()
            if match_id in acc["matches"]:
                return {"ok": True, "skipped": True}
            acc["matches"].append(match_id)
            acc["matches"] = acc["matches"][-400:]
            now = int(time.time())
            for p in players:
                pid = p.get("puuid")
                if not pid or pid == me:
                    continue
                e = acc["players"].setdefault(pid, {"games": 0, "ally": 0, "enemy": 0})
                e["games"] = e.get("games", 0) + 1
                ally = bool(p.get("ally"))
                if ally:
                    e["ally"] = e.get("ally", 0) + 1
                else:
                    e["enemy"] = e.get("enemy", 0) + 1
                if p.get("name"):
                    e["name"] = p["name"]
                e["last"] = now
                entry = {"t": now, "a": 1 if ally else 0}
                if meta.get("queue"):
                    entry["q"] = meta["queue"]
                log = e.setdefault("log", [])
                log.append(entry)
                e["log"] = log[-LOL_ENC_LOG_MAX:]
            _save_json(LOL_ENCOUNTERS_FILE, root)
        return {"ok": True}
    except LcuError as e:
        return {"ok": False, "error": str(e)}


_lol_enc_seen = {"match": None}


def _lol_record_encounter_now():
    """Begegnungen der laufenden Partie zaehlen — ganz ohne offene Seite,
    genau wie record_encounter_now() bei VALORANT. Braucht sowohl die
    Gameflow-Sitzung (fuer eine stabile gameId) als auch die Live-Client-API
    (fuer das tatsaechliche Team-Ergebnis), darum erst ab INGAME sinnvoll."""
    try:
        status, gf = lcu_get("/lol-gameflow/v1/session")
    except LcuError:
        return False
    if status != 200 or not gf:
        return False
    game_data = gf.get("gameData") or {}
    game_id = game_data.get("gameId")
    if not game_id:
        return False

    _notify_match_tracked_once("league", game_id)

    if _lol_enc_seen["match"] == game_id:
        return False

    live = lol_live_game()
    if not live.get("ok"):
        return False
    my_team = next((p.get("team") for p in live["players"] if p.get("me")), None)
    players = [{"puuid": p["puuid"],
                "ally": (p.get("team") == my_team) if my_team else True,
                "name": p.get("name")}
               for p in live["players"] if p.get("puuid") and not p.get("me")]
    if not players:
        return False

    queue_id = (game_data.get("queue") or {}).get("id")
    queue_name = _lol_queue_catalog()["map"].get(queue_id) if queue_id else None
    res = lol_encounters_record(str(game_id), players, {"queue": queue_name})
    _lol_enc_seen["match"] = game_id
    return bool(res.get("ok")) and not res.get("skipped")


# ============================ Online-Status (wie Deceive) ============================
# Seit 2.6.3: im Riot-Chat offline (oder "Mobil") erscheinen, Freundesliste und Chat bleiben nutzbar.
# Verfahren wie Deceive (github.com/molenzwiebel/Deceive, GPL - kein Code uebernommen, nur die Idee):
#  1. Wir starten den Riot Client mit --client-config-url=http://127.0.0.1:<cfg-Port>.
#  2. Der Config-Proxy holt die echte Konfiguration von clientconfig.rpg.riotgames.com und biegt
#     chat.host/chat.port/chat.affinities auf local.rankyoinker.de:<chat-Port> um.
#  3. Der Chat-Proxy nimmt die TLS-Verbindung des Clients an, verbindet sich selbst per TLS (geprueft)
#     mit dem echten Chat-Server und schreibt NUR die eigenen, ungerichteten <presence>-Meldungen um.
#     Alles andere (Nachrichten, Freundesliste, Lobby-Chat) geht unveraendert durch.
# Der Riot Client nimmt seit 2026 kein selbstsigniertes Zertifikat mehr (chat.allow_bad_cert ist weg),
# darum ein echter Name, der auf 127.0.0.1 zeigt (oeffentliches DNS + hosts-Eintrag vom Installer), und
# ein Zertifikat dafuer, das rankyoinker.de ausliefert (/api/chat-cert, alle ~60 Tage neu).
# Sicherheitsnetz: Fehlt Zertifikat oder Namensaufloesung, wird die Konfiguration NICHT umgebogen - der
# Chat laeuft dann ganz normal (nur eben sichtbar), statt kaputtzugehen.
CHAT_LOCAL_HOST = "local.rankyoinker.de"
CHAT_CERT_URL = "https://rankyoinker.de/api/chat-cert"
CHAT_CERT_FILE = os.path.join(DATA_DIR, "chat-cert.json")
CHAT_TLS_PEM = os.path.join(DATA_DIR, "chat-tls.pem")
CHAT_STATE_FILE = os.path.join(DATA_DIR, "chat-status.json")
CHAT_CONFIG_URL = "https://clientconfig.rpg.riotgames.com"
CHAT_PAS_URL = "https://riot-geo.pas.si.riotgames.com/pas/v1/service/chat"
# Feste Ports: startet der Dienst neu (Update), verbindet sich der laufende Riot Client wieder mit
# demselben Port, statt den Chat bis zum naechsten Client-Neustart zu verlieren.
CHAT_PORT_PAIRS = ((51101, 51102), (51111, 51112), (51121, 51122), (51131, 51132))
CHAT_STATUSES = ("online", "offline", "mobile")
CHAT_DEFAULT_PORT = 5223
CHAT_CERT_RENEW = 20 * 86400        # so lange vor Ablauf ein neues Zertifikat holen
CHAT_CERT_RETRY = 600.0             # nach einem Fehlschlag so lange nicht erneut fragen
CHAT_DNS_TTL = 60.0
CHAT_RC_TTL = 10.0
CHAT_BUF_MAX = 512 * 1024           # unvollstaendige <presence> laenger als das -> ungefiltert weiter
RIOT_CLIENT_PROC = "RiotClientServices.exe"
# Was beim Neustart des Riot Clients mit beendet wird (wie Deceive: Client + davon gestartete Spiele)
RIOT_KILL_PROCS = ("RiotClientServices.exe", "Riot Client.exe", "RiotClientUx.exe", "RiotClientUxRender.exe",
                   "LeagueClient.exe", "LeagueClientUx.exe", "LeagueClientUxRender.exe", "League of Legends.exe",
                   "VALORANT.exe", "VALORANT-Win64-Shipping.exe", "LoR.exe")
CHAT_PRODUCTS = {"valorant": "valorant", "league": "league_of_legends", "riot": None}

_chat_lock = threading.RLock()
_chat = {
    # Standard "online": wer den Status nie selbst gewaehlt hat, bleibt ganz normal sichtbar (bis 2.6.3 "offline")
    "status": "online", "chosen": False, "used": False, "ports": None, "upstream": None,
    "cfgSrv": None, "chatSock": None, "ctx": None, "ctxNotAfter": 0,
    "conns": [], "cfgAt": 0.0, "rewrote": False, "err": "", "errAt": 0.0,
    "certTry": 0.0, "certErr": "", "dns": (0.0, False), "rc": (0.0, None),
    "auto": True, "autoAt": 0.0,
}


def _chat_note(msg):
    _chat["err"] = str(msg)[:300]
    _chat["errAt"] = time.time()


def _chat_restore():
    d = _load_json(CHAT_STATE_FILE)
    # "chosen" gibt es seit 2.6.3.1. Aeltere Dateien: "offline" war bis dahin der Standard (z. B. nur
    # "Riot Client starten" gedrueckt) und laesst sich nicht von einer echten Wahl unterscheiden -> einmal online.
    chosen = bool(d.get("chosen")) or d.get("status") in ("online", "mobile")
    if chosen and d.get("status") in CHAT_STATUSES:
        _chat["status"] = d["status"]
        _chat["chosen"] = True
    _chat["intro"] = bool(d.get("intro"))
    _chat["used"] = bool(d.get("used"))
    _chat["auto"] = d.get("auto", True) is not False
    if isinstance(d.get("fx"), dict):
        _chat["fx"] = d["fx"]
    if isinstance(d.get("tr"), dict):
        _chat["tr"] = d["tr"]
    p = d.get("ports")
    if isinstance(p, list) and len(p) == 2 and all(isinstance(x, int) and 1024 < x < 65536 for x in p):
        _chat["ports"] = (p[0], p[1])
    u = d.get("upstream")
    if isinstance(u, list) and len(u) == 2 and isinstance(u[0], str) and isinstance(u[1], int):
        _chat["upstream"] = (u[0], u[1])


def _chat_save():
    try:
        _save_json(CHAT_STATE_FILE, {
            "status": _chat["status"], "chosen": bool(_chat["chosen"]), "used": _chat["used"], "intro": bool(_chat.get("intro")),
            "auto": bool(_chat["auto"]),
            "fx": _chatfx_cfg(),
            "tr": _chattr_cfg(),
            "ports": list(_chat["ports"]) if _chat["ports"] else None,
            "upstream": list(_chat["upstream"]) if _chat["upstream"] else None,
        })
    except Exception as e:
        report_error("chat-save", e)


# ---------------------------- Zertifikat + Name ----------------------------

def _chat_cert_valid(d):
    return (isinstance(d, dict) and d.get("host") == CHAT_LOCAL_HOST
            and isinstance(d.get("cert"), str) and d["cert"].lstrip().startswith("-----BEGIN CERTIFICATE-----")
            and isinstance(d.get("key"), str) and "PRIVATE KEY-----" in d["key"]
            and isinstance(d.get("notAfter"), (int, float)))


def _chat_ctx_from(d):
    """TLS-Kontext fuer die Seite zum Riot Client. ssl kann Schluessel nur aus Dateien laden."""
    tmp = CHAT_TLS_PEM + ".tmp"
    with open(tmp, "w", encoding="ascii") as fh:
        fh.write(d["key"].strip() + "\n" + d["cert"].strip() + "\n")
    os.replace(tmp, CHAT_TLS_PEM)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(CHAT_TLS_PEM)
    return ctx


def _chat_cert_ensure(now_ok=False):
    """Sorgt fuer ein gueltiges Zertifikat (Datei-Cache, sonst von rankyoinker.de). True = bereit.
    now_ok=True: auch innerhalb der Wartezeit nach einem Fehlschlag erneut fragen (Klick im Overlay)."""
    now = time.time()

    def usable():
        return _chat["ctx"] is not None and _chat["ctxNotAfter"] > now + 3600

    with _chat_lock:
        if _chat["ctx"] is not None and _chat["ctxNotAfter"] - now > CHAT_CERT_RENEW:
            return True
        cached = _load_json(CHAT_CERT_FILE)
        if not _chat_cert_valid(cached):
            cached = None
        if cached and cached["notAfter"] > now + 3600 and cached["notAfter"] > _chat["ctxNotAfter"]:
            try:
                _chat["ctx"] = _chat_ctx_from(cached)
                _chat["ctxNotAfter"] = cached["notAfter"]
            except Exception as e:
                report_error("chat-cert", e)
        if _chat["ctx"] is not None and _chat["ctxNotAfter"] - now > CHAT_CERT_RENEW:
            _chat["certErr"] = ""
            return True
        if not now_ok and now - _chat["certTry"] < CHAT_CERT_RETRY:
            return usable()
        _chat["certTry"] = now
        try:
            req = urllib.request.Request(CHAT_CERT_URL, headers={"User-Agent": "RankYoinker/" + APP_VERSION})
            with _urlopen_public(req, 15) as resp:
                fresh = json.loads(resp.read().decode("utf-8"))
            if not _chat_cert_valid(fresh) or fresh["notAfter"] <= now + 3600:
                raise ValueError("unbrauchbare Antwort")
            ctx = _chat_ctx_from(fresh)
            _save_json(CHAT_CERT_FILE, {k: fresh[k] for k in ("host", "cert", "key", "notAfter")})
            _chat["ctx"], _chat["ctxNotAfter"], _chat["certErr"] = ctx, fresh["notAfter"], ""
            return True
        except Exception as e:
            # Ein altes, noch gueltiges Zertifikat (oben geladen) ist besser als keins
            _chat["certErr"] = "%s: %s" % (type(e).__name__, e)
            return usable()


def _chat_dns_ok():
    t, ok = _chat["dns"]
    if time.time() - t < CHAT_DNS_TTL:
        return ok
    try:
        addrs = {ai[4][0] for ai in socket.getaddrinfo(CHAT_LOCAL_HOST, None, socket.AF_INET)}
        ok = "127.0.0.1" in addrs
    except OSError:
        ok = False
    _chat["dns"] = (time.time(), ok)
    return ok


def _chat_ready():
    return _chat["chatSock"] is not None and _chat["ctx"] is not None and _chat_dns_ok()


# ---------------------------- Config-Proxy ----------------------------

def _chat_affinity(auth):
    """Welcher Chat-Server fuer dieses Konto gilt (wie der Riot Client selbst: PAS-Token -> affinity)."""
    try:
        req = urllib.request.Request(CHAT_PAS_URL, headers={"Authorization": auth, "User-Agent": "RiotClient"})
        with _urlopen_public(req, 10) as resp:
            token = resp.read().decode("utf-8", "replace").strip()
        payload = _jwt_payload(token) or {}
        aff = payload.get("affinity")
        return aff if isinstance(aff, str) else None
    except Exception:
        return None


def _chat_rewrite_config(cfg, auth):
    """Biegt den Chat auf unseren Proxy um. Gibt (neue Konfiguration, (host, port)) zurueck."""
    host = cfg.get("chat.host") if isinstance(cfg.get("chat.host"), str) else None
    port = cfg.get("chat.port") if isinstance(cfg.get("chat.port"), int) else CHAT_DEFAULT_PORT
    aff = cfg.get("chat.affinities")
    if isinstance(aff, dict):
        if cfg.get("chat.affinity.enabled") and auth:
            a = _chat_affinity(auth)
            if a and isinstance(aff.get(a), str):
                host = aff[a]
        for k in list(aff):
            aff[k] = CHAT_LOCAL_HOST
    if "chat.host" in cfg:
        cfg["chat.host"] = CHAT_LOCAL_HOST
    cfg["chat.port"] = _chat["ports"][1]
    return cfg, ((host, port) if host else None)


def _chat_cfg_fetch(path, hdr):
    """Ein Aufruf des Riot Clients an seine Konfiguration -> (Status, Body, Content-Type)."""
    req = urllib.request.Request(CHAT_CONFIG_URL + path)
    for name in ("User-Agent", "X-Riot-Entitlements-JWT", "Authorization", "Accept"):
        val = hdr.get(name)
        if val:
            req.add_header(name, val)
    try:
        resp = _urlopen_public(req, 15)
    except urllib.error.HTTPError as e:
        try:
            body = e.read()
        except Exception:
            body = b""
        return e.code, body, e.headers.get("Content-Type") or "application/json"
    with resp:
        raw = _unzip(resp.read(), resp.headers)
        code, ctype = resp.status, resp.headers.get("Content-Type") or "application/json"
    _chat["cfgAt"] = time.time()
    if code != 200:
        return code, raw, ctype
    try:
        cfg = json.loads(raw)
    except ValueError:
        return code, raw, ctype
    if isinstance(cfg, dict):
        _chat_dbg_add("config", "%s | %s | %s" % (path.split("?")[0][:80], (hdr.get("User-Agent") or "")[:60],
                                                  ",".join(sorted(k for k in cfg if "chat" in k.lower()))[:400]))
    if not isinstance(cfg, dict) or not ("chat.host" in cfg or "chat.affinities" in cfg):
        return code, raw, ctype
    if not _chat_ready():
        # Ohne Zertifikat/Namen lieber sichtbar chatten als gar nicht
        _chat["rewrote"] = False
        _chat_note("not-ready")
        return code, raw, ctype
    try:
        cfg, upstream = _chat_rewrite_config(cfg, hdr.get("Authorization"))
    except Exception as e:
        report_error("chat-config", e)
        return code, raw, ctype
    if upstream:
        with _chat_lock:
            if _chat["upstream"] != upstream:
                _chat["upstream"] = upstream
                _chat_save()
    _chat["rewrote"] = True
    return code, json.dumps(cfg).encode("utf-8"), "application/json"


class _ChatCfgHandler(BaseHTTPRequestHandler):
    timeout = 30

    def log_message(self, *args):
        pass

    def _reply(self, code, body, ctype="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        # Nur der Riot Client: Browser schicken bei fremden Seiten einen Origin mit
        if self.headers.get("Origin") or not self.path.startswith("/") or self.path.startswith("//"):
            self._reply(403, b"{}")
            return
        try:
            code, body, ctype = _chat_cfg_fetch(self.path, self.headers)
        except Exception as e:
            _chat_note("config: %s" % type(e).__name__)
            self._reply(502, b"{}")     # der Riot Client versucht es dann selbst erneut
            return
        self._reply(code, body, ctype)


# ---------------------------- Chat-Proxy ----------------------------

def _xml_el_re(tag):
    # <tag .../> oder <tag ...>...</tag> (Riot verschachtelt gleichnamige Elemente nicht)
    return re.compile(rb"<" + tag + rb"(?:\s[^>]*?)?(?:/>|>.*?</" + tag + rb"\s*>)", re.S)


_RE_X_SHOW = _xml_el_re(b"show")
_RE_X_STATUS = _xml_el_re(b"status")
_RE_X_GAMES = _xml_el_re(b"games")
_RE_X_LOL = _xml_el_re(b"league_of_legends")
_RE_X_P = _xml_el_re(b"p")
_RE_X_M = _xml_el_re(b"m")
_RE_X_ST = _xml_el_re(b"st")
_RE_X_DIRECTED = re.compile(rb"\s(?:to|type)\s*=")


def _start_tag_end(buf, start=0):
    """Index hinter dem '>' des Start-Tags ab buf[start] (Anfuehrungszeichen beachtet), sonst None."""
    q = 0
    for j in range(start + 1, len(buf)):
        ch = buf[j]
        if q:
            if ch == q:
                q = 0
        elif ch in (0x22, 0x27):
            q = ch
        elif ch == 0x3e:
            return j + 1
    return None


_STANZA_NAMES = (b"presence", b"message", b"iq")
_STANZA_DELIM = (b" ", b">", b"/", b"\t", b"\r", b"\n")


def _stanza_end(buf, name):
    """buf beginnt mit b'<' + name. Ende der Stanza, None = unvollstaendig, -1 = anderes Tag (z. B. <iqx>)."""
    n = len(name) + 1
    if len(buf) <= n:
        return None
    if buf[n:n + 1] not in _STANZA_DELIM:
        return -1
    head = _start_tag_end(buf)
    if head is None:
        return None
    if buf[head - 2:head] == b"/>":
        return head
    k = buf.find(b"</" + name, head)
    if k < 0:
        return None
    e = buf.find(b">", k)
    return None if e < 0 else e + 1


_RE_X_CHILD = re.compile(rb"<([A-Za-z0-9_.]+)(?:\s[^>]*?)?(?:/>|>.*?</\1\s*>)", re.S)
_RE_X_ID = re.compile(rb"(\sid\s*=\s*)(['\"])(.*?)\2")


def _games_children(games_el):
    """[(name, element)] der Spiele in <games>...</games> (valorant, league_of_legends, keystone, ...)."""
    i = games_el.find(b">")
    if i < 0 or games_el[i - 1:i + 1] == b"/>":
        return []
    inner = games_el[i + 1:games_el.rfind(b"</games")]
    return [(m.group(1), m.group(0)) for m in _RE_X_CHILD.finditer(inner)]


def _presence_games(stanza):
    gm = _RE_X_GAMES.search(stanza)
    return _games_children(gm.group(0)) if gm else []


def _game_off(name):
    # Ein Spiel, das der Server schon als "online" kennt, ausdruecklich auf offline setzen. Nur Weglassen
    # reichte nicht: nach Online -> Offline sahen Freunde einen weiter online (Nutzer-Test 2.6.3.1).
    return b"<%s><st>offline</st><s.t>%d</s.t><s.p>%s</s.p></%s>" % (name, int(time.time() * 1000), name, name)


def _dbg_raw_games(stanza):
    """Fuer /api/chat/debug: welche Spiele standen in der UNVERAENDERTEN Presence (Name=st)? Die "up"-Zeile zeigt
    sonst nur, was nach dem Umschreiben rausging - ein bei Offline weggelassenes League sah dadurch so aus, als
    kaeme es nie beim Proxy an (Remote-Test 2026-11-16)."""
    try:
        items = []
        for name, el in _presence_games(stanza):
            st = _RE_X_ST.search(el)
            val = re.sub(rb"<[^>]*>", b"", st.group(0))[:12] if st else b"-"
            items.append(name[:24] + b"=" + val)
        return b"[roh: " + (b" ".join(items) or b"-") + b"] "
    except Exception:
        return b""


_DBG_KEEP = (b"st", b"s.p", b"s.r", b"s.c", b"show", b"platform")


def _dbg_skeleton(stanza, strict=False):
    """Nur die Tag-Folge einer Stanza (Inhalte durch ihre Laenge ersetzt) - fuer die "bot"-Zeile im Debug.
    strict (fremde Presences): JEDER Text wird zur Laenge, ausser in den Status-/Produkt-Feldern."""
    try:
        if not strict:
            return re.sub(rb">([^<]{13,})<", lambda m: b">[%d]<" % len(m.group(1)), stanza)[:1100]

        def repl(m):
            return m.group(0) if m.group(1) in _DBG_KEEP else b"<" + m.group(1) + (m.group(2) or b"") + b">[%d]<" % len(m.group(3))
        return re.sub(rb"<([A-Za-z0-9_.]+)(\s[^>]*)?>([^<]+)<", repl, stanza)[:1300]
    except Exception:
        return b""


def _presence_mask(stanza, status, published=()):
    """Eigene Presence als 'offline'/'mobile': show ersetzen, Statustext und Spiele entfernen
    (bei 'mobile' bleibt League ohne Details stehen, damit der Client 'Mobil' anzeigt).
    published = Spiele, die in dieser Verbindung schon unverfaelscht rausgingen -> als offline ueberschreiben."""
    head_end = _start_tag_end(stanza)
    if stanza[head_end - 2:head_end] == b"/>":
        head, body, tail = stanza[:head_end - 2].rstrip() + b">", b"", b"</presence>"
    else:
        cut = stanza.rfind(b"</presence")
        head, body, tail = stanza[:head_end], stanza[head_end:cut], stanza[cut:]
    kids, seen = [], set()
    gm = _RE_X_GAMES.search(body)
    if gm:
        for name, el in _games_children(gm.group(0)):
            seen.add(name)
            if status == "mobile" and name == b"league_of_legends":
                el = _RE_X_M.sub(b"", _RE_X_P.sub(b"", el))
                kids.append(_RE_X_ST.sub(b"<st>mobile</st>", el, count=1))
            elif name in published:
                kids.append(_game_off(name))
        before, after = body[:gm.start()], body[gm.end():]
    else:
        before, after = body, b""
    for name in sorted(published):
        if name not in seen:
            kids.append(_game_off(name))
    games = b"<games>" + b"".join(kids) + b"</games>" if kids else b""
    show = b"<show>" + status.encode("ascii") + b"</show>"
    parts = [_RE_X_STATUS.sub(b"", before), games, _RE_X_STATUS.sub(b"", after)]
    joined = b"".join(parts)
    if _RE_X_SHOW.search(joined):
        joined = _RE_X_SHOW.sub(show, joined, count=1)
    else:
        joined = show + joined
    return head + joined + tail


# ---- Diagnose (nur im Speicher, /api/chat/debug am PC): was ging an den Chat-Server, was meldet er zurueck ----
_chat_dbg = collections.deque(maxlen=200)
_RE_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def _chat_dbg_add(kind, raw):
    try:
        t = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        t = re.sub(r"<p>([^<]*)</p>", lambda m: m.group(0) if re.fullmatch(r"\[\d+\]", m.group(1))
                   else "<p>[%d]</p>" % len(m.group(1)), t)
        t = re.sub(r"<pd>([^<]*)</pd>", lambda m: m.group(0) if re.fullmatch(r"\[\d+\]", m.group(1))
                   else "<pd>[%d]</pd>" % len(m.group(1)), t)      # Base64 mit Party-ID, bisher ungeschwaerzt
        t = re.sub(r"<status>([^<]*)</status>", lambda m: "<status>[%d]</status>" % len(m.group(1)), t)
        t = _RE_UUID.sub("<id>", t)
        t = re.sub(r"(['\"])[^'\"@<>]{1,80}@", r"\1x@", t)     # uebrige JID-Namen
        _chat_dbg.append("%s %-7s %s %s" % (time.strftime("%H:%M:%S"), kind, _chat["status"], t[:1500]))
    except Exception:
        pass


def chat_debug_text():
    head = "RankYoinker %s - chat debug (IDs geschwaerzt)\n" % APP_VERSION
    return head + "\n".join(_chat_dbg) + "\n"


# ---- "RankYoinker" als Freund in der Riot-Freundesliste (wie Deceive) ----
# Wird in die Freundesliste eingeschoben (nur lokal, Riot kennt ihn nicht), schreibt bei jedem Statuswechsel
# eine DM und versteht "online"/"offline"/"mobil"/"status". Alles, was an ihn geht, bleibt hier - nichts davon
# erreicht den Chat-Server. Eigene Bilder gehen in der Freundesliste nicht, nur Riots Spielerkarten.
CHAT_BOT_ID = "52616e6b-596f-696e-6b65-722d52592121"          # fest, damit er bei jedem Start derselbe ist
CHAT_BOT_JID = CHAT_BOT_ID + "@eu1.pvp.net"
CHAT_BOT_NAME = "RankYoinker"
CHAT_BOT_CARD = "89fdd50e-439b-ebeb-0ef2-af8271550943"         # VALORANT-Spielerkarte "Goldwing" (passt zum Gold)
CHAT_BOT_TIER = 27                                              # Radiant
CHAT_BOT_ROSTER = "52616e6b-596f-696e-6b65-722d50524d52"        # erfundene Premier-Team-ID (fuer das Tag "RY")
CHAT_BOT_INTRO_DELAY = 8.0
# Kontakt erschien in VALORANT erst nach einer Aktion in der Freundesliste (Freund annehmen o. Ae., Nutzer 2026-11-25).
# Bis 2.7.0-dev3 ging seine Presence genau EINMAL raus, direkt nach der Roster-Antwort - vermutlich bevor der
# Client sein Freundesmodell aufgebaut hatte. Jetzt: erst nach der eigenen Presence (spaetestens nach
# CHAT_BOT_WAIT_OWN), dann noch einmal nach CHAT_BOT_RESEND Sekunden, und nach CHAT_BOT_PUSH_AFTER ein
# Roster-Push (iq set) mit dem Kontakt - das, was der Server bei "Freund angenommen" schickt.
CHAT_BOT_WAIT_OWN = 4.0
CHAT_BOT_RESEND = (3.0, 10.0, 30.0)
CHAT_BOT_PUSH_AFTER = 5.0
CHAT_BOT_PUSH_ID = "ry-rpush"
CHAT_RPUSH_LOG = 3                            # so viele echte Roster-Pushes vom Server je Verbindung loggen
_RE_ROSTER = re.compile(rb"<query xmlns=(['\"])jabber:iq:riotgames:roster\1>")
_ROSTER_OPENS = (b"<query xmlns='jabber:iq:riotgames:roster'>", b'<query xmlns="jabber:iq:riotgames:roster">')
_RE_TAG = re.compile(rb"<(/?)([^\s/>]+)[^>]*?(/?)>")
_RE_BODY = re.compile(rb"<body(?:\s[^>]*)?>(.*?)</body\s*>", re.S)
_RE_BOT_ITEM = re.compile(rb"<item\b[^>]*?/>|<item\b[^>]*>.*?</item\s*>", re.S)
_RE_SEMI_EMOTE = re.compile(r"^;[-'^]?[)(\]\[DPpOo3*/\\|]+$")   # ;) ;-) ;D ;P ;( ;3 ... duerfen raus
CHAT_SEMI_NOTE_GAP = 20      # Hinweis-DM zur ;-Sperre hoechstens alle 20 s
CHAT_BOT_NO_ROSTER = 6.0     # keine Roster-Abfrage so lange nach der Anmeldung (Neuverbindung, z. B. nach Update) -> Kontakt trotzdem melden
_RE_X_VAL = _xml_el_re(b"valorant")


def _xml_text(text):
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("'", "&apos;").replace('"', "&quot;")


def _xml_untext(text):
    return (text.replace("&lt;", "<").replace("&gt;", ">").replace("&apos;", "'").replace("&quot;", '"')
            .replace("&amp;", "&"))


def _bot_roster_item():
    n = "&#9;" + CHAT_BOT_NAME          # Tab vorne: steht in der Liste ganz oben
    return ("<item jid='%s' name='%s' subscription='both' puuid='%s'><group priority='9999'>%s</group>"
            "<state>online</state><id name='%s' tagline='RY'/><lol name='%s'/>"
            "<platforms><riot name='%s' tagline='RY'/></platforms></item>"
            % (CHAT_BOT_JID, n, CHAT_BOT_ID, CHAT_BOT_NAME, n, n, n)).encode("utf-8")


# Was am Chat-Freund anders sein muss als an der eigenen VALORANT-Presence, nach Feldname (egal wo im JSON).
# Alles andere (v. a. partyClientVersion) bleibt wie bei dir - sonst zeigt VALORANT "Versionskonflikt".
_BOT_VAL_SET = {
    # Nutzerwunsch 2026-11-16: der Kontakt erscheint als Radiant #1 mit Premier-Tag "RY" (nur der lokale Kontakt -
    # die eigene Presence und alles, was an Riot geht, bleibt unveraendert)
    "playerCardId": CHAT_BOT_CARD, "playerTitleId": "", "accountLevel": 1337, "competitiveTier": CHAT_BOT_TIER,
    "leaderboardPosition": 1, "isIdle": False, "isPartyOwner": True, "partySize": 1, "partyState": "DEFAULT",
    "partyAccessibility": "CLOSED", "partyLFM": False, "queueId": "", "matchMap": "", "partyOwnerMatchMap": "",
    "sessionLoopState": "MENUS", "partyOwnerSessionLoopState": "MENUS", "customGameName": CHAT_BOT_NAME,
    "customGameTeam": "", "rosterName": CHAT_BOT_NAME, "rosterTag": "RY", "queueEntryTime": "0001.01.01-00.00.00",
    "partyOwnerMatchScoreAllyTeam": 0, "partyOwnerMatchScoreEnemyTeam": 0,
}


_BOT_VAL_NOW = {}                               # gerade gueltige Werte (siehe _bot_val_json, Testschalter "plain")
_BOT_PREMIER = {"rosterName": CHAT_BOT_NAME, "rosterTag": "RY", "rosterId": CHAT_BOT_ROSTER, "showTag": True,
                "score": 1337}                 # Premier-Score: Nutzerwunsch 2026-11-16


def _bot_val_json(own):
    zero = "00000000-0000-0000-0000-000000000000"
    now = int(time.time() * 1000)

    def fix(x):
        if isinstance(x, list):
            return []                                   # Mitgliederlisten o. Ae. nie vom eigenen Konto uebernehmen
        if not isinstance(x, dict):
            return x
        out = {}
        for k, v in x.items():
            if k in _BOT_VAL_NOW:
                out[k] = _BOT_VAL_NOW[k]
            elif k == "partyVersion":
                out[k] = now
            elif k.endswith("Id") and isinstance(v, str):
                out[k] = zero if "party" in k.lower() else ""
            else:
                out[k] = fix(v)
        return out

    plain = _bot_opts["plain"]                  # Testschalter: ohne Radiant/Level/Premier (Stand bis 2.6.7-dev5)
    vals = dict(_BOT_VAL_SET, accountLevel=1, competitiveTier=0, leaderboardPosition=0) if plain else _BOT_VAL_SET
    _BOT_VAL_NOW.clear()
    _BOT_VAL_NOW.update(vals)
    out = fix(own)
    # Karte und Name auch dann, wenn Riot die Bereiche einmal anders nennt/weglaesst
    pp = out.setdefault("playerPresenceData", {})
    if isinstance(pp, dict):
        for k in ("playerCardId", "playerTitleId", "accountLevel", "competitiveTier", "leaderboardPosition"):
            pp[k] = vals[k]
    pr = out.setdefault("premierPresenceData", {})
    if isinstance(pr, dict) and not plain:      # nur hier - die rosterId der PARTY bleibt leer
        pr.update(_BOT_PREMIER)
    return out


_RE_X_PD = _xml_el_re(b"pd")
_RE_X_RC = _xml_el_re(b"riot_client")
# Was der Nutzer gerade offen hat (aus seiner eigenen Presence), ueber alle Verbindungen hinweg: der Riot Client
# und VALORANT haben je eine eigene Chat-Verbindung, die VALORANT-Daten laufen aber nur ueber eine davon.
_chat_own = {"games": frozenset(), "val_json": None, "val_el": None, "val_version": None, "rc_el": None,
             "lol_region": b""}


def _bot_mode():
    """In welchem Produkt ist der Nutzer gerade? In VALORANT zeigt sich der Kontakt nur in VALORANT, sonst
    (League oder nur Riot Client) als League of Legends (Nutzerwunsch 2026-11-16)."""
    g = _chat_own["games"]
    if b"valorant" in g:
        return "valorant"
    if b"league_of_legends" in g:
        return "league_of_legends"
    return "riot_client"


def _bot_rc_block(now):
    """<riot_client>-Block (Kontakt ist nur im Riot Client online) - Vorlage ist der eigene Block."""
    el = _chat_own["rc_el"]
    if el:
        try:
            el = _RE_X_P.sub(lambda m: b"<p></p>", el, count=1)
            el = _RE_X_PD.sub(lambda m: _bot_pd(m.group(0)), el, count=1)
            el = re.sub(rb"<s\.t>[^<]*</s\.t>", b"<s.t>%d</s.t>" % now, el, count=1)
            return _RE_X_ST.sub(b"<st>chat</st>", el, count=1)
        except Exception:
            pass
    return (b"<riot_client><s.r></s.r><st>chat</st><s.t>%d</s.t><m></m><p></p><s.p>riot_client</s.p><s.c></s.c>"
            b"<pty/></riot_client>" % now)


def _bot_pd(own_pd):
    """Hover-Karte (<pd>) des Chat-Freundes aus der eigenen: ohne Party-Aktionen, Party-Groesse 1. b"" = weglassen."""
    try:
        raw = re.sub(rb"^<pd[^>]*>|</pd\s*>$", b"", own_pd).strip()
        j = json.loads(base64.b64decode(raw + b"=" * (-len(raw) % 4)))
        if not isinstance(j, dict):
            return b""
        party = j.get("party")
        if isinstance(party, dict):
            party["actions"] = {}
            if "currentSize" in party:
                party["currentSize"] = 1
        player = j.get("player")
        if isinstance(player, dict) and "state" in player:
            player["state"] = "MENUS"
        return b"<pd>" + base64.b64encode(json.dumps(j, separators=(",", ":")).encode("utf-8")) + b"</pd>"
    except Exception:
        return b""


def _bot_val_block(own_el, p64, now):
    """<valorant>-Block des Chat-Freundes. Vorlage ist der eigene Block (gleiche Tags, gleiche Reihenfolge):
    der von Hand gebaute, schlankere Block kam beim Riot Client nicht an (am PC gemessen 2026-11-16 - der
    Kontakt stand nur mit league_of_legends in /chat/v4/presences)."""
    if own_el:
        try:
            el = _RE_X_P.sub(lambda m: b"<p>" + p64 + b"</p>", own_el, count=1)
            el = _RE_X_PD.sub(lambda m: _bot_pd(m.group(0)), el, count=1)
            el = re.sub(rb"<s\.t>[^<]*</s\.t>", b"<s.t>%d</s.t>" % now, el, count=1)
            el = _RE_X_ST.sub(b"<st>chat</st>", el, count=1)
            if p64 in el:
                return el
        except Exception:
            pass
    return b"<valorant><st>chat</st><s.t>%d</s.t><s.p>valorant</s.p><s.r>PC</s.r><p>%s</p><pty/></valorant>" % (now, p64)


def _bot_presence(filt=None, to=None):
    """Presence des Chat-Freundes. Aufgebaut aus der eigenen Presence (Region, VALORANT-Daten), damit er in
    denselben Gruppen steht und VALORANT keine Versionswarnung zeigt. Ohne eigene Daten: nur Riot Client."""
    # Reihenfolge und <pty/>/<platform> wie Riots eigene Presence - in 2.6.4-dev1 ohne das stand der Freund
    # beim Nutzer als offline in der Liste.
    now = int(time.time() * 1000)
    lol_region = (filt.lol_region if filt is not None else b"") or _chat_own["lol_region"] or b"<s.c>live</s.c>"
    blocks = {
        "keystone": b"<keystone><st>chat</st><s.t>%d</s.t><s.p>keystone</s.p><pty/></keystone>" % now,
        "riot_client": _bot_rc_block(now),
        "league_of_legends": (b"<league_of_legends><st>chat</st><s.t>%d</s.t><s.p>league_of_legends</s.p>%s"
                              b"<p>{&quot;pty&quot;:true}</p></league_of_legends>" % (now, lol_region))}
    val_json = (filt.val_json if filt is not None else None) or _chat_own["val_json"]
    val_el = (filt.val_el if filt is not None else None) or _chat_own["val_el"]
    if val_json:
        p64 = base64.b64encode(json.dumps(_bot_val_json(val_json), separators=(",", ":")).encode("utf-8"))
        blocks["valorant"] = _bot_val_block(val_el, p64, now)
    if _bot_opts["mirror"]:
        # Nur das Produkt, in dem der Nutzer gerade ist. "strict" (Standard seit dev11, am PC bestaetigt: Kontakt
        # bleibt in der VALORANT-Freundesliste und im Riot Client als valorant sichtbar) laesst League in VALORANT
        # weg; strict=False nimmt League als Traeger wieder dazu.
        mode = _bot_mode()
        if mode == "valorant" and "valorant" in blocks:
            order = ("keystone", "valorant") + (() if _bot_opts["strict"] else ("league_of_legends",))
        else:
            # League offen ODER nur der Riot Client: als League of Legends melden. Nutzerwunsch zum Release 2.6.7:
            # als League-Spieler steht der Kontakt in der Freundesliste des Riot Client ganz oben (als reiner
            # riot_client-Eintrag - so in dev10/dev11 - stand er weiter unten).
            order = ("keystone", "league_of_legends")
    else:
        order = _bot_opts["order"]
    games = [blocks[n] for n in order if n in blocks]
    plat = _bot_opts["platform"]
    to_attr = (b" to='" + to + b"'") if to and _bot_opts["to"] and re.fullmatch(rb"[^'\"<>&\s]{3,200}", to) else b""
    return (b"<presence from='%s/%s'%s id='ry-%s'><games>%s</games>%s<show>chat</show><status/></presence>"
            % (CHAT_BOT_JID.encode("ascii"), _bot_opts["resource"].encode("ascii"), to_attr,
               secrets.token_hex(6).encode("ascii"), b"".join(games),
               (b"<platform>" + plat.encode("ascii") + b"</platform>") if plat else b""))


# Diagnose (nur am PC, POST /api/chat/bot-test): Aufbau der Kontakt-Presence zur Laufzeit umstellen und sofort neu
# schicken - damit laesst sich am PC ausprobieren, welche Form der Riot Client annimmt, ohne jedes Mal neu zu bauen.
_BOT_GAMES = ("keystone", "valorant", "league_of_legends", "riot_client")
_BOT_ORDER = ("keystone", "valorant", "league_of_legends")
_BOT_RESOURCE = "RC-RankYoinker"
_bot_opts = {"order": _BOT_ORDER, "platform": "riot", "resource": _BOT_RESOURCE, "to": False,
             "mirror": True, "strict": True, "plain": False, "push": True, "rev": 0}


def chat_bot_test(body):
    body = body if isinstance(body, dict) else {}
    if body.get("reset"):
        _bot_opts.update(order=_BOT_ORDER, platform="riot", resource=_BOT_RESOURCE, to=False,
                         mirror=True, strict=True, plain=False, push=True)
    for k in ("mirror", "strict", "plain", "push"):
        # mirror: nur das Produkt des Nutzers; strict (Standard an): in VALORANT ohne League als Traeger;
        # plain: Kontakt ohne Radiant/Level/Premier-Werte (zum Eingrenzen, falls VALORANT ihn deshalb ausblendet)
        if isinstance(body.get(k), bool):
            _bot_opts[k] = body[k]
    res = body.get("resource")
    if isinstance(res, str) and re.fullmatch(r"RC-[A-Za-z0-9]{1,24}", res):
        _bot_opts["resource"] = res           # echte Clients heissen "RC-<Ziffern>"
    if isinstance(body.get("to"), bool):
        _bot_opts["to"] = body["to"]          # to='<eigene volle JID>' wie bei echten Presences vom Server
    _bot_opts["rev"] += 1
    order = body.get("order")
    if isinstance(order, list):
        order = tuple(n for n in order if n in _BOT_GAMES)
        if order:
            _bot_opts["order"] = tuple(dict.fromkeys(order))
            _bot_opts["mirror"] = False       # feste Reihenfolge = von Hand
    plat = body.get("platform")
    if isinstance(plat, str) and re.fullmatch(r"[a-z0-9_]{0,16}", plat):
        _bot_opts["platform"] = plat
    with _chat_lock:
        conns = list(_chat["conns"])
    for c in conns:
        c.bot_ver = False                     # beim naechsten Durchlauf neu schicken
        if body.get("repush"):
            c.pushed = False                  # Roster-Push noch einmal (nach CHAT_BOT_PUSH_AFTER)
            c.bot_first = time.time()
        if body.get("sample"):
            c.in_shapes.clear()               # eingehende Presences echter Freunde neu mitschreiben
    return {"ok": True, "order": list(_bot_opts["order"]), "platform": _bot_opts["platform"],
            "resource": _bot_opts["resource"], "to": _bot_opts["to"], "mirror": _bot_opts["mirror"],
            "strict": _bot_opts["strict"], "plain": _bot_opts["plain"], "push": _bot_opts["push"],
            "mode": _bot_mode(),
            "ownGames": sorted(n.decode("ascii", "replace") for n in _chat_own["games"]),
            "conns": [{"n": c.n, "valorant": bool(c.filt.val_json), "roster": bool(c.roster.done),
                       "ownSent": c.filt.last is not None, "botSent": c.bot_sends, "pushed": c.pushed,
                       "age": int(time.time() - c.since), "queries": sorted(c.filt.queries)} for c in conns]}


CHAT_IN_SHAPES = 5                            # so viele verschiedene Formen eingehender Presences je Verbindung loggen
_chat_conn_seq = {"n": 0}


_bot_stamp = {"t": 0.0}


def _bot_message(text):
    # mehrere Nachrichten in derselben Millisekunde (;help) haetten den gleichen Zeitstempel -> Reihenfolge offen
    t = _bot_stamp["t"] = max(time.time() + 1, _bot_stamp["t"] + 0.01)
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(t)) + ".%03d" % int((t % 1) * 1000)
    return ("<message from='%s/%s' stamp='%s' id='ry-%s' type='chat'><body>%s</body></message>"
            % (CHAT_BOT_JID, _bot_opts["resource"], stamp, secrets.token_hex(6), _xml_text(text))).encode("utf-8")


def _lang_string(key, default):
    """Ein Text aus lang/<code>.json in der App-Sprache (sonst Englisch, sonst default)."""
    for code in (_heartbeat_lang(), "en"):
        try:
            with open(os.path.join(LANG_DIR, code + ".json"), "r", encoding="utf-8") as fh:
                v = (json.load(fh).get("strings") or {}).get(key)
        except Exception:
            continue
        if isinstance(v, str) and v:
            return v
    return default


def _bot_strings():
    """Texte des Chat-Freundes aus lang/<code>.json (gleiche Sprache wie Tray/Discord)."""
    out = {}
    for code in (_heartbeat_lang(), "en"):
        try:
            with open(os.path.join(LANG_DIR, code + ".json"), "r", encoding="utf-8") as fh:
                strings = json.load(fh).get("strings") or {}
        except Exception:
            continue
        for k, v in strings.items():
            if k.startswith("chat_") and isinstance(v, str):
                out.setdefault(k, v)
    return out


def _bot_text(key, **kw):
    s = _bot_strings()
    text = s.get(key, key)
    if "status" in kw:
        kw["status"] = s.get("chat_st_" + kw["status"], kw["status"])
    for k, v in kw.items():
        text = text.replace("{%s}" % k, str(v))
    return text


CHAT_DM_MAX = 380           # laengere Texte vom Kontakt auf mehrere Nachrichten verteilen
_RE_HELP_CMD = re.compile(r"^\s*;(?:help|commands|cmds|hilfe|ry-help)\s*$", re.I)


def _dm_pack(head, items, sep=" "):
    """head + items auf Nachrichten bis CHAT_DM_MAX verteilen, nie mitten in einem Eintrag trennen."""
    out, cur = [], head
    for it in items:
        glue = "" if not cur else (" " if cur == head else sep)
        if cur and len(cur) + len(glue) + len(it) > CHAT_DM_MAX:
            out.append(cur)
            cur, glue = "", ""
        cur += glue + it
    if cur:
        out.append(cur)
    return out


def _is_help_cmd(stanza):
    head_end = _start_tag_end(stanza)
    if head_end is None or _fx_attrs(stanza[:head_end]).get("type") not in ("groupchat", "chat", "normal", None):
        return False
    m = _RE_BODY.search(stanza)
    return bool(m and _RE_HELP_CMD.match(_xml_untext(m.group(1).decode("utf-8", "replace"))))


def _chat_help_dms():
    """Alle Befehle als DMs vom Kontakt: je Gruppe eine Nachricht, dazu Uebersetzer und Online-Status."""
    off = _bot_text("chat_help_off")
    out = [_bot_text("chat_help_head")]
    mod = _chat_fx_mod()
    if mod:
        groups = mod.help_groups(frozenset(_chatfx_cfg()["off"]))
        for i, (g, names) in enumerate(groups):
            head = _lang_string("chatfx_group_" + g, g) + ":"
            if i == 0 and not _chatfx_on():
                head = _lang_string("chatfx_nav", "Chat animations") + " " + off + " – " + head
            out += _dm_pack(head, names)
    out.append(_lang_string("chattr_nav", "Chat translator") + ("" if _chattr_on() else " " + off) + ": "
               + _bot_text("chat_help_tr"))
    out.append(_bot_text("chat_bot_help"))
    return out


def _bot_command(text):
    """Nachricht an den Chat-Freund -> neuer Status (online/offline/mobile) oder 'status'/'help'."""
    t = text.strip().lower()
    s = _bot_strings()
    words = {st: {st, (s.get("chat_st_" + st) or st).lower()} for st in CHAT_STATUSES}
    words["mobile"].add("mobil")
    for st in ("offline", "mobile", "online"):       # offline zuerst ("online" steckt nicht drin, aber sicher ist sicher)
        if any(w and w in t for w in words[st]):
            return st
    return "status" if "status" in t else "help"


class _DownTracker:
    """Merkt sich, ob der Strom Chat-Server -> Riot Client gerade zwischen zwei Stanzas steht.
    Eigene Meldungen duerfen nur dort eingeschoben werden, sonst zerreissen sie das XML."""

    def __init__(self):
        self.depth = 0
        self.carry = b""

    def feed(self, data):
        buf = self.carry + data
        last = 0
        for m in _RE_TAG.finditer(buf):
            close, name, selfclose = m.group(1), m.group(2), m.group(3)
            last = m.end()
            if name[:1] in (b"?", b"!"):
                continue
            if name == b"stream:stream":
                self.depth = 0 if close else 1      # Neustart des Streams nach der Anmeldung
            elif close:
                self.depth = max(0, self.depth - 1)
            elif not selfclose:
                self.depth += 1
        rest = buf[last:]
        i = rest.rfind(b"<")
        self.carry = rest[i:] if i >= 0 and len(rest) - i < 4096 else b""

    def boundary(self):
        return self.depth == 1 and not self.carry


class _RosterInjector:
    """Schiebt den Chat-Freund in die Freundesliste (jede Antwort auf eine Roster-Abfrage)."""

    def __init__(self):
        self.buf = b""
        self.done = False
        self.n = 0

    def feed(self, data):
        # 2.8.0-dev5: in JEDE Roster-Antwort (fragt der Client nach einer neuen Freundschaft die Liste neu ab,
        # fehlte der Kontakt danach), aber nie in Roster-Pushes vom Server (type='set')
        buf = self.buf + data
        self.buf = b""
        out, pos = [], 0
        for m in _RE_ROSTER.finditer(buf):
            iq = buf.rfind(b"<iq", 0, m.start())
            iq_head = buf[iq:buf.find(b">", iq) + 1] if iq >= 0 else b""
            if re.search(rb"type\s*=\s*['\"]set['\"]", iq_head):
                continue
            out.append(buf[pos:m.end()] + _bot_roster_item())
            pos = m.end()
            self.done = True
            self.n += 1
        if out:
            buf = b"".join(out) + buf[pos:]
        # Angefangenes <query ...> am Ende festhalten, bis der Rest da ist
        i = buf.rfind(b"<", max(0, len(buf) - len(_ROSTER_OPENS[0]) + 1))
        if i >= 0 and any(o.startswith(buf[i:]) for o in _ROSTER_OPENS):
            self.buf = buf[i:]
            return buf[:i]
        return buf


class _PresenceFilter:
    """Filtert den Datenstrom Riot Client -> Chat-Server. Haelt eine angefangene <presence>/<message>/<iq>
    zurueck, bis sie vollstaendig ist; alles andere geht sofort und unveraendert weiter.
    Eigene, ungerichtete Presence -> Status umschreiben; alles an den Chat-Freund -> abfangen."""

    def __init__(self):
        self.buf = b""
        self.last = None        # letzte eigene Presence im Original (fuer den Statuswechsel)
        self.val_version = None # VALORANT-Version aus der eigenen Presence (fuer den Chat-Freund)
        self.val_json = None    # eigene VALORANT-Presence (Vorlage fuer den Chat-Freund)
        self.val_el = None      # der ganze eigene <valorant>-Block, wie der Riot Client ihn schickt
        self.lol_region = b""   # <s.r>/<s.c> der eigenen League-Presence (Freund in derselben Gruppe)
        self.published = set() # Spiele, die in dieser Verbindung unverfaelscht an den Server gingen
        self.tag = b""          # "c<n> " fuer die Diagnose: der Riot Client UND VALORANT haben je eine Verbindung
        self.queries = set()    # welche Abfragen (iq) diese Verbindung stellt - fragt VALORANT die Freundesliste selbst ab?
        self.replays = 0
        self.commands = []      # Texte, die an den Chat-Freund gingen
        self.fx = None          # _ChatFx der Verbindung (Chat-Animationen, 2.7.5)
        self.tr = None          # _ChatTr der Verbindung (Chat-Uebersetzer, 2.8.0)
        self.notes = []         # Hinweise als DM vom Kontakt (;-Sperre, 2.8.0-dev4)
        self.raw = []           # fertige Stanzas an den Riot Client (Antworten fuer Abfragen nur zum Kontakt)
        self.semi_at = 0.0
        self.clean = True       # Ausgabe endet an einer Element-Grenze -> eigene Stanzas duerfen dazwischen

    def _bot_mention(self, stanza):
        """Kontakt-ID im Stanza. Nur was AN den Kontakt geht (to=...), wird abgefangen. Bis 2.8.0-dev4 wurde jedes
        Stanza verschluckt, in dem die ID irgendwo stand - fragt der Riot Client mehrere Freunde in EINER Abfrage
        ab (z. B. nach einer neuen Freundschaft), kam die nie beim Server an. Jetzt: Eintraege des Kontakts aus
        Abfragen streichen, Rest weiterschicken; bleibt nichts uebrig, beantworten wir sie selbst."""
        bid = CHAT_BOT_ID.encode("ascii")
        head_end = _start_tag_end(stanza)
        head = stanza[:head_end] if head_end else stanza[:400]
        if bid in head:
            return self._bot(stanza)
        if not stanza.startswith(b"<iq"):
            return None                          # erwaehnt den Kontakt nur - unveraendert weiter
        new = _RE_BOT_ITEM.sub(lambda m: b"" if bid in m.group(0) else m.group(0), stanza)
        if new == stanza or bid in new:
            return None
        _chat_dbg_add("botstrip", self.tag + b"Kontakt aus Abfrage gestrichen: " + _dbg_skeleton(stanza[:800]))
        if b"<item" in new:
            return new
        mid = re.search(rb"\sid\s*=\s*(['\"])([^'\"<>&]{1,120})\1", head)
        if mid:
            self.raw.append(b"<iq type='result' id='" + mid.group(2) + b"'/>")
        return b""

    def _bot(self, stanza):
        if stanza.startswith(b"<message"):
            m = _RE_BODY.search(stanza)
            if m:
                self.commands.append(_xml_untext(m.group(1).decode("utf-8", "replace")))
        return b""

    def _version(self, stanza):
        try:
            val = _RE_X_VAL.search(stanza)
            p = _RE_X_P.search(val.group(0)) if val else None
            if not p:
                return
            raw = re.sub(rb"^<p[^>]*>|</p\s*>$", b"", p.group(0)).strip()
            data = json.loads(base64.b64decode(raw + b"=" * (-len(raw) % 4)))
            if isinstance(data, dict):
                self.val_json = data
                self.val_el = val.group(0)      # ganzer Block als Vorlage fuer den Chat-Freund
            ver = (data.get("partyPresenceData") or {}).get("partyClientVersion")
            if isinstance(ver, str) and ver:
                self.val_version = ver
        except Exception:
            pass

    def _own(self, stanza):
        """Merkt sich aus der eigenen (unveraenderten) Presence, was der Chat-Freund braucht."""
        if b"<valorant" in stanza:
            self._version(stanza)
        lol = _RE_X_LOL.search(stanza)
        if lol:
            reg = b"".join(m.group(0) for m in re.finditer(rb"<s\.[rc]>[^<]{0,40}</s\.[rc]>", lol.group(0)))
            self.lol_region = reg or self.lol_region
        try:
            names = frozenset(n for n, _ in _presence_games(stanza))
            if names:
                _chat_own["games"] = names
            rc = _RE_X_RC.search(stanza)
            if rc:
                _chat_own["rc_el"] = rc.group(0)
            if self.val_json:
                _chat_own.update(val_json=self.val_json, val_el=self.val_el, val_version=self.val_version)
            if self.lol_region:
                _chat_own["lol_region"] = self.lol_region
        except Exception:
            pass

    def bot_sig(self):
        return (self.val_version or _chat_own["val_version"], self.lol_region or _chat_own["lol_region"],
                _bot_mode(), _bot_opts["rev"])

    def _query(self, stanza):
        """Diagnose: Art der Abfrage merken (nur Typ + Namensraum, kein Inhalt)."""
        try:
            if len(self.queries) >= 20:
                return
            typ = re.search(rb"\stype\s*=\s*['\"]([a-z]{1,12})['\"]", stanza[:300])
            kid = re.search(rb"<iq[^>]*>\s*<([A-Za-z0-9_.:-]{1,40})(?:[^>]*?\sxmlns\s*=\s*['\"]([^'\"]{1,80})['\"])?", stanza[:600])
            if kid:
                key = "%s %s %s" % ((typ.group(1) if typ else b"?").decode("ascii", "replace"),
                                    kid.group(1).decode("ascii", "replace"),
                                    (kid.group(2) or b"").decode("ascii", "replace"))
                if key not in self.queries:
                    self.queries.add(key)
                    _chat_dbg_add("q", self.tag + key.encode("ascii", "replace"))
        except Exception:
            pass

    def _out(self, stanza, status):
        """Eigene Presence so, wie sie an den Server geht (+ merken, welche Spiele er schon kennt)."""
        if status not in ("offline", "mobile"):
            self.published.update(name for name, _ in _presence_games(stanza))
            return stanza
        try:
            return _presence_mask(stanza, status, self.published)
        except Exception as e:
            report_error("chat-presence", e)
            return stanza

    def _one(self, stanza, status):
        if CHAT_BOT_ID.encode("ascii") in stanza:
            rep = self._bot_mention(stanza)
            if rep is not None:
                return rep
        if stanza.startswith(b"<message"):
            try:
                if _is_help_cmd(stanza):       # ;help geht immer - auch wenn Animationen/Uebersetzer aus sind
                    self.notes.extend(_chat_help_dms())
                    return b""
            except Exception as e:
                report_error("chat-help", e)
        if self.tr is not None and stanza.startswith(b"<message") and _chattr_on():
            try:
                rep = self.tr.outgoing(stanza)
            except Exception as e:
                report_error("chattr", e)
                rep = None
            if rep is not None:
                return rep
        if self.fx is not None and stanza.startswith(b"<message") and _chatfx_on():
            try:
                rep = self.fx.outgoing(stanza)
            except Exception as e:
                report_error("chatfx", e)
                rep = None
            if rep is not None:
                return rep
        if stanza.startswith(b"<message"):
            try:
                rep = self._semi_guard(stanza)
            except Exception as e:
                report_error("chat-semi", e)
                rep = None
            if rep is not None:
                return rep
        if not stanza.startswith(b"<presence"):
            if stanza.startswith(b"<iq"):
                head = stanza[:_start_tag_end(stanza)]
                if CHAT_BOT_PUSH_ID.encode("ascii") in head:
                    _chat_dbg_add("rpush", self.tag + b"Antwort des Clients abgefangen: " + _dbg_skeleton(stanza))
                    return b""                  # Antwort auf unseren Roster-Push - kennt der Server nicht
                self._query(stanza)
            if b"league_of_legends" in stanza or b"<valorant" in stanza:
                _chat_dbg_add("other", self.tag + stanza[:600])
            return stanza
        head = stanza[:_start_tag_end(stanza)]
        if _RE_X_DIRECTED.search(head):        # an Lobby-/Party-Chat gerichtet oder unavailable
            _chat_dbg_add("dir", self.tag + stanza[:400])
            return stanza
        self.last = stanza
        self._own(stanza)
        out = self._out(stanza, status)
        _chat_dbg_add("up", self.tag + _dbg_raw_games(stanza) + out)
        return out

    def _semi_guard(self, stanza):
        """2.8.0-dev4: eigene Nachrichten, die mit ";" beginnen, gehen NIE an Riot (Team/Party/All/Fluestern) -
        auch wenn Animationen/Uebersetzer aus sind oder der Befehl vertippt ist. Was die Funktionen kennen, haben
        _ChatTr/_ChatFx vorher schon ersetzt. Ausnahme: reine Smileys wie ;) ;D ;P."""
        head_end = _start_tag_end(stanza)
        if head_end is None:
            return None
        head = stanza[:head_end]
        if head.endswith(b"/>"):
            return None
        typ = _fx_attrs(head).get("type") or "normal"
        if typ not in ("groupchat", "chat", "normal"):
            return None
        m = _RE_BODY.search(stanza)
        if not m:
            return None
        body = _xml_untext(m.group(1).decode("utf-8", "replace")).strip()
        if not body.startswith(";") or _RE_SEMI_EMOTE.match(body):
            return None
        now = time.time()
        if now - self.semi_at >= CHAT_SEMI_NOTE_GAP:
            self.semi_at = now
            short = body if len(body) <= 40 else body[:39] + "…"
            self.notes.append(_bot_text("chat_semi_blocked", msg=short))
        record_feature("chat_semi_blocked")
        _chat_dbg_add("semi", self.tag + b"eigene ;-Nachricht zurueckgehalten (" + typ.encode("ascii", "replace") + b")")
        return b""

    def feed(self, data, status):
        buf = self.buf + data
        out = []
        while buf:
            hits = [(buf.find(b"<" + n), n) for n in _STANZA_NAMES]
            hits = [h for h in hits if h[0] >= 0]
            if not hits:
                keep = 0
                for k in range(min(len(b"<presence") - 1, len(buf)), 0, -1):
                    tail = buf[-k:]
                    if any((b"<" + n).startswith(tail) for n in _STANZA_NAMES):
                        keep = k
                        break
                out.append(buf[:len(buf) - keep])
                buf = buf[len(buf) - keep:]
                break
            i, name = min(hits)
            if i:
                out.append(buf[:i])
                buf = buf[i:]
            end = _stanza_end(buf, name)
            if end is None:
                if len(buf) > CHAT_BUF_MAX:
                    out.append(buf)
                    buf = b""
                break
            if end < 0:
                out.append(buf[:len(name) + 1])
                buf = buf[len(name) + 1:]
                continue
            out.append(self._one(buf[:end], status))
            buf = buf[end:]
        self.buf = buf
        res = b"".join(out)
        if buf:
            self.clean = False
        elif res.strip():
            self.clean = res.rstrip()[-1:] == b">"
        return res

    def replay(self, status):
        if not self.last:
            return b""
        # Neue id: dieselbe Stanza-id noch einmal koennte der Server als Wiederholung verwerfen
        self.replays += 1
        stanza = _RE_X_ID.sub(lambda m: m.group(1) + m.group(2) + m.group(3) + b"-ry%d" % self.replays + m.group(2),
                              self.last, count=1)
        out = self._out(stanza, status)
        _chat_dbg_add("replay", self.tag + _dbg_raw_games(stanza) + out)
        return out


def _sock_send(sock, data, limit=30.0):
    view = memoryview(data)
    deadline = time.time() + limit
    while view:
        try:
            n = sock.send(view)
            view = view[n:]
        except (ssl.SSLWantWriteError, ssl.SSLWantReadError, BlockingIOError):
            if time.time() > deadline:
                raise TimeoutError("send")
            select.select([], [sock], [], 1.0)


class _ChatConn:
    """Eine Verbindung Riot Client <-> Chat-Server. Ein Thread besitzt beide TLS-Sockets
    (OpenSSL mag kein gleichzeitiges Lesen und Schreiben aus zwei Threads)."""

    def __init__(self, cli, up):
        self.cli, self.up = cli, up
        self.filt = _PresenceFilter()
        self.roster = _RosterInjector()
        self.down = _DownTracker()
        self.resend = False
        self.since = time.time()
        self.outbox = []            # DMs des Chat-Freundes an den Riot Client
        self.bot_ver = False        # False = Presence des Chat-Freundes noch nicht geschickt, sonst bot_sig()
        self.own = None             # eigene JID ohne Ressource (aus der bind-Antwort), nur fuer die Diagnose
        self.own_full = None        # ... und mit Ressource (fuer to='...' des Chat-Freundes, nur Testschalter)
        _chat_conn_seq["n"] += 1
        self.n = _chat_conn_seq["n"]
        self.filt.tag = b"c%d " % self.n
        self.in_shapes = set()      # schon geloggte Formen eingehender Presences (Diagnose)
        self.roster_logged = False
        self.intro_at = 0.0
        self.roster_at = 0.0        # wann die Roster-Antwort (mit Kontakt) durch war
        self.bot_first = 0.0        # erste Presence des Kontakts
        self.bot_again = list(CHAT_BOT_RESEND)
        self.bot_sends = 0
        self.pushed = False
        self.rpush_seen = 0
        self.bind_at = 0.0          # Anmeldung fertig (bind-Antwort mit eigener JID)
        self.no_roster = False
        self.fx = _ChatFx()
        self.filt.fx = self.fx
        self.tr = _ChatTr()
        self.filt.tr = self.tr

    def _to_client(self):
        """Eigene Meldungen an den Riot Client - nur zwischen zwei Stanzas."""
        if not self.down.boundary():
            return
        a = self.cli
        now = time.time()
        while self.filt.raw:
            _sock_send(a, self.filt.raw.pop(0))
        if not self.roster.done:
            # Neuverbindung (z. B. Dienst nach Update neu gestartet): der Riot Client kennt seine Freundesliste
            # schon und fragt sie nicht neu ab -> nie eine Roster-Antwort, der Kontakt blieb offline
            if not (self.bind_at and now - self.bind_at >= CHAT_BOT_NO_ROSTER):
                return
            if not self.no_roster:
                self.no_roster = True
                _chat_dbg_add("roster", b"c%d keine Roster-Abfrage - Kontakt trotzdem melden" % self.n)
                if not self.roster_at:
                    self.roster_at = self.bind_at       # Wartezeit auf die eigene Presence ab der Anmeldung
        if not self.roster_at:
            self.roster_at = now
        own_ready = self.filt.last is not None or now - self.roster_at >= CHAT_BOT_WAIT_OWN
        why = None
        if self.bot_ver is False or self.bot_ver != self.filt.bot_sig():
            why = b"" if own_ready else None
        elif self.bot_first and self.bot_again and now - self.bot_first >= self.bot_again[0]:
            self.bot_again.pop(0)
            why = b"again "
        if (why is None and _bot_opts["push"] and not self.pushed and self.bot_first
                and now - self.bot_first >= CHAT_BOT_PUSH_AFTER):
            # wie "Freund angenommen": Roster-Push mit dem Kontakt, danach seine Presence
            self.pushed = True
            to = (b" to='" + self.own_full + b"'") if self.own_full and re.fullmatch(
                rb"[^'\"<>&\s]{3,200}", self.own_full) else b""
            _sock_send(a, b"<iq type='set' id='%s-%d'%s><query xmlns='jabber:iq:riotgames:roster'>%s</query></iq>"
                       % (CHAT_BOT_PUSH_ID.encode("ascii"), self.n, to, _bot_roster_item()))
            _chat_dbg_add("rpush", b"c%d Roster-Push mit Kontakt geschickt" % self.n)
            why = b"push "
        if why is not None:
            self.bot_ver = self.filt.bot_sig()
            pres = _bot_presence(self.filt, self.own_full)
            _sock_send(a, pres)
            self.bot_sends += 1
            if not self.bot_first:
                self.bot_first = now
            _chat_dbg_add("bot", b"c%d %s" % (self.n, why) + _dbg_raw_games(pres) + _dbg_skeleton(pres))
            if not self.intro_at:
                self.intro_at = time.time() + CHAT_BOT_INTRO_DELAY
        if self.intro_at > 0 and time.time() >= self.intro_at:
            self.intro_at = -1
            if not _chat.get("intro"):
                _chat["intro"] = True
                _chat_save()
                self.outbox.insert(0, _bot_text("chat_bot_intro", status=_chat["status"]))
        while self.outbox:
            _sock_send(a, _bot_message(self.outbox.pop(0)))
        for st in self.tr.take_down():
            _sock_send(a, st)

    def run(self):
        a, b = self.cli, self.up
        a.setblocking(False)
        b.setblocking(False)
        while True:
            if self.resend:
                self.resend = False
                data = self.filt.replay(_chat["status"])
                if data:
                    _sock_send(b, data)
            while self.filt.commands:
                cmd = _bot_command(self.filt.commands.pop(0))
                if cmd in CHAT_STATUSES and cmd != _chat["status"]:
                    chat_set_status(cmd)            # schreibt allen Verbindungen eine DM
                elif cmd in CHAT_STATUSES or cmd == "status":
                    self.outbox.append(_bot_text("chat_bot_is", status=_chat["status"]))
                else:
                    self.outbox.extend(_chat_help_dms())
            if self.fx.dms:
                self.outbox.extend(self.fx.dms)
                del self.fx.dms[:]
            if self.tr.dms:
                self.outbox.extend(self.tr.dms)
                del self.tr.dms[:]
            if self.filt.notes:
                self.outbox.extend(self.filt.notes)
                del self.filt.notes[:]
            self._to_client()
            now = time.time()
            if self.filt.clean:
                st = self.fx.tick(now)
                if st:
                    _sock_send(b, st)
                st = self.tr.take_up()
                if st:
                    _sock_send(b, st)
            wait = self.fx.due(now)
            if self.tr.pending():
                wait = 0.05 if wait is None else min(wait, 0.05)
            ready = [s for s in (a, b) if s.pending()]
            if not ready:
                ready = select.select([a, b], [], [], 0.5 if wait is None else max(0.02, min(0.5, wait)))[0]
            for s in ready:
                try:
                    data = s.recv(65536)
                except (ssl.SSLWantReadError, ssl.SSLWantWriteError, BlockingIOError):
                    continue
                if not data:
                    return
                if s is a:
                    data = self.filt.feed(data, _chat["status"])
                    if data:
                        _sock_send(b, data)
                else:
                    data = self.roster.feed(data)
                    if data:
                        self.down.feed(data)
                        self._watch_down(data)
                        try:
                            self.fx.echo(data)
                            self.fx.incoming(data, self.own)
                        except Exception as e:
                            report_error("chatfx", e)
                        try:
                            self.tr.incoming(data, self.own)
                        except Exception as e:
                            report_error("chattr", e)
                        _sock_send(a, data)

    def _watch_down(self, data):
        """Diagnose: was der Server als eigene Presence zurueckmeldet (best effort, nur ganze Stanzas im Block)."""
        try:
            if self.own is None:
                m = re.search(rb"<jid>([^<@/]{1,80}@[^<@/]{1,80})(/[^<]{1,80})?</jid>", data)
                if m:
                    self.own = m.group(1)
                    self.own_full = m.group(1) + (m.group(2) or b"")
                    self.bind_at = time.time()
            if self.roster.done and not self.roster_logged:
                self.roster_logged = True
                _chat_dbg_add("roster", b"c%d Kontakt in die Freundesliste eingefuegt" % self.n)
            if (self.roster_logged and self.rpush_seen < CHAT_RPUSH_LOG and b"riotgames:roster" in data
                    and re.search(rb"<iq[^>]*type=['\"]set['\"]", data)):
                # Vorlage: wie sieht ein echter Roster-Push aus (Freund angenommen/entfernt)?
                self.rpush_seen += 1
                m = re.search(rb"<iq[^>]*type=['\"]set['\"]", data)
                k = data.find(b"</iq>", m.start())
                st = data[m.start():k + 5] if k >= 0 else data[m.start():m.start() + 1500]
                _chat_dbg_add("rpush", b"c%d vom Server: " % self.n + _dbg_skeleton(st[:4000], True))
            if len(self.in_shapes) < CHAT_IN_SHAPES and b"<presence" in data:
                # Vorlage: wie sehen Presences ECHTER Freunde auf DIESER Verbindung aus (je Form einmal)?
                for m in re.finditer(rb"<presence\s[^>]*>", data):
                    if m.group(0).endswith(b"/>"):
                        continue
                    k = data.find(b"</presence", m.end())
                    if k < 0:
                        break
                    st = data[m.start():data.find(b">", k) + 1]
                    if (len(st) > 6000 or CHAT_BOT_ID.encode("ascii") in st
                            or (self.own and re.search(rb"from=['\"]" + re.escape(self.own), m.group(0)))):
                        continue
                    shape = b",".join(re.findall(rb"<([A-Za-z0-9_.:]+)", st))
                    if shape in self.in_shapes:
                        continue
                    self.in_shapes.add(shape)
                    _chat_dbg_add("in", b"c%d " % self.n + _dbg_raw_games(st) + _dbg_skeleton(st, True))
                    if len(self.in_shapes) >= CHAT_IN_SHAPES:
                        break
            if self.own and b"<presence" in data:
                for m in re.finditer(rb"<presence\s[^>]*?from=['\"]" + re.escape(self.own) + rb"[/'\"]", data):
                    head = _start_tag_end(data, m.start())
                    if head is None:
                        continue
                    if data[head - 2:head] == b"/>":
                        end = head
                    else:
                        k = data.find(b"</presence", head)
                        end = len(data) if k < 0 else data.find(b">", k) + 1
                    _chat_dbg_add("echo", b"c%d " % self.n + data[m.start():end])
        except Exception:
            pass


def _chat_upstream_connect(host, port):
    ctxs = [ssl.create_default_context()]
    if _CERTIFI_CTX:
        ctxs.append(_CERTIFI_CTX)
    last = None
    for ctx in ctxs:
        raw = socket.create_connection((host, port), timeout=15)
        try:
            return ctx.wrap_socket(raw, server_hostname=host)
        except ssl.SSLCertVerificationError as e:
            last = e
            raw.close()
    raise last


def _chat_handle(raw):
    cli = up = conn = None
    try:
        raw.settimeout(20)
        ctx = _chat["ctx"]
        if ctx is None:
            return
        try:
            cli = ctx.wrap_socket(raw, server_side=True)
        except (ssl.SSLError, OSError) as e:
            _chat_note("tls-client: %s" % e)     # z.B. der Riot Client lehnt das Zertifikat ab
            return
        target = _chat["upstream"]
        if not target:
            _chat_note("no-upstream")
            return
        try:
            up = _chat_upstream_connect(target[0], target[1])
        except Exception as e:
            _chat_note("upstream: %s" % e)
            return
        conn = _ChatConn(cli, up)
        with _chat_lock:
            _chat["conns"].append(conn)
            _chat_dbg_add("conn+", "%d offen, Ziel %s" % (len(_chat["conns"]), target[0]))
        _chat["err"] = ""
        conn.run()
    except Exception as e:
        if not isinstance(e, (ConnectionError, TimeoutError, ssl.SSLError, OSError)):
            report_error("chat-proxy", e)
    finally:
        if conn is not None:
            with _chat_lock:
                if conn in _chat["conns"]:
                    _chat["conns"].remove(conn)
                    _chat_dbg_add("conn-", "%d offen" % len(_chat["conns"]))
        for s in (cli, up, raw):
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass


def _chat_accept_loop(sock):
    while True:
        try:
            raw, _addr = sock.accept()
        except OSError:
            time.sleep(1.0)
            continue
        threading.Thread(target=_chat_handle, args=(raw,), daemon=True).start()


def _chat_bind(pair):
    cfg = ThreadingHTTPServer(("127.0.0.1", pair[0]), _ChatCfgHandler)
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        s.bind(("127.0.0.1", pair[1]))
        s.listen(8)
    except OSError:
        cfg.server_close()
        raise
    return cfg, s


def _chat_start():
    """Startet beide Proxys (einmalig). True = laufen."""
    with _chat_lock:
        if _chat["cfgSrv"] is not None:
            return True
        ThreadingHTTPServer.allow_reuse_address = False
        pairs = list(CHAT_PORT_PAIRS)
        if _chat["ports"] in pairs:
            pairs.remove(_chat["ports"])
        if _chat["ports"]:
            pairs.insert(0, _chat["ports"])
        for pair in pairs:
            try:
                cfg, sock = _chat_bind(pair)
            except OSError:
                continue
            cfg.daemon_threads = True
            _chat["cfgSrv"], _chat["chatSock"] = cfg, sock
            if _chat["ports"] != pair:
                _chat["ports"] = pair
                _chat_save()
            threading.Thread(target=cfg.serve_forever, daemon=True).start()
            threading.Thread(target=_chat_accept_loop, args=(sock,), daemon=True).start()
            return True
        _chat_note("ports-busy")
        return False


def _chat_watcher():
    """Haelt das Zertifikat frisch, solange die Funktion benutzt wird."""
    while True:
        try:
            if _chat["used"]:
                _chat_start()
                _chat_cert_ensure()
        except Exception as e:
            report_error("chat-watch", e)
        time.sleep(1800)


# ---------------------------- Riot Client starten ----------------------------

def _riot_client_path():
    p = os.path.join(os.environ.get("ProgramData") or r"C:\ProgramData", "Riot Games", "RiotClientInstalls.json")
    try:
        with open(p, "r", encoding="utf-8-sig") as fh:
            data = json.load(fh)        # Riots Datei - nie umbenennen/anfassen (darum nicht _load_json)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    for key in ("rc_default", "rc_live", "rc_beta"):
        path = data.get(key)
        if isinstance(path, str) and path.lower().endswith(".exe") and os.path.isfile(path):
            return path
    return None


def _riot_client_cmdline():
    """Kommandozeile(n) des laufenden Riot Clients (leer = laeuft nicht)."""
    ps = ("Get-CimInstance Win32_Process -Filter \"Name='%s'\" | "
          "ForEach-Object { $_.CommandLine }" % RIOT_CLIENT_PROC)
    try:
        out = _ps_text(ps, 15)
    except Exception:
        return None
    return out.strip()


def _chat_rc_state(force=False):
    """'none' (kein Riot Client), 'ours' (ueber RankYoinker gestartet) oder 'foreign'."""
    with _chat_lock:
        if _chat["conns"]:
            return "ours"
    t, val = _chat["rc"]
    # "foreign" aendert sich nur durch einen Neustart des Clients - seltener nachsehen (PowerShell ist teuer)
    if not force and val is not None and time.time() - t < (CHAT_RC_TTL * 6 if val == "foreign" else CHAT_RC_TTL):
        return val
    if not _image_running(RIOT_CLIENT_PROC):
        val = "none"
    else:
        cmd = _riot_client_cmdline()
        ports = _chat["ports"]
        if cmd is None:
            val = "foreign"
        elif ports and ("127.0.0.1:%d" % ports[0]) in cmd:
            val = "ours"
        elif not cmd:
            val = "none"
        else:
            val = "foreign"
    _chat["rc"] = (time.time(), val)
    return val


def _riot_kill_all():
    for name in RIOT_KILL_PROCS:
        try:
            _sp_run(["taskkill", "/F", "/IM", name], capture_output=True, timeout=15,
                           creationflags=CREATE_NO_WINDOW)
        except Exception:
            pass
    _task_cache.clear()
    deadline = time.time() + 12
    while time.time() < deadline and _image_running(RIOT_CLIENT_PROC):
        time.sleep(0.5)
        _task_cache.pop(RIOT_CLIENT_PROC, None)
    time.sleep(2.0)          # der Riot Client braucht etwas, bis Ports/Dateien frei sind


def _riot_spawn(path, product, patchline="live"):
    args = [path, "--client-config-url=http://127.0.0.1:%d" % _chat["ports"][0]]
    if product:
        args += ["--launch-product=%s" % product, "--launch-patchline=%s" % (patchline or "live")]
    # Ueber "start": dann ist nicht der Dienst der Elternprozess - ein Neustart/Update des Dienstes
    # (taskkill /T) darf den Riot Client nicht mitreissen.
    _sp_popen(["cmd", "/c", "start", ""] + args, creationflags=CREATE_NO_WINDOW, close_fds=True)


# ---------------------------- Automatisch umleiten ----------------------------
# Startet jemand VALORANT/League/Riot Client ganz normal (Desktop-Symbol), laeuft der Chat an RankYoinker
# vorbei und Offline/Mobil wirkt nicht. Solange noch kein Spiel offen ist, beendet der Dienst diesen Client
# sofort wieder und startet ihn ueber den Proxy neu - mit demselben Spiel, das gestartet werden sollte.
CHAT_AUTO_TICK = 1.5
CHAT_AUTO_YOUNG = 120.0      # nur ein frisch gestarteter Client bekommt sein Spiel (--launch-product) wieder mit
CHAT_AUTO_MAX = 2            # hoechstens so viele automatische Neustarts ...
CHAT_AUTO_WINDOW = 300.0     # ... in diesem Zeitraum (Schutz vor Schleifen, z. B. wenn sich der Client selbst aktualisiert)
CHAT_GAME_PROCS = (VALORANT_PROC, VALORANT_LAUNCHER, "LeagueClient.exe", "LeagueClientUx.exe",
                   "League of Legends.exe", "LoR.exe")
_rc_restart_lock = threading.Lock()
_chat_auto = {"seen": None, "hist": []}


def _riot_client_procs():
    """[(pid, alter_s, kommandozeile)] aller laufenden RiotClientServices.exe, None = Abfrage fehlgeschlagen."""
    ps = ("Get-CimInstance Win32_Process -Filter \"Name='%s'\" | ForEach-Object { "
          "'{0}|{1}|{2}' -f $_.ProcessId, [int]((Get-Date) - $_.CreationDate).TotalSeconds, $_.CommandLine }"
          % RIOT_CLIENT_PROC)
    try:
        out = _ps_text(ps, 15)
    except Exception:
        return None
    procs = []
    for line in out.splitlines():
        parts = line.strip().split("|", 2)
        if len(parts) == 3 and parts[0].isdigit():
            try:
                age = float(parts[1])
            except ValueError:
                age = 1e9
            procs.append((int(parts[0]), age, parts[2]))
    return procs


def _chat_game_open():
    for name in CHAT_GAME_PROCS:
        _task_cache.pop(name, None)          # frisch nachsehen, nicht 2 s alt
        if _image_running(name):
            return True
    return False


def _chat_launch_args(cmd):
    """Spiel + Patchline aus der Kommandozeile des normal gestarteten Clients."""
    m = re.search(r"--launch-product[= ]\"?([A-Za-z0-9_]{1,40})", cmd or "")
    if not m:
        return None, "live"
    pl = re.search(r"--launch-patchline[= ]\"?([A-Za-z0-9_]{1,40})", cmd)
    return m.group(1), (pl.group(1) if pl else "live")


def _chat_auto_tick():
    st = _chat_auto
    # Auch bei "Online": sonst wirkt ein spaeterer Wechsel auf Offline erst nach einem Neustart des Riot Clients
    # (Nutzer-Test 2.6.4: nach dem Ruecksetzen auf Online wurde nie umgeleitet). Wer die Funktion nie
    # benutzt hat (used=False), bleibt unberuehrt.
    if not (_chat["used"] and _chat["auto"]):
        return None
    with _chat_lock:
        if _chat["conns"]:
            return None
    pids = _image_pids(RIOT_CLIENT_PROC)
    if not pids:
        st["seen"] = None
        return None
    if pids == st["seen"]:
        return None                          # diesen Client schon beurteilt (unserer, Spiel offen, ...)
    procs = _riot_client_procs()
    if not procs:
        return None
    ports = _chat["ports"]
    mark = ("127.0.0.1:%d" % ports[0]) if ports else None
    if mark and any(mark in cmd for _, _, cmd in procs):
        st["seen"] = pids
        return "ours"
    if not any(cmd for _, _, cmd in procs):
        st["seen"] = pids                    # Kommandozeile nicht lesbar -> nichts riskieren
        return "unknown"
    if _chat_game_open():
        st["seen"] = pids                    # Spiel laeuft schon -> nie automatisch beenden
        return "game"
    now = time.time()
    st["hist"] = [t for t in st["hist"] if now - t < CHAT_AUTO_WINDOW]
    if len(st["hist"]) >= CHAT_AUTO_MAX:
        st["seen"] = pids
        _chat_note("auto-loop")
        return "loop"
    path = _riot_client_path()
    if not path or not _chat_start() or not _chat_cert_ensure() or not _chat_ready():
        st["seen"] = pids                    # ohne Zertifikat/DNS wuerde der Neustart nichts bringen
        return "not-ready"
    young = [p for p in procs if p[1] <= CHAT_AUTO_YOUNG]
    product, patchline = _chat_launch_args(young[0][2]) if young else (None, "live")
    with _rc_restart_lock:
        if _chat_game_open():                # zwischendurch gestartet?
            st["seen"] = pids
            return "game"
        _riot_kill_all()
        _riot_spawn(path, product, patchline)
    st["hist"].append(now)
    st["seen"] = None
    _chat["autoAt"] = now
    _chat["rc"] = (0.0, None)
    record_feature("chat_auto")
    return "restarted"


def _chat_auto_loop():
    while True:
        try:
            res = _chat_auto_tick()
            if res and res != "ours":
                _chat_dbg_add("auto", res)       # warum (nicht) umgeleitet wurde
        except Exception as e:
            report_error("chat-auto", e)
            time.sleep(10)
        time.sleep(CHAT_AUTO_TICK)


def chat_set_auto(on):
    with _chat_lock:
        _chat["auto"] = bool(on)
        _chat_save()
    _chat_auto["seen"] = None
    return chat_state()


def chat_state():
    rc = _chat_rc_state()
    with _chat_lock:
        conns = len(_chat["conns"])
    return {
        "ok": True,
        "status": _chat["status"],
        "used": _chat["used"],
        "running": _chat["cfgSrv"] is not None,
        "certOk": _chat["ctx"] is not None,
        "dnsOk": _chat_dns_ok() if _chat["used"] else None,
        "rc": rc,
        "connected": conns > 0,
        "rewrote": _chat["rewrote"],
        "inGame": bool(_image_running(VALORANT_PROC) or _image_running(LOL_GAME_PROC)),
        "rcFound": _riot_client_path() is not None,
        "auto": _chat["auto"],
        "autoAt": int(_chat["autoAt"]),
        "err": _chat["err"] if time.time() - _chat["errAt"] < 600 else "",
    }


def chat_set_status(status):
    if status not in CHAT_STATUSES:
        return {"ok": False, "error": "bad-status"}
    with _chat_lock:
        changed = _chat["status"] != status
        _chat["status"] = status
        _chat["chosen"] = True
        if status != "online":
            _chat["used"] = True
        _chat_save()
        conns = list(_chat["conns"])
    _chat_auto["seen"] = None               # z. B. Online -> Offline: normal gestarteten Client jetzt umleiten
    if changed:
        _chat_dbg_add("status", "-> " + status)
        note = _bot_text("chat_bot_now", status=status)
        for c in conns:
            c.resend = True
            c.outbox.append(note)           # DM vom Chat-Freund "RankYoinker"
        record_feature("chat_" + status)
    return chat_state()


def chat_launch(game, restart=False):
    """Startet den Riot Client (+ Spiel) ueber unseren Proxy. Laeuft er schon ohne uns, braucht es
    restart=True (vorher im Overlay bestaetigt) - dann werden Client und Spiele beendet."""
    if game not in CHAT_PRODUCTS:
        return {"ok": False, "error": "bad-game"}
    path = _riot_client_path()
    if not path:
        return {"ok": False, "error": "no-riot-client"}
    with _chat_lock:
        if not _chat["used"]:
            _chat["used"] = True
            _chat_save()
    if not _chat_start():
        return {"ok": False, "error": "ports-busy"}
    if not _chat_cert_ensure(now_ok=True):
        return {"ok": False, "error": "no-cert", "detail": _chat["certErr"]}
    _chat["dns"] = (0.0, False)
    if not _chat_dns_ok():
        return {"ok": False, "error": "no-dns"}
    rc = _chat_rc_state(force=True)
    if rc == "foreign":
        if not restart:
            st = chat_state()
            st.update({"ok": False, "error": "needs-restart"})
            return st
        with _rc_restart_lock:
            _riot_kill_all()
            _riot_spawn(path, CHAT_PRODUCTS[game])
    else:
        _riot_spawn(path, CHAT_PRODUCTS[game])
    _chat["rc"] = (0.0, None)
    record_feature("chat_launch")
    return {"ok": True, "restarted": rc == "foreign"}


# ============================ Chat-Animationen (2.7.5-dev1) ============================
# Pixel-Art-Animationen im VALORANT-Chat (Idee + Grafiken: valorant-chat-bot von dsk.wtf, chat_fx.py).
# Laeuft ueber den Chat-Proxy des Online-Status: tippt man im Match-/Team-/Party-Chat z. B. ";skull GG",
# ersetzt der Proxy den Befehl durch das erste Bild (gleiche Nachrichten-id) und schickt danach die
# weiteren Bilder mit DERSELBEN id - VALORANT ersetzt dann den Inhalt der Nachricht. Text-Befehle
# (;rank, ;session, ;8ball) gehen als neue Nachricht raus, ;help kommt als DM vom Kontakt "RankYoinker".
# Standard: nur eigene Befehle; "team" = auch Mitspieler im Team-/Party-Chat (nie Gegner im All-Chat).
CHATFX_GAP = 0.3            # Mindestabstand zweier Sendungen je Verbindung (Riot verwirft zu schnelle)
CHATFX_ACK_MAX = 1.5        # so lange auf das Echo des vorigen Bildes warten (sonst koennen sich Bilder ueberholen)
CHATFX_ACK_LAG = 7.0        # ... und so lange, sobald die Verbindung nachweislich Echos liefert (Riot haengt mal 4-6 s)
CHATFX_GAP_BLIND = 0.6      # Mindestabstand, wenn der Server gar kein Echo schickt
CHATFX_JOB_GAP = 0.8        # Pause zwischen zwei Animationen
CHATFX_QUEUE = 3            # so viele Befehle duerfen warten ...
CHATFX_MAX_WAIT = 25.0      # ... hoechstens so lange, sonst verworfen
CHATFX_COOL_USER = 8.0      # Mitspieler: je Person hoechstens alle 8 s
CHATFX_COOL_ANY = 2.5       # Mitspieler: insgesamt hoechstens alle 2,5 s
CHATFX_SPEEDS = ("slow", "normal", "fast")
CHATFX_WHO = ("self", "team")
_RE_FX_ATTR = re.compile(rb"\s(id|to|from|type)\s*=\s*(['\"])(.*?)\2", re.S)
_RE_FX_MUC = re.compile(r"^[^@\s'\"<>&]{1,200}@ares-(?:coregame|pregame|parties)[a-z0-9.\-]{0,120}$", re.I)
_chatfx_mod = {"mod": None, "err": None}
_chatfx_stats = {"played": 0, "last": None, "lastAt": 0.0, "muc": 0.0}


def _chat_fx_mod():
    """chat_fx.py neben dem Dienst laden (per Pfad: das eingebettete Python haengt den Skriptordner nicht an sys.path)."""
    if _chatfx_mod["mod"] is None and _chatfx_mod["err"] is None:
        try:
            import importlib.util
            path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "chat_fx.py")
            spec = importlib.util.spec_from_file_location("ry_chat_fx", path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            mod.PROVIDERS["rank"] = _chatfx_rank_text
            mod.PROVIDERS["session"] = _chatfx_session_text
            _chatfx_mod["mod"] = mod
        except Exception as e:
            _chatfx_mod["err"] = str(e)[:200]
            report_error("chatfx", e)
    return _chatfx_mod["mod"]


def _chatfx_cfg():
    fx = _chat.get("fx")
    if not isinstance(fx, dict):
        fx = _chat["fx"] = {}
    fx.setdefault("on", False)
    if fx.get("who") not in CHATFX_WHO:
        fx["who"] = "self"
    if fx.get("speed") not in CHATFX_SPEEDS:
        fx["speed"] = "normal"
    try:
        fx["loops"] = max(1, min(3, int(fx.get("loops", 2))))
    except (TypeError, ValueError):
        fx["loops"] = 2
    off = fx.get("off")
    fx["off"] = sorted({str(x)[:20] for x in off if isinstance(x, str)})[:80] if isinstance(off, list) else []
    return fx


def _chatfx_on():
    fx = _chat.get("fx")
    return isinstance(fx, dict) and bool(fx.get("on"))


_RANK_NAMES_EN = ["Unranked", "Unranked", "Unranked", "Iron 1", "Iron 2", "Iron 3", "Bronze 1", "Bronze 2", "Bronze 3",
                  "Silver 1", "Silver 2", "Silver 3", "Gold 1", "Gold 2", "Gold 3", "Platinum 1", "Platinum 2",
                  "Platinum 3", "Diamond 1", "Diamond 2", "Diamond 3", "Ascendant 1", "Ascendant 2", "Ascendant 3",
                  "Immortal 1", "Immortal 2", "Immortal 3", "Radiant"]


def _chatfx_rank_text(_arg):
    """;rank - eigener Rang aus dem Rang-Speicher (laeuft im eigenen Thread, darf Riot fragen)."""
    me = _account.get("puuid")
    if not me:
        return None
    r = _mmr_fetch(me) or {}
    tier, rr, peak = r.get("rank"), r.get("rr"), r.get("peakRank")
    name = lambda t: _RANK_NAMES_EN[t] if isinstance(t, int) and 0 <= t < len(_RANK_NAMES_EN) else "Unranked"
    out = "RankYoinker » " + name(tier)
    if isinstance(tier, int) and tier > 2 and isinstance(rr, int):
        out += " · %d RR" % rr
    if isinstance(peak, int) and peak > 2:
        out += " · Peak " + name(peak) + (" (%s)" % r["peakRankAct"] if r.get("peakRankAct") else "")
    return out


def _chatfx_session_text(_arg):
    s = session_state()
    if not s.get("n"):
        return "RankYoinker » Session: no matches yet"
    out = "RankYoinker » Session: %dW %dL" % (s.get("w") or 0, s.get("l") or 0)
    if s.get("d"):
        out += " %dD" % s["d"]
    if isinstance(s.get("rr"), int):
        out += " · %+d RR" % s["rr"]
    st = s.get("streak")
    if st:
        out += " · %d %s streak" % (st["n"], "win" if st["kind"] == "w" else "loss")
    return out


def _fx_attrs(head):
    return {m.group(1).decode("ascii"): _xml_untext(m.group(3).decode("utf-8", "replace")) for m in _RE_FX_ATTR.finditer(head)}


def _fx_room(addr):
    """Raum-JID ohne Nick, ohne den doppelten Foederations-Anhang (…pvp.net.eu1.pvp.net)."""
    room = (addr or "").split("/", 1)[0]
    low = room.lower()
    if low.count(".pvp.net") > 1:
        room = room[:low.index(".pvp.net") + len(".pvp.net")]
    return room if _RE_FX_MUC.match(room) else None


def _fx_stanza(muc, mid, text):
    return ("<message id='%s' to='%s' type='groupchat'><body>%s</body></message>"
            % (_xml_text(mid), _xml_text(muc), _xml_text(text))).encode("utf-8")


class _ChatFx:
    """Animationen EINER Chat-Verbindung. Wird nur aus dem Thread der Verbindung benutzt
    (ausser `ready`, das Text-Befehle aus ihrem Hilfsthread fuellen)."""

    def __init__(self):
        self.jobs = []              # wartende: {"muc","id","steps":[(text,delay)],"at","label"}
        self.cur = None             # laufende
        self.next_at = 0.0
        self.last_send = 0.0
        self.ready = []             # fertige Text-Antworten aus Hilfsthreads
        self.dms = []               # Texte fuer eine DM vom Kontakt (;help)
        self.cool = {}              # Mitspieler -> letzter Befehl
        self.cool_any = 0.0
        self.carry = b""            # angefangene eingehende <message> (Mitspieler-Befehle)
        self.wait = None            # (id, Text, gesendet um): Bild, dessen Echo vom Server noch fehlt
        self.ecarry = b""           # angefangene eingehende <message> (Echo)
        self.acked = False          # auf dieser Verbindung kam schon ein Echo
        self.misses = 0             # Echos in Folge ausgeblieben (ab 2: nur noch nach Zeit senden)
        self.acks = [0, 0, 0.0]     # laufende Animation: Echos, ausgeblieben, laengste Laufzeit (Diagnose)

    # ---- Befehle erkennen ----
    def outgoing(self, stanza):
        """Eigene Nachricht Richtung Server. None = unveraendert weiter, sonst Ersatz (b"" = verschlucken)."""
        head_end = _start_tag_end(stanza)
        if head_end is None:
            return None
        a = _fx_attrs(stanza[:head_end])
        if a.get("type") != "groupchat":
            return None
        muc = a.get("to") or ""
        if not _fx_room(muc):
            return None
        _chatfx_stats["muc"] = time.time()
        m = _RE_BODY.search(stanza)
        if not m:
            return None
        body = _xml_untext(m.group(1).decode("utf-8", "replace"))
        if not body.lstrip().startswith(";"):
            return None
        mod = _chat_fx_mod()
        cfg = _chatfx_cfg()
        parsed = mod.parse(body, frozenset(cfg["off"])) if mod else None
        if not parsed:
            return None
        name, arg = parsed
        if name == "help":
            self.dms.extend(_chat_help_dms())
            return b""
        cmd = mod.BY_NAME.get(name)
        if cmd is not None and cmd.text is not None:
            self._text_job(mod, name, arg, muc, cfg)
            return b""                       # Befehl selbst nicht posten, Antwort kommt als neue Nachricht
        steps = mod.plan(name, arg, loops=cfg["loops"], speed=cfg["speed"])
        if not steps:
            return None
        if self.cur:                         # neue Animation -> laufende springt ans Ende
            self.cur["steps"] = self.cur["steps"][-2:] if len(self.cur["steps"]) > 2 else self.cur["steps"]
        first, delay = steps[0]
        now = time.time()
        self.jobs.append({"muc": muc, "id": a.get("id") or ("ry-fx-" + secrets.token_hex(6)), "steps": steps[1:],
                          "at": now, "label": name, "first_delay": delay, "first_at": now})
        self.last_send = now
        self._sent(self.jobs[-1]["id"], first, now)
        _chatfx_played(name)
        return _RE_BODY.sub(lambda _m: b"<body>" + _xml_text(first).encode("utf-8") + b"</body>", stanza, count=1)

    def _text_job(self, mod, name, arg, muc, cfg):
        def run():
            try:
                steps = mod.plan(name, arg, loops=cfg["loops"], speed=cfg["speed"])
                if steps:
                    self.ready.append({"muc": muc, "id": "ry-fx-" + secrets.token_hex(6), "steps": steps,
                                       "at": time.time(), "label": name, "fresh": True})
                    _chatfx_played(name)
            except Exception as e:
                report_error("chatfx", e)
        threading.Thread(target=run, daemon=True).start()

    def incoming(self, data, own):
        """Befehle von Mitspielern (nur Einstellung "team"): Team-/Party-Chat, nie All-Chat, nie Verlauf."""
        if not _chatfx_on() or _chatfx_cfg()["who"] != "team":
            self.carry = b""
            return
        buf = self.carry + data
        if b"<message" not in buf:
            self.carry = b""
            return
        pos = 0
        while True:
            i = buf.find(b"<message", pos)
            if i < 0:
                self.carry = b""
                return
            end = _stanza_end(buf[i:], b"message")
            if end is None:
                self.carry = buf[i:] if len(buf) - i < 65536 else b""
                return
            if end < 0:
                pos = i + 8
                continue
            self._incoming_one(buf[i:i + end], own)
            pos = i + end

    def _incoming_one(self, st, own):
        head_end = _start_tag_end(st)
        if head_end is None or b"<body" not in st or b"urn:xmpp:delay" in st or b"<delay" in st:
            return
        a = _fx_attrs(st[:head_end])
        if a.get("type") != "groupchat" or (a.get("id") or "").startswith("ry-fx-"):
            return
        src = a.get("from") or ""
        room = _fx_room(src)
        if not room or "/" not in src:
            return
        local = room.split("@", 1)[0].lower()
        if "ares-coregame" in room.lower() and "all" in local:   # Raum-Namen sind sonst Hex (kein "l")
            return                             # All-Chat: Gegner duerfen nichts ausloesen
        who = src.split("/", 1)[1].split("@", 1)[0]
        if not who or (own and own.split(b"@", 1)[0].decode("utf-8", "replace") == who):
            return                             # eigene Nachricht (Echo) - die lief schon ueber outgoing()
        m = _RE_BODY.search(st)
        body = _xml_untext(m.group(1).decode("utf-8", "replace")) if m else ""
        if not body.lstrip().startswith(";"):
            return
        mod = _chat_fx_mod()
        cfg = _chatfx_cfg()
        parsed = mod.parse(body, frozenset(cfg["off"])) if mod else None
        if not parsed or parsed[0] == "help":
            return
        now = time.time()
        if now - self.cool_any < CHATFX_COOL_ANY or now - self.cool.get(who, 0.0) < CHATFX_COOL_USER:
            return
        if len(self.jobs) + len(self.ready) >= CHATFX_QUEUE:
            return
        self.cool_any = self.cool[who] = now
        if len(self.cool) > 64:
            self.cool = {k: v for k, v in self.cool.items() if now - v < 60}
        name, arg = parsed
        cmd = mod.BY_NAME.get(name)
        if cmd is not None and cmd.text is not None:
            if name in ("rank", "session"):
                return                         # Rang/Session sind die EIGENEN Daten - nicht fuer andere posten
            self._text_job(mod, name, arg, room, cfg)
            return
        steps = mod.plan(name, arg, loops=cfg["loops"], speed=cfg["speed"])
        if steps:
            self.jobs.append({"muc": room, "id": "ry-fx-" + secrets.token_hex(6), "steps": steps, "at": now,
                              "label": name, "fresh": True})
            _chatfx_played(name)

    # ---- senden ----
    def _sent(self, mid, text, now):
        self.wait = (mid, text, now)
        self.ecarry = b""

    def echo(self, data):
        """Eigenes Bild vom Server zurueck = verarbeitet, erst dann darf das naechste raus. Ohne das kamen Bilder bei
        kurzem Haenger gebuendelt an und ein aelteres ueberschrieb ein neueres."""
        if self.wait is None:
            return
        buf = self.ecarry + data
        pos = 0
        while self.wait is not None:
            i = buf.find(b"<message", pos)
            if i < 0:
                self.ecarry = buf[-8:]         # "<mess" am Ende des Lesepakets
                return
            end = _stanza_end(buf[i:], b"message")
            if end is None:
                self.ecarry = buf[i:] if len(buf) - i < 65536 else b""
                return
            if end < 0:
                pos = i + 8
                continue
            self._echo_one(buf[i:i + end])
            pos = i + end
        self.ecarry = b""

    def _echo_one(self, st):
        head_end = _start_tag_end(st)
        m = _RE_BODY.search(st)
        if head_end is None or not m:
            return
        mid, text, at = self.wait
        if _fx_attrs(st[:head_end]).get("id") != mid or _xml_untext(m.group(1).decode("utf-8", "replace")) != text:
            return
        self.wait = None
        self.acked = True
        self.misses = 0
        self.acks[0] += 1
        self.acks[2] = max(self.acks[2], time.time() - at)

    def _gate(self, now):
        """Fruehester Zeitpunkt der naechsten Sendung."""
        blind = self.misses >= 2
        t = max(self.next_at, self.last_send + (CHATFX_GAP_BLIND if blind else CHATFX_GAP))
        if self.wait is not None and not blind:
            t = max(t, self.wait[2] + (CHATFX_ACK_LAG if self.acked else CHATFX_ACK_MAX))
        return t

    def due(self, now):
        """Sekunden bis zur naechsten faelligen Sendung (None = nichts zu tun)."""
        if self.ready:
            self.jobs.extend(self.ready[:])
            del self.ready[:len(self.ready)]
        if not (self.cur or self.jobs):
            return None
        return max(0.0, self._gate(now) - now)

    def tick(self, now):
        """Naechste Stanza fuer den Server oder None. Nur an einer Stanza-Grenze aufrufen."""
        if self.due(now) is None or now < self._gate(now):
            return None
        if self.wait is not None:
            self.misses += 1                   # kein Echo -> trotzdem weiter
            self.acks[1] += 1
            self.wait = None
        if self.cur is None:
            while self.jobs and now - self.jobs[0]["at"] > CHATFX_MAX_WAIT:
                self.jobs.pop(0)               # zu lange gewartet -> verwerfen statt verspaetet spielen
            if not self.jobs:
                return None
            self.cur = self.jobs.pop(0)
            if not self.cur.pop("fresh", False):
                # erstes Bild ging schon als umgeschriebener eigener Befehl raus
                self.next_at = self.cur.pop("first_at", now) + self.cur.pop("first_delay", 0.5)
                if not self.cur["steps"]:
                    self.cur = None
                    self.next_at = now + CHATFX_JOB_GAP
                return None
        job = self.cur
        text, delay = job["steps"].pop(0)
        if self.jobs and len(job["steps"]) > 2:
            job["steps"] = job["steps"][-2:]   # jemand wartet -> ans Ende springen
        self.last_send = now
        if job["steps"]:
            self.next_at = now + delay
        else:
            self.cur = None
            self.next_at = now + CHATFX_JOB_GAP
            _chat_dbg_add("fx", "%s: Echos %d, ausgeblieben %d, laengstes %d ms"
                          % (job["label"], self.acks[0], self.acks[1], self.acks[2] * 1000))
            self.acks = [0, 0, 0.0]
        self._sent(job["id"], text, now)
        return _fx_stanza(job["muc"], job["id"], text)


def _chatfx_played(name):
    _chatfx_stats["played"] += 1
    _chatfx_stats["last"] = name
    _chatfx_stats["lastAt"] = time.time()
    record_feature("chatfx_play")


def chatfx_state():
    mod = _chat_fx_mod()
    cfg = _chatfx_cfg()
    with _chat_lock:
        conns = len(_chat["conns"])
    return {
        "ok": True, "on": bool(cfg["on"]), "who": cfg["who"], "speed": cfg["speed"], "loops": cfg["loops"],
        "off": list(cfg["off"]), "catalog": mod.catalog() if mod else [], "err": _chatfx_mod["err"],
        "connected": conns > 0, "rc": _chat_rc_state(), "inMatchChat": time.time() - _chatfx_stats["muc"] < 600,
        "played": _chatfx_stats["played"], "last": _chatfx_stats["last"], "lastAt": int(_chatfx_stats["lastAt"] * 1000),
    }


def chatfx_set(body):
    if not isinstance(body, dict):
        return {"ok": False, "error": "bad-body"}
    turn_on = False
    with _chat_lock:
        cfg = _chatfx_cfg()
        if "on" in body:
            turn_on = bool(body["on"]) and not cfg["on"]
            cfg["on"] = bool(body["on"])
        if body.get("who") in CHATFX_WHO:
            cfg["who"] = body["who"]
        if body.get("speed") in CHATFX_SPEEDS:
            cfg["speed"] = body["speed"]
        if "loops" in body:
            try:
                cfg["loops"] = max(1, min(3, int(body["loops"])))
            except (TypeError, ValueError):
                pass
        if isinstance(body.get("off"), list):
            cfg["off"] = body["off"]
            _chatfx_cfg()
        if turn_on and not _chat["used"]:
            _chat["used"] = True               # Proxy + automatisches Umleiten des Riot Clients einschalten
        _chat_save()
    if turn_on:
        _chat_auto["seen"] = None
        record_feature("chatfx_on")

        def warm():
            try:
                _chat_start()
                _chat_cert_ensure(now_ok=True)
            except Exception as e:
                report_error("chatfx", e)
        threading.Thread(target=warm, daemon=True).start()
    return chatfx_state()


def chatfx_preview(name, arg):
    mod = _chat_fx_mod()
    if not mod:
        return {"ok": False, "error": "no-module"}
    name = str(name or "").lower()[:20]
    if name in ("rank", "session"):
        txt = (_chatfx_rank_text if name == "rank" else _chatfx_session_text)("")
        return {"ok": True, "kind": "text", "frames": [[txt or "RankYoinker » …"]], "delay": 0}
    cfg = _chatfx_cfg()
    pv = mod.preview(name, str(arg or "")[:60], loops=1, speed=cfg["speed"])
    if not pv:
        return {"ok": False, "error": "unknown"}
    pv["ok"] = True
    return pv


# ============================ Chat-Uebersetzer (2.8.0-dev2) ============================
# Nutzerwunsch 2026-12-12 ("chat übersetzer wäre insane … integrier das vollständig"). Laeuft im Chat-Proxy
# wie die Animationen: Nachrichten von Mitspielern (Team/Party, auf Wunsch All-Chat und Fluestern) in einer
# fremden Sprache werden uebersetzt und als zusaetzliche Nachricht NUR LOKAL in den eigenen Chat gelegt
# ("[RU] hello guys", gleicher Absender) - an Riot geht dabei nichts. ";tr [sprache] text" uebersetzt eine
# eigene Nachricht vor dem Senden (ohne Sprache: in die zuletzt im Raum erkannte Fremdsprache, sonst Englisch).
# Uebersetzt wird direkt vom PC ueber Google Translate (translate.googleapis.com, ohne Schluessel) - der
# Nachrichtentext geht also an Google, nie an rankyoinker.de. Darum aus, bis man es einschaltet (Hinweis).
CHATTR_LANGS = ("de", "en", "pl", "fr", "es", "tr", "ko", "pt", "ru", "ja")        # Ziel = App-Sprachen
CHATTR_CODES = frozenset(CHATTR_LANGS + (
    "it", "nl", "sv", "cs", "uk", "ro", "hu", "el", "fi", "da", "no", "th", "vi", "id", "ar", "zh", "zh-cn",
    "zh-tw", "bg", "sr", "hr", "sk", "sl", "lt", "lv", "et", "he", "hi", "ms", "tl", "fa", "az", "ka"))
CHATTR_SHOW = ("chat", "dm")
CHATTR_MAX_LEN = 400        # laenger wird abgeschnitten (VALORANT erlaubt ohnehin kaum mehr)
CHATTR_RATE = 40            # hoechstens so viele Anfragen an Google je 60 s
CHATTR_QUEUE = 12           # so viele warten hoechstens ...
CHATTR_MAX_AGE = 8.0        # ... und nicht laenger - danach ist der Chat weiter
CHATTR_PAUSE = 600.0        # nach 429 (zu viele Anfragen) so lange Pause
CHATTR_ERR_REPORT = 600.0   # Fehler hoechstens so oft an die Telemetrie
CHATTR_SLANG = frozenset((
    "gg", "ggs", "ggwp", "wp", "gl", "hf", "glhf", "ff", "ez", "ns", "nt", "nc", "ty", "thx", "np", "lol", "lmao",
    "xd", "xdd", "ok", "okay", "k", "kk", "rip", "omg", "wtf", "brb", "afk", "eco", "buy", "save", "rush", "push",
    "rotate", "a", "b", "c", "mid", "ult", "op", "lul", "kekw", "pog", "gj", "mb", "sry", "sorry", "yes", "no",
    "go", "bruh", "noob", "plant", "defuse", "lurk", "smoke", "flash", "hi", "hey", "yo", "haha", "hahaha", "ah",
    "oh", "ff15", "pls", "plz", "ace", "clutch", "nice", "gogo"))
_RE_TR_LETTER = re.compile(r"[^\W\d_]", re.U)
_RE_TR_WORD = re.compile(r"[^\W\d_]+", re.U)
_RE_TR_CMD = re.compile(r"^\s*;(?:tr|translate)(?:\s+(.*))?$", re.I | re.S)
_chattr_stats = {"n": 0, "sent": 0, "last": None, "lastAt": 0.0, "err": None, "errAt": 0.0, "reportAt": 0.0,
                 "pauseUntil": 0.0, "muc": 0.0}
_chattr_cache = collections.OrderedDict()
_chattr_rate = collections.deque()
_chattr_lock = threading.Lock()
_chattr_q = queue.Queue()
_chattr_worker = {"t": None}


def _chattr_cfg():
    tr = _chat.get("tr")
    if not isinstance(tr, dict):
        tr = _chat["tr"] = {}
    if not isinstance(tr.get("on"), bool):
        tr["on"] = False
    if tr.get("target") not in ("auto",) + CHATTR_LANGS:
        tr["target"] = "auto"
    for k, d in (("en", False), ("all", True), ("dm", False)):
        if not isinstance(tr.get(k), bool):
            tr[k] = d
    if tr.get("show") not in CHATTR_SHOW:
        tr["show"] = "chat"
    return tr


def _chattr_on():
    tr = _chat.get("tr")
    return isinstance(tr, dict) and tr.get("on") is True


def _chattr_target(cfg=None):
    cfg = cfg or _chattr_cfg()
    if cfg["target"] != "auto":
        return cfg["target"]
    lang = _heartbeat_lang()
    return lang if lang in CHATTR_LANGS else "en"


# ---- Sprachen fuer ";tr <sprache> text" (2.9.2-dev2) ----
# chat_langs.json (setup/make_chat_langs.js): alle Google-Sprachen mit Namen in den 10 App-Sprachen, Eigenname und
# passenden Laendern ("turkey" -> tr). Kuerzel gelten nur fuer die gaengigen Sprachen: sonst waere ";tr my bad"
# Birmanisch und ";tr so what" Somali.
CHATTR_CODE_ALIAS = {"zh": "zh-CN", "zh-cn": "zh-CN", "zh-tw": "zh-TW", "he": "iw", "jp": "ja", "kr": "ko", "cn": "zh-CN",
                     "tw": "zh-TW", "ua": "uk", "cz": "cs", "dk": "da", "gr": "el", "vn": "vi", "br": "pt", "pt-br": "pt",
                     "pt-pt": "pt-PT", "fr-ca": "fr-CA", "eng": "en", "ger": "de", "esp": "es", "tur": "tr", "rus": "ru",
                     "jap": "ja", "jpn": "ja", "kor": "ko", "ita": "it", "pol": "pl"}
CHATTR_COMMON = ("en", "de", "tr", "fr", "es", "pt", "ru", "pl", "ko", "ja", "it", "nl", "sv", "cs", "uk", "ro", "hu", "el",
                 "fi", "da", "no", "ar", "zh-CN", "zh-TW", "th", "vi", "id", "hi", "hr", "sr")
# Kuerzel, die am Satzanfang normale Woerter sind ("hi guys", "no rush", "he is mid", "da ist einer", "el ...") - die
# Sprachen gehen weiter ueber den Namen (norwegian, dk, gr ...)
CHATTR_NO_CODE = frozenset(("hi", "no", "he", "da", "el", "et"))
CHATTR_NOT_NAMES = frozenset(("slave", "fang", "blin", "mari", "bench", "sint", "jersey", "finish", "finished", "danke"))
_chattr_names = {"d": None}


def _chattr_norm(s):
    """Vergleichsform: Kleinbuchstaben ohne Akzente, Klammern und Satzzeichen (İ/ı -> i, ł -> l)."""
    s = unicodedata.normalize("NFKD", str(s or "").casefold())
    s = "".join(c for c in s if not ("\u0300" <= c <= "\u036f")).replace("ı", "i").replace("ł", "l")
    return " ".join(re.sub(r"[()\[\],.:;/_’'ʼ\"-]+", " ", unicodedata.normalize("NFC", s)).split())


def _chattr_lang_data():
    d = _chattr_names["d"]
    if d is not None:
        return d
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "chat_langs.json"), "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except Exception as e:
        report_error("chattr", e)
        raw = {"codes": [], "names": {}, "native": [], "regions": {}, "unknown": []}
    codes = raw["codes"]
    order = sorted(range(len(codes)), key=lambda i: (CHATTR_COMMON.index(codes[i]) if codes[i] in CHATTR_COMMON else 99, i))
    find = {}

    def add(name, code):
        for part in [name] + re.split(r"[(（]", name)[:1]:
            n = _chattr_norm(part)
            if len(n) < (4 if n.isascii() else 2) and code not in CHATTR_COMMON or len(n) < 2 or n in CHATTR_NOT_NAMES:
                continue
            if n.isascii() and len(n) < 4 and n not in ("lao",):
                continue
            find.setdefault(n, code)
    for i in order:
        for col in raw["names"].values():
            add(col[i], codes[i])
        if raw["native"][i]:
            add(raw["native"][i], codes[i])
    for code, names in raw["regions"].items():
        for n in names:
            add(n, code)
    for n, c in (("mandarin", "zh-CN"), ("farsi", "fa"), ("persian", "fa"), ("hebrew", "iw"), ("brazilian", "pt"),
                 ("england", "en"), ("usa", "en"), ("america", "en"), ("holland", "nl"), ("turkiye", "tr"), ("turkey", "tr"), ("터키", "tr"),
                 ("터키어", "tr"), ("great britain", "en"), ("uk english", "en"), ("deutschland", "de"), ("holländisch", "nl"),
                 ("czechia", "cs"), ("czech republic", "cs"), ("tagalog", "tl"), ("flemish", "nl"), ("mexican", "es")):
        find.setdefault(_chattr_norm(n), c)
    unknown = {_chattr_norm(n) for n in raw["unknown"]}
    d = {"codes": codes, "names": raw["names"], "find": find,
         "unknown": {n for n in unknown if len(n) >= 4 and n not in find and n not in CHATTR_NOT_NAMES},
         "fuzzy": [n for n, c in find.items() if c in CHATTR_COMMON and n.isascii() and len(n) >= 5]}
    _chattr_names["d"] = d
    return d


def _chattr_lang_name(code):
    d = _chattr_lang_data()
    col = d["names"].get(_heartbeat_lang()) or d["names"].get("en") or []
    try:
        return col[d["codes"].index(code)] or code
    except (ValueError, IndexError):
        return code


def _chattr_split_lang(rest):
    """"turkish hallo" -> ("lang", "tr", "hallo"), ohne Sprache ("none", None, rest),
    unbekannte/vertippte Sprache ("bad", <aehnlicher Name oder None>, <Wort>), "list"/leer ("list", None, "")."""
    rest = rest.strip()
    if not rest or _chattr_norm(rest) in ("list", "help", "langs", "languages", "language", "liste", "sprachen", "hilfe"):
        return "list", None, ""
    tok = rest.split()
    d = _chattr_lang_data()
    for n in range(min(4, len(tok)), 0, -1):    # laengster Name zuerst ("chinese traditional", "south korea")
        code = d["find"].get(_chattr_norm(" ".join(tok[:n])))
        if code:
            return "lang", code, rest.split(None, n)[n].strip() if len(tok) > n else ""
    first = tok[0].strip(":,.").lower()
    if len(tok) > 1 and first not in CHATTR_NO_CODE and (first in CHATTR_CODES or first in CHATTR_CODE_ALIAS):
        return "lang", CHATTR_CODE_ALIAS.get(first, first), rest.split(None, 1)[1].strip()
    if len(tok) > 1:
        word = _chattr_norm(tok[0])
        for n in range(min(3, len(tok) - 1), 0, -1):
            if _chattr_norm(" ".join(tok[:n])) in d["unknown"]:
                return "bad", None, " ".join(tok[:n])
        if len(word) >= 5 and word.isascii() and word not in CHATTR_NOT_NAMES:
            near = difflib.get_close_matches(word, d["fuzzy"], 1, 0.86)
            if near:
                return "bad", near[0], tok[0]
    return "none", None, rest


def _chattr_langs_dms(full=False):
    d = _chattr_lang_data()
    if full:
        col = d["names"].get(_heartbeat_lang()) or d["names"].get("en") or []
        return _dm_pack(_bot_text("chat_tr_langs"), [n + "," for n in sorted(col, key=str.casefold)])
    items = []
    for c in CHATTR_COMMON:
        name = _chattr_lang_name(c)
        if not c.startswith("zh"):
            name = re.split(r"\s*[(（]", name)[0]      # "Portuguese (Brazil)" -> "Portuguese"
        items.append(name + ("," if c in CHATTR_NO_CODE else " (%s)," % c.lower()))
    return _dm_pack(_bot_text("chat_tr_langs"), items + [_bot_text("chat_tr_more", n=max(0, len(d["codes"]) - len(items)))])


def _chattr_base(code):
    return str(code or "").lower().split("-", 1)[0]


def _chattr_worth(text):
    """Lohnt sich eine Uebersetzung? Keine Befehle, keine reinen Zahlen/Smileys, kein reiner Gaming-Slang."""
    t = (text or "").strip()
    if len(t) < 2 or t.startswith(";"):
        return False
    if len(_RE_TR_LETTER.findall(t)) < 2:
        return False
    words = _RE_TR_WORD.findall(t.lower())
    return not (words and all(w in CHATTR_SLANG for w in words))


def _chattr_fail(why):
    now = time.time()
    _chattr_stats["err"] = str(why)[:160]
    _chattr_stats["errAt"] = now
    if now - _chattr_stats["reportAt"] > CHATTR_ERR_REPORT:
        _chattr_stats["reportAt"] = now
        report_error("chattr", why if isinstance(why, BaseException) else RuntimeError(str(why)))


def _chattr_translate(text, target):
    """(Quellsprache, Uebersetzung) oder None. Darf blockieren (nur im Hilfsthread / Test-Anfrage aufrufen)."""
    text = (text or "").strip()[:CHATTR_MAX_LEN]
    if not text:
        return None
    key = (target, text)
    with _chattr_lock:
        hit = _chattr_cache.get(key)
        if hit:
            _chattr_cache.move_to_end(key)
            return hit
        now = time.time()
        if now < _chattr_stats["pauseUntil"]:
            return None
        while _chattr_rate and now - _chattr_rate[0] > 60:
            _chattr_rate.popleft()
        if len(_chattr_rate) >= CHATTR_RATE:
            return None
        _chattr_rate.append(now)
    url = ("https://translate.googleapis.com/translate_a/single?client=gtx&sl=auto&tl=%s&dt=t&q=%s"
           % (urllib.parse.quote(target), urllib.parse.quote(text)))
    try:
        status, data = _http(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"}, timeout=6)
    except Exception as e:
        _chattr_fail(e)
        return None
    if status == 429:
        _chattr_stats["pauseUntil"] = time.time() + CHATTR_PAUSE
        _chattr_fail("google 429 - pause")
        return None
    if status != 200 or not isinstance(data, list) or not data or not isinstance(data[0], list):
        _chattr_fail("google http %s" % status)
        return None
    out = "".join(seg[0] for seg in data[0] if isinstance(seg, list) and seg and isinstance(seg[0], str)).strip()
    src = data[2] if len(data) > 2 and isinstance(data[2], str) else ""
    res = (src.lower(), out)
    with _chattr_lock:
        _chattr_cache[key] = res
        while len(_chattr_cache) > 400:
            _chattr_cache.popitem(last=False)
    _chattr_stats["err"] = None
    return res


def _chattr_loop():
    while True:
        job = _chattr_q.get()
        res = None
        if job.get("must") or time.time() - job["at"] <= CHATTR_MAX_AGE:
            try:
                res = _chattr_translate(job["text"], job["target"])
            except Exception as e:
                _chattr_fail(e)
        elif not job.get("must"):
            continue
        try:
            job["done"](res)
        except Exception as e:
            report_error("chattr", e)


def _chattr_submit(job):
    """job: text, target, done(res), at, must (eigene ;tr-Nachricht: nie verwerfen, notfalls Original senden)."""
    if not job.get("must") and _chattr_q.qsize() >= CHATTR_QUEUE:
        return
    t = _chattr_worker["t"]
    if t is None or not t.is_alive():
        t = _chattr_worker["t"] = threading.Thread(target=_chattr_loop, daemon=True, name="chattr")
        t.start()
    _chattr_q.put(job)


def _chattr_restanza(head, text, keep_id=False):
    """Kopie einer Nachricht (gleicher Kopf: Absender/Raum/Typ) mit neuem Text. keep_id: eigene ;tr-Nachricht
    behaelt ihre id (der Client ordnet das Echo des Servers darueber zu), eingespielte Uebersetzungen bekommen
    eine eigene (ry-tr-…, damit sie die Originalnachricht nicht ersetzen)."""
    if not keep_id:
        nid = ("ry-tr-" + secrets.token_hex(6)).encode("ascii")
        h, n = re.subn(rb"(\sid\s*=\s*)(['\"]).*?\2", lambda m: m.group(1) + b"'" + nid + b"'", head, count=1, flags=re.S)
        head = h if n else head[:-1] + b" id='" + nid + b"'>"
    return head + b"<body>" + _xml_text(text).encode("utf-8") + b"</body></message>"


def _chattr_name(puuid):
    e = _name_cache.get(puuid)
    name = e[1] if isinstance(e, tuple) and len(e) > 1 and isinstance(e[1], str) else ""
    return name.split("#", 1)[0] if name and not _name_hidden(name) else ""


class _ChatTr:
    """Uebersetzer EINER Chat-Verbindung. Ergebnisse kommen aus dem Hilfsthread (darum mit Sperre)."""

    def __init__(self):
        self.carry = b""
        self.down = []          # fertige Stanzas fuer den Client (eingespielte Uebersetzungen)
        self.up = []            # fertige Stanzas fuer den Server (eigene ;tr-Nachrichten)
        self.dms = []           # DMs vom Kontakt (Sprachliste, unbekannte Sprache)
        self.room_lang = {}     # Raum -> zuletzt erkannte Fremdsprache (Ziel fuer ";tr text")
        self.lock = threading.Lock()

    def pending(self):
        return bool(self.down or self.up)

    def take_down(self):
        with self.lock:
            out, self.down = self.down, []
        return out

    def take_up(self):
        with self.lock:
            return self.up.pop(0) if self.up else None

    # ---- eigene Nachricht: ";tr [sprache] text" ----
    def outgoing(self, stanza):
        head_end = _start_tag_end(stanza)
        if head_end is None:
            return None
        head = stanza[:head_end]
        if head.endswith(b"/>"):
            return None
        a = _fx_attrs(head)
        typ = a.get("type")
        if typ not in ("groupchat", "chat"):
            return None
        m = _RE_BODY.search(stanza)
        if not m:
            return None
        body = _xml_untext(m.group(1).decode("utf-8", "replace"))
        c = _RE_TR_CMD.match(body)
        if not c:
            return None
        rest = (c.group(1) or "").strip()
        to = a.get("to") or ""
        room = (_fx_room(to) or to.split("/", 1)[0]) if typ == "groupchat" else to.split("/", 1)[0]
        what, target, text = _chattr_split_lang(rest)
        if what == "list":                     # ";tr" / ";tr list": Hilfe vom Kontakt, nichts senden
            self.dms.extend([_bot_text("chat_help_tr")] + _chattr_langs_dms(full=bool(rest)))
            return b""
        if what == "bad":                      # unbekannte oder vertippte Sprache: lieber nichts senden als Unsinn
            note = _bot_text("chat_tr_unknown", lang=text[:30])
            if target:
                note += " " + _bot_text("chat_tr_maybe", cmd=";tr " + target)
            self.dms.extend([note] + _chattr_langs_dms())
            return b""
        if what == "lang" and not text:        # nur ";tr turkish"
            self.dms.append(_bot_text("chat_tr_empty", cmd=c.group(0).strip()[:40]))
            return b""
        if what == "none":
            target = self.room_lang.get(room) or "en"
        text = text[:CHATTR_MAX_LEN]

        def done(res):
            out = res[1] if res and res[1] else text   # Uebersetzung ging nicht -> Original statt gar nichts
            with self.lock:
                self.up.append(_chattr_restanza(head, out, keep_id=True))
            _chattr_stats["sent"] += 1
            record_feature("chattr_send")
        _chattr_submit({"text": text, "target": target, "done": done, "at": time.time(), "must": True})
        return b""

    # ---- Nachrichten der anderen ----
    def incoming(self, data, own):
        if not _chattr_on():
            self.carry = b""
            return
        buf = self.carry + data
        if b"<message" not in buf:
            self.carry = b""
            return
        pos = 0
        while True:
            i = buf.find(b"<message", pos)
            if i < 0:
                self.carry = b""
                return
            end = _stanza_end(buf[i:], b"message")
            if end is None:
                self.carry = buf[i:] if len(buf) - i < 65536 else b""
                return
            if end < 0:
                pos = i + 8
                continue
            try:
                self._incoming_one(buf[i:i + end], own)
            except Exception as e:
                report_error("chattr", e)
            pos = i + end

    def _incoming_one(self, st, own):
        head_end = _start_tag_end(st)
        if head_end is None or b"<body" not in st or b"urn:xmpp:delay" in st or b"<delay" in st:
            return
        head = st[:head_end]
        if head.endswith(b"/>"):
            return
        a = _fx_attrs(head)
        typ, src = a.get("type"), a.get("from") or ""
        if (a.get("id") or "").startswith("ry-") or CHAT_BOT_ID in src:
            return                             # eigene Einspielungen, Animationen, Kontakt "RankYoinker"
        cfg = _chattr_cfg()
        if typ == "groupchat":
            room = _fx_room(src)
            if not room or "/" not in src:
                return
            who = src.split("/", 1)[1].split("@", 1)[0]
            low, local = room.lower(), room.split("@", 1)[0].lower()
            if "ares-coregame" in low and "all" in local:
                if not cfg["all"]:
                    return
                kind = "all"
            else:
                kind = "party" if "ares-parties" in low else "team"
            _chattr_stats["muc"] = time.time()
        elif typ == "chat":
            if not cfg["dm"]:
                return
            who, room, kind = src.split("@", 1)[0], src.split("/", 1)[0], "dm"
        else:
            return
        if not who or (own and own.split(b"@", 1)[0].decode("utf-8", "replace") == who):
            return                             # eigenes Echo
        m = _RE_BODY.search(st)
        body = _xml_untext(m.group(1).decode("utf-8", "replace")).strip() if m else ""
        if not _chattr_worth(body):
            return
        target = _chattr_target(cfg)
        text = body[:CHATTR_MAX_LEN]
        show, want_en = cfg["show"], cfg["en"]

        def done(res):
            if not res:
                return
            src_lang, out = res
            base = _chattr_base(src_lang)
            if base and base != target:
                self.room_lang[room] = base
            if (not out or not base or base == target or (base == "en" and not want_en and target != "en")
                    or out.casefold() == text.casefold()):
                return
            label = "[%s] " % base.upper()
            if show == "dm":
                name = _chattr_name(who) or {"team": "Team", "party": "Party", "all": "All", "dm": ""}[kind]
                stanza = _bot_message(label + (name + ": " if name else "") + out)
            else:
                stanza = _chattr_restanza(head, label + out)
            with self.lock:
                self.down.append(stanza)
            _chattr_stats["n"] += 1
            _chattr_stats["last"] = base
            _chattr_stats["lastAt"] = time.time()
            record_feature("chattr_shown")
        _chattr_submit({"text": text, "target": target, "done": done, "at": time.time()})


def chattr_state():
    cfg = _chattr_cfg()
    with _chat_lock:
        conns = len(_chat["conns"])
    now = time.time()
    return {
        "ok": True, "on": cfg["on"], "target": cfg["target"], "targetEff": _chattr_target(cfg), "en": cfg["en"],
        "all": cfg["all"], "dm": cfg["dm"], "show": cfg["show"], "langs": list(CHATTR_LANGS),
        "connected": conns > 0, "rc": _chat_rc_state(), "inMatchChat": now - _chattr_stats["muc"] < 600,
        "n": _chattr_stats["n"], "sent": _chattr_stats["sent"], "last": _chattr_stats["last"],
        "lastAt": int(_chattr_stats["lastAt"] * 1000),
        "err": _chattr_stats["err"] if now - _chattr_stats["errAt"] < 300 else None,
        "paused": now < _chattr_stats["pauseUntil"],
    }


def chattr_set(body):
    if not isinstance(body, dict):
        return {"ok": False, "error": "bad-body"}
    turn_on = False
    with _chat_lock:
        cfg = _chattr_cfg()
        if isinstance(body.get("on"), bool):
            turn_on = body["on"] and not cfg["on"]
            cfg["on"] = body["on"]
        if body.get("target") in ("auto",) + CHATTR_LANGS:
            cfg["target"] = body["target"]
        for k in ("en", "all", "dm"):
            if isinstance(body.get(k), bool):
                cfg[k] = body[k]
        if body.get("show") in CHATTR_SHOW:
            cfg["show"] = body["show"]
        if turn_on and not _chat["used"]:
            _chat["used"] = True               # Proxy + automatisches Umleiten des Riot Clients einschalten
        _chat_save()
    if turn_on:
        _chat_auto["seen"] = None
        record_feature("chattr_on")

        def warm():
            try:
                _chat_start()
                _chat_cert_ensure(now_ok=True)
            except Exception as e:
                report_error("chattr", e)
        threading.Thread(target=warm, daemon=True).start()
    return chattr_state()


def chattr_test(body):
    """Probe-Uebersetzung aus den Einstellungen (zaehlt mit gegen das Limit, wie eine echte)."""
    text = str((body or {}).get("text") or "").strip()[:CHATTR_MAX_LEN]
    if not text:
        return {"ok": False, "error": "empty"}
    target = _chattr_target()
    res = _chattr_translate(text, target)
    if not res:
        return {"ok": False, "error": "paused" if time.time() < _chattr_stats["pauseUntil"] else "failed",
                "detail": _chattr_stats["err"]}
    return {"ok": True, "src": _chattr_base(res[0]), "target": target, "text": res[1],
            "same": _chattr_base(res[0]) == target}


# ============================ HTTP ============================

# Antworten werden nur für die eigene Seite freigegeben, nicht mehr für jede
# beliebige Website. Vom Handy läuft alles ohnehin same-origin.
# "rankyoinker" gehoert dazu: install_all.py traegt http://rankyoinker/ in die hosts-Datei
# ein, und Tray/Desktop-Symbol (overlay_url) oeffnen genau diese Adresse. Fehlte bis
# 2.5.0-dev5 - von dort wurde jeder POST (Instalock, Agent waehlen, Update ...) abgelehnt.
_ORIGIN_OK = re.compile(r"^https?://(localhost|127\.0\.0\.1|\[::1\]|vry|rankyoinker)(:\d+)?$", re.I)
_HOST_NAMES_OK = {"localhost", "127.0.0.1", "[::1]", "vry", "rankyoinker"}


class Handler(BaseHTTPRequestHandler):
    timeout = 30

    def log_message(self, *args):
        pass

    def _cors(self):
        """Freigabe nur fuer die eigene Seite. 'null' (file://, aber auch jede
        Webseite mit sandboxed iframe) bekommt seit 2.5.3 keine Freigabe mehr."""
        origin = self.headers.get("Origin")
        if not origin:
            return
        if _ORIGIN_OK.match(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Credentials", "true")
            self.send_header("Vary", "Origin")

    def _send(self, code, body):
        data = body.encode("utf-8", "replace")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self._cors()
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj))

    # ---------------------------- Zugriffsschutz ----------------------------

    def _client_ip(self):
        ip = self.client_address[0] if self.client_address else ""
        return ip[7:] if ip.startswith("::ffff:") else ip

    def _cookie(self, name):
        for part in (self.headers.get("Cookie") or "").split(";"):
            key, _, val = part.strip().partition("=")
            if key == name:
                return urllib.parse.unquote(val)
        return ""

    def _origin_ok_silent(self):
        """Same-Origin-Pruefung OHNE eigene Fehlerantwort (Aufrufer entscheidet
        selbst, was/ob geantwortet wird - siehe _origin_trusted() und
        _authorized() unten). _is_local() (Quell-IP) allein reicht nicht als
        Schutz: eine ganz normale, im selben Browser geoeffnete fremde
        Webseite kann per fetch()/Formular problemlos einen POST gegen
        http://localhost:1101 schicken - der kommt technisch genauso von
        127.0.0.1 wie ein Aufruf von unserer eigenen Seite. _cors() half
        hier nicht: das steuert nur, ob der Aufrufer die ANTWORT lesen darf,
        nicht ob der Request ueberhaupt ausgefuehrt wird. Ohne diese Pruefung
        liess sich z.B. /api/rankyoinker/self-update von JEDER geoeffneten
        Webseite aus missbrauchen, praktisch Remote Code Execution
        (Community-Sicherheitsbericht, 2026-09-28).
        Erlaubt: kein Origin-Header (kommt von einem echten Browser-POST
        praktisch nie vor, nur von curl/Tools) und unsere eigenen Origins
        (_ORIGIN_OK - localhost/127.0.0.1/vry/rankyoinker, jeder Port)."""
        origin = self.headers.get("Origin")
        # "null" (Seite per file:// geoeffnet) war bis 2.5.2 erlaubt - den Origin kann aber
        # JEDE Webseite erzeugen (sandboxed iframe, data:-URL) und damit den Dienst
        # fernsteuern und auslesen (Sicherheitspruefung 2026-10-17). Seit 2.5.3 nicht mehr.
        return (not origin) or bool(_ORIGIN_OK.match(origin))

    def _host_ok(self):
        """Gegen DNS-Rebinding (seit 2.5.3): Eine fremde Webseite kann ihren eigenen
        Namen auf 127.0.0.1 zeigen lassen - ihre GET-Anfragen kommen dann ohne Origin
        vom PC selbst und galten als eigene Seite. Erlaubt sind nur unsere Namen und
        IP-Adressen (die lassen sich nicht per DNS umbiegen; das Handy kommt per IP)."""
        host = (self.headers.get("Host") or "").strip().lower()
        if not host:
            return True                      # kein Browser (Browser schicken immer Host)
        if host.startswith("["):
            name = host.split("]", 1)[0] + "]"
        else:
            name = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
        if name in _HOST_NAMES_OK:
            return True
        try:
            ipaddress.ip_address(name.strip("[]"))
            return True
        except ValueError:
            return False

    def _host_check(self):
        if self._host_ok():
            return True
        self.close_connection = True
        self._json({"ok": False, "error": "Unbekannter Host - abgelehnt."}, 403)
        return False

    def _origin_trusted(self):
        if self._origin_ok_silent():
            return True
        self._json({"ok": False, "error": "Anfrage nicht von dieser Seite - abgelehnt."}, 403)
        return False

    def _ovl_check(self):
        """Nur das Spiel-Overlay (game_overlay.py): vom PC selbst und mit dem Token, das der
        Dienst ihm beim Start in DATA_DIR/game-overlay.json mitgibt."""
        token = self.headers.get("X-RY-Ovl") or ""
        if _is_local(self._client_ip()) and token and hmac.compare_digest(token, _ovl["token"]):
            return True
        self._json({"ok": False, "error": "forbidden"}, 403)
        return False

    def _local_only(self):
        """Kopplung verwalten und sicherheitskritische PC-Aktionen (Self-
        Update!) duerfen nur vom PC selbst UND von unserer eigenen Seite aus
        kommen — sonst koennte sich ein gekoppeltes Handy weitere Geraete
        dazuholen, oder schlimmer, jede beliebige im Browser offene
        Webseite den PC fernsteuern (siehe _origin_ok_silent())."""
        if not _is_local(self._client_ip()):
            self._json({"ok": False, "error": "Nur am PC selbst möglich."}, 403)
            return False
        return self._origin_trusted()

    def _authorized(self):
        """Fuer LOKALE Aufrufer zusaetzlich zur IP auch die Herkunft pruefen
        (siehe _origin_ok_silent()) - sonst koennte jede im Browser offene
        fremde Webseite genau wie unsere eigene Seite Aktionen ausloesen
        (Instalock, Loadout aendern, Dodge, ...). Gekoppelte Handys sind
        davon nicht betroffen: die authentifizieren sich ueber das
        Kopplungs-Cookie (pair_check), nicht ueber die Quell-IP, und deren
        Origin ist ohnehin die tatsaechliche LAN-Adresse, nicht localhost."""
        if _is_local(self._client_ip()):
            return self._origin_ok_silent()
        return pair_check(self._cookie(PAIR_COOKIE), self._client_ip())

    def _deny(self, msg, page):
        """Fremdes Geraet ohne Kopplung: Seite bekommt einen Hinweis, die
        Schnittstellen ein sauberes 403."""
        if not page:
            self._json({"ok": False, "error": msg, "needsPairing": True}, 403)
            return
        # Kein %-Formatieren: im CSS stecken Prozentzeichen
        html = (
            "<!doctype html><html lang=de><meta charset=utf-8>"
            "<meta name=viewport content='width=device-width,initial-scale=1'>"
            "<title>RankYoinker — nicht gekoppelt</title>"
            "<style>html,body{height:100%;margin:0}body{display:flex;align-items:center;"
            "justify-content:center;background:#0e1015;color:#e6e8ef;"
            "font:16px/1.5 system-ui,-apple-system,Segoe UI,sans-serif;padding:24px;"
            "text-align:center}div{max-width:420px}h1{font-size:20px;margin:0 0 10px}"
            "p{margin:0;color:#9aa0b0}</style>"
            "<div><h1>Dieses Gerät ist nicht gekoppelt</h1><p>"
            + msg.replace("&", "&amp;").replace("<", "&lt;")
            + "</p></div>"
        )
        data = html.encode("utf-8")
        self.send_response(403)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _safe(self, fn):
        """Ruft eine Riot-Funktion auf und verpackt Fehler als saubere JSON-Antwort."""
        try:
            self._json(fn())
        except RiotError as e:
            self._json({"ok": False, "error": str(e)})
        except Exception as e:
            report_error("api " + urllib.parse.urlparse(self.path).path, e)
            self._json({"ok": False, "error": "%s: %s" % (type(e).__name__, e)})

    def do_OPTIONS(self):
        # Der Vorab-Check des Browsers darf nicht an der Kopplung scheitern
        if not self._host_check():
            return
        self.send_response(204)
        self._cors()
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if not self._host_check():
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length > POST_MAX_BYTES:             # nichts davon lesen (Speicher), Verbindung zu
            self.close_connection = True
            self._json({"ok": False, "error": "too_large"}, 413)
            return
        raw = self.rfile.read(length) if length > 0 else b""
        try:
            body = json.loads(raw) if raw and path != "/api/share/upload" else {}
        except Exception:
            body = {}

        if not self._authorized():
            self._deny("Koppel es am PC neu über „Handy verbinden“.", False)
            return

        if path == "/api/pair/start":
            if self._local_only():
                self._safe(lambda: pair_start(body.get("host")))
        elif path == "/api/pair/cancel":
            if self._local_only():
                self._safe(pair_cancel)
        elif path == "/api/pair/revoke":
            if self._local_only():
                self._safe(lambda: pair_revoke(body.get("id"), bool(body.get("all"))))

        elif path.startswith("/api/party/"):
            action = path.rsplit("/", 1)[-1]
            self._safe(lambda: party_action(action, body))
        elif path == "/api/problem-report":
            self._safe(lambda: problem_report_send(body.get("text"), body.get("contact"), bool(body.get("logs"))))
        elif path == "/api/dodge":
            self._safe(dodge_pregame)
        elif path == "/api/share/upload":
            q = urllib.parse.parse_qs(parsed.query)
            self._safe(lambda: share_upload(raw, (q.get("game") or [""])[0], (q.get("match") or [""])[0]))
        elif path == "/api/agent/select":
            self._safe(lambda: agent_action("select", body.get("agent")))
        elif path == "/api/agent/lock":
            self._safe(lambda: agent_action("lock", body.get("agent")))
        elif path == "/api/loadout/apply":
            self._safe(lambda: put_loadout(body))
        elif path == "/api/loadout/cosmetic":
            self._safe(lambda: put_cosmetics(body))
        elif path == "/api/set-lang":
            local = _is_local(self._client_ip())
            self._safe(lambda: set_rpc_lang(body.get("lang"), auto=bool(body.get("auto")), local=local))
        elif path == "/api/set-perf":
            local = _is_local(self._client_ip())
            self._safe(lambda: set_perf_mode(body.get("on"), local=local))
        elif path == "/api/set-accent":
            local = _is_local(self._client_ip())
            self._safe(lambda: set_accent(body.get("accent"), local=local))
        elif path == "/api/set-update-channel":
            local = _is_local(self._client_ip())
            self._safe(lambda: set_update_channel(body.get("channel"), local=local))
        elif path == "/api/set-usage-stats":
            local = _is_local(self._client_ip())
            self._safe(lambda: set_usage_stats(body.get("on"), local=local))
        elif path == "/api/presets/save":
            self._safe(lambda: preset_save(body.get("name"), body.get("data")))
        elif path == "/api/presets/delete":
            self._safe(lambda: preset_delete(body.get("name")))
        elif path == "/api/presets/import":
            self._safe(lambda: preset_import(body.get("presets")))
        elif path == "/api/encounters/record":
            self._safe(lambda: encounters_record(body.get("matchId"), body.get("players")))
        elif path == "/api/notes":
            self._safe(lambda: note_set(body.get("puuid"), body.get("text"), body.get("tags"), body.get("name")))
        elif path == "/api/chat/status":
            self._safe(lambda: chat_set_status(body.get("status")))
        elif path == "/api/chat/auto":
            # Darf Riot Client beenden -> nur am PC selbst
            if self._local_only():
                self._safe(lambda: chat_set_auto(bool(body.get("on"))))
        elif path == "/api/chat/bot-test":
            # Diagnose: Form der Presence des lokalen Kontakts "RankYoinker" umstellen (geht nur an den eigenen Client)
            if self._local_only():
                self._safe(lambda: chat_bot_test(body))
        elif path == "/api/chatfx":
            # Schaltet ggf. den Chat-Proxy ein (startet spaeter den Riot Client neu) -> nur am PC selbst
            if self._local_only():
                self._safe(lambda: chatfx_set(body))
        elif path == "/api/chattr":
            # schaltet ggf. den Chat-Proxy ein -> nur am PC selbst
            if self._local_only():
                self._safe(lambda: chattr_set(body))
        elif path == "/api/chattr/test":
            if self._local_only():
                self._safe(lambda: chattr_test(body))
        elif path == "/api/chat/launch":
            # Beendet ggf. Riot Client und Spiele -> nur am PC selbst
            if self._local_only():
                self._safe(lambda: chat_launch(body.get("game"), bool(body.get("restart"))))
        elif path == "/api/instalock/arm":
            self._safe(lambda: instalock_arm(body))
        elif path == "/api/instalock/disarm":
            self._safe(instalock_disarm)
        elif path == "/api/instalock/answer":
            self._safe(lambda: instalock_answer(str(body.get("answer") or "")))
        elif path == "/api/instalock/always":
            self._safe(lambda: instalock_set_always(body.get("on")))
        elif path == "/api/ovl/action":
            if self._ovl_check():
                self._safe(lambda: ovl_action(body))
        elif path == "/api/ovl/settings":
            if self._local_only():
                self._safe(lambda: set_ovl_settings(body))
        elif path == "/api/ovl/preview":
            if self._local_only():
                self._safe(lambda: ovl_preview(game="lol" if body.get("game") == "lol" else None))

        elif path == "/api/lol/queue/setQueue":
            self._safe(lambda: lol_queue_action("setQueue", body))
        elif path == "/api/lol/queue/roles":
            self._safe(lambda: lol_queue_action("roles", body))
        elif path == "/api/lol/queue/search":
            self._safe(lambda: lol_queue_action("search"))
        elif path == "/api/lol/queue/cancel":
            self._safe(lambda: lol_queue_action("cancel"))
        elif path == "/api/lol/queue/leave":
            self._safe(lambda: lol_queue_action("leave"))
        elif path == "/api/lol/readycheck/accept":
            self._safe(lol_accept_ready_check)
        elif path == "/api/lol/autoaccept":
            self._safe(lambda: lol_set_auto_accept(body.get("on", True)))
        elif path == "/api/lol/champselect/select":
            self._safe(lambda: lol_champ_action(body.get("actionId"), body.get("championId"), False))
        elif path == "/api/lol/champselect/lock":
            self._safe(lambda: lol_champ_action(body.get("actionId"), body.get("championId"), True))
        elif path == "/api/lol/presets/ban":
            self._safe(lambda: lol_presets_set_ban(body.get("position"), body.get("slot", 0),
                                                     body.get("championId"), body.get("name")))
        elif path == "/api/lol/presets/pick":
            self._safe(lambda: lol_presets_set_pick(body.get("position"), body.get("slot", 0),
                                                     body.get("championId"), body.get("name")))
        elif path == "/api/lol/autobuild":
            self._safe(lambda: lol_set_auto_build(body.get("on", True)))
        elif path == "/api/lol/build/apply":
            self._safe(lambda: lol_apply_build(body.get("championId"), body.get("setup")))
        elif path == "/api/lol/presets/auto":
            self._safe(lambda: lol_presets_set_auto(body.get("ban"), body.get("pick")))

        elif path == "/api/rankyoinker/self-update":
            # Nur vom PC selbst UND von unserer eigenen Seite - nicht über ein
            # gekoppeltes Handy auslösbar (_local_only()). Nimmt bewusst KEINE
            # downloadUrl/sha256 mehr aus dem Request entgegen - siehe
            # trigger_self_update()/_resolve_official_update(): die holt
            # beides selbst per eigenem HTTPS-Aufruf, damit der Aufrufer
            # (frueher: einfach das Request-Body) nicht mehr bestimmen kann,
            # welche Datei als "verifiziert" gilt.
            if self._local_only():
                self._safe(trigger_self_update)
        elif path == "/api/rankyoinker/auto-update":
            # Auto-Update: simulieren / stoppen / sofort / gesehen - nur vom PC selbst
            if self._local_only():
                self._safe(lambda: auto_update_action(body))

        # /start, /shutdown, /stop waren frueher GET-Endpunkte - fuer den
        # lokalen PC-Aufrufer inzwischen egal (der braucht seit dem 2026-09-28
        # Fix ohnehin einen vertrauenswuerdigen Origin), aber fuer ein
        # gekoppeltes Handy pruefte _authorized() hier nur das Pairing-Cookie,
        # ohne Origin-Check. Das Cookie ist SameSite=Lax, wird also auch bei
        # einer normalen (Top-Level-)Navigation zu einer fremden Seite noch
        # mitgeschickt - als GET reichte z.B. ein simples <img src="http://
        # <im-LAN-erreichbarer-PC>:1101/shutdown"> auf einer beliebigen
        # Webseite, um den PC des gekoppelten Handys stumm herunterzufahren.
        # Als POST verschickt kein Browser das Cookie mehr cross-site (Lax
        # deckt nur Top-Level-GET-Navigationen ab), was genau diese Luecke
        # schliesst (Community-Sicherheitsbericht, 2026-09-29).
        # /start und /stop gehoerten zu den alten Start/Stop-Knoepfen der Seite und
        # wurden seit deren Entfernung von nichts mehr aufgerufen - mit 2.5.5 raus.
        elif path == "/shutdown":
            # Alles beenden, auch dieser Dienst (nur über stop_vry.bat)
            self._json({"ok": True, "running": False, "shuttingDown": True})
            try:
                self.wfile.flush()
            except Exception:
                pass
            stop_everything()

        else:
            self._json({"ok": False, "error": "unbekannter Endpunkt"}, 404)

    def _send_page(self):
        """Liefert index.html aus, damit die Seite unter http://localhost:1101
        (bzw. http://vry) erreichbar ist statt ueber einen file://-Pfad."""
        path = os.path.join(BASE, "index.html")
        try:
            with open(path, "rb") as fh:
                data = fh.read()
        except Exception:
            self._json({"ok": False, "error": "index.html nicht gefunden"}, 404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _read_lines(self):
        path = newest_log()
        if not path:
            return "", []
        try:
            return os.path.basename(path), _log_tail(path)[0]
        except Exception as e:
            return os.path.basename(path), ["[Fehler beim Lesen der Log-Datei: %s]" % e]

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        q = urllib.parse.parse_qs(parsed.query)
        is_page = path in ("/", "/index.html", "/vry")
        if not self._host_check():
            return

        # Lesezeichen-Symbol ist harmlos und muss auch ohne Kopplung kommen -
        # iOS holt das Home-Bildschirm-Icon teils ohne Cookies.
        if path in _APP_ICONS:
            data = base64.b64decode(_APP_ICONS[path])
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Cache-Control", "public, max-age=86400")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        # Start-Link einer Handy-Verknuepfung aus 2.5.0-dev2..dev14 (start_url des
        # damaligen Manifests): Token pruefen, als Cookie setzen.
        if q.get("d") and is_page:
            token = q["d"][0]
            if not pair_check(token, self._client_ip()):
                self._deny("Diese App-Verknüpfung gilt nicht mehr (Gerät entkoppelt). "
                           "Kopple das Handy am PC neu und füge die App danach erneut hinzu.", True)
                return
            self.send_response(303)
            self.send_header("Location", "/")
            self.send_header("Set-Cookie",
                             "%s=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Lax"
                             % (PAIR_COOKIE, token, PAIR_MAX_AGE))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        # QR-Code eingescannt: Code einlösen, Token als Cookie setzen und die
        # Adresse gleich wieder säubern, damit der Code nicht im Verlauf landet.
        if q.get("p"):
            token = pair_claim(q["p"][0], self.headers.get("User-Agent"), self._client_ip())
            if not token:
                self._deny("Der Kopplungscode ist abgelaufen oder wurde schon benutzt. "
                           "Erzeuge am PC einen neuen.", is_page)
                return
            self.send_response(303)
            self.send_header("Location", "/")
            self.send_header("Set-Cookie",
                             "%s=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Lax"
                             % (PAIR_COOKIE, token, PAIR_MAX_AGE))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if not self._authorized():
            self._deny("Scanne am PC den QR-Code unter „Handy verbinden“, "
                       "dann darf dieses Gerät mitlesen.", is_page)
            return

        if is_page:
            self._send_page()

        elif path == "/img":
            got = img_get((q.get("u") or [""])[0])
            if not got:
                self.send_response(404)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
            else:
                data, ctype = got
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "public, max-age=604800")
                self.send_header("X-Content-Type-Options", "nosniff")
                # oeffentliche Bilder - darf jede Herkunft ins Canvas zeichnen (auch file://)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                try:
                    self.wfile.write(data)
                except OSError:
                    pass

        elif path == "/favicon.ico":
            self._send(204, "")

        elif path == "/api/languages":
            # Liste der verfuegbaren Sprachen = einfach die Dateinamen in
            # lang/ - siehe LANG_DIR oben. Neue Sprache = neue Datei, kein
            # Code hier muss dafuer angefasst werden.
            try:
                codes = sorted(
                    f[:-5] for f in os.listdir(LANG_DIR)
                    if f.endswith(".json") and _LANG_CODE_RE.match(f[:-5])
                )
            except Exception:
                codes = []
            self._json({"ok": True, "codes": codes})

        elif path.startswith("/lang/") and path.endswith(".json"):
            code = path[len("/lang/"):-len(".json")]
            if not _LANG_CODE_RE.match(code):
                self._json({"ok": False, "error": "ungueltiger Sprachcode"}, 400)
            else:
                try:
                    with open(os.path.join(LANG_DIR, code + ".json"), "r", encoding="utf-8") as fh:
                        self._send(200, fh.read())
                except Exception:
                    self._json({"ok": False, "error": "Sprachdatei nicht gefunden"}, 404)

        elif path == "/api/pair":
            if self._local_only():
                self._safe(pair_state)

        elif path.startswith("/log"):
            name, lines = self._read_lines()
            out = {"file": name, "log": _redact_log("".join(lines[-500:])),
                   "progress": parse_progress(lines)}
            out.update(proc_state())
            self._json(out)

        elif path.startswith("/status"):
            _page_seen["ts"] = time.time()    # Seite offen -> Vorladen lohnt sich
            _, lines = self._read_lines()
            # Der Instalock kommt hier bewusst mit: Startet der Dienst neu und
            # nimmt ein Scharfschalten wieder auf, merkt die Seite das sonst
            # nicht — sie fragt /api/instalock nur, solange sie es selbst kennt.
            with _il_lock:
                il = {"on": bool(_il["on"]), "gen": _il["gen"]}
            out = {"appVersion": APP_VERSION,
                   "progress": parse_progress(lines), "game": game_state(),
                   "instalock": il, "activeGame": detect_active_game(),
                   "lol": lol_gamestate()}
            out.update(proc_state())
            out.update(account_state())
            self._json(out)

        elif path == "/api/rankyoinker/auto-update":
            if self._local_only():
                self._safe(auto_update_state)

        elif path == "/api/rankyoinker/self-update/progress":
            # Fortschritt des laufenden Updates (Download in Bytes, Phase) fuers Update-Fenster
            if self._local_only():
                self._safe(self_update_progress)

        elif path == "/api/local-config":
            # Liest ausschliesslich fuer den Update-Check gedachte, lokale
            # Einstellungen aus config.json (siehe checkForUpdate() in
            # index.html) - "updateChannel" ("stable"/"dev") - und seit 2.5.4
            # "perfMode" (true/false, null = noch nie gesetzt, siehe set_perf_mode()).
            # Kein Riot-Zugriff noetig, darum ganz oben und ohne try/RiotError.
            try:
                data = _load_json(CONFIG_JSON_FILE)
                channel = str((data or {}).get("updateChannel", "stable")).lower()
                perf = data.get("perfMode")
                accent = _accent_norm(data.get("accent"))
            except Exception:
                channel, perf, accent = "stable", None, None
            self._json({"ok": True, "updateChannel": channel if channel == "dev" else "stable",
                        "perfMode": perf if isinstance(perf, bool) else None,
                        "accent": accent,
                        "usageStats": usage_stats_enabled(),
                        # Spiel-Overlay (2.5.5-dev2): Fenster ueber VALORANT, nur unter Windows
                        "gameOverlay": ovl_settings(), "gameOverlayAvailable": ovl_available()})

        elif path == "/api/session":
            try:
                a = get_auth()
                self._json({"ok": True, "puuid": a["puuid"], "shard": a["shard"],
                            "pod": a["pod"], "version": a.get("version"),
                            "gen": _account["gen"]})
            except RiotError as e:
                self._json({"ok": False, "error": str(e)})
            except Exception as e:
                self._json({"ok": False, "error": "%s: %s" % (type(e).__name__, e)})

        elif path == "/api/problem-report/preview":
            # Zeigt vorab, was "Problem melden" schicken wuerde (gleiche Daten)
            diag, log = problem_diagnostics(q.get("logs", ["0"])[0] == "1")
            self._json({"ok": True, "diag": diag, "log": log})

        elif path == "/api/match-report":
            data = _report_current()
            self._json({"ok": bool(data), "report": data, "pending": bool(_report["pending"])})

        elif path == "/api/match-view":
            self._safe(lambda: match_view((q.get("id") or [""])[0], (q.get("pov") or [""])[0],
                                          (q.get("at") or [""])[0], (q.get("queue") or [""])[0],
                                          (q.get("with") or [""])[0]))

        elif path == "/api/style":
            # Spielstil (2.7.0): nur aus lokal liegenden Match-Kurzfassungen - die Riot-Anfragen dafuer (Matches auf
            # der aktuellen Karte, alte Kurzfassungen neu) laufen im Hintergrund, pending sagt, dass noch etwas kommt
            puuids = [p for p in (q.get("puuids", [""])[0]).split(",") if _is_puuid(p)][:12]
            if not puuids:
                self._json({"ok": False, "error": "keine puuids angegeben"})
                return
            full = (q.get("full", ["0"])[0]) == "1"
            if full:
                record_feature("style_view")
            map_path = (q.get("map", [""])[0] or "").lower()
            if map_path and not map_path.startswith("/game/maps/"):
                map_path = ""
            self._safe(lambda: {"ok": True, "players": style_data(puuids, map_path, full)})

        elif path == "/api/kda":
            puuids = [p for p in (q.get("puuids", [""])[0]).split(",") if p]
            if not puuids:
                self._json({"ok": False, "error": "keine puuids angegeben"})
                return
            try:
                get_auth()
            except Exception as e:
                self._json({"ok": False, "error": str(e)})
                return
            # Die Seite fragt je Spieler einzeln (Kachel erscheint, sobald ihre
            # Daten da sind) - dann direkt in diesem Thread statt ueber den Pool
            rows = ([card_data(puuids[0])] if len(puuids) == 1
                    else list(_pool.map(card_data, puuids[:12])))
            self._json({"ok": True, "players": {r["puuid"]: r for r in rows}})

        elif path == "/api/party":
            self._safe(party_info)

        elif path == "/api/lobby":
            # wie /api/party, zusätzlich Rang/RR/Peak für die Lobby-Karten
            self._safe(lobby_info)

        elif path == "/api/agents/owned":
            self._safe(owned_agents_state)

        elif path == "/api/entitlements":
            self._safe(entitlements)

        elif path == "/api/loadout":
            self._safe(lambda: get_loadout(cached=q.get("cached", ["0"])[0] == "1"))

        elif path == "/api/shop":
            force = (q.get("force", ["0"])[0] or "0") not in ("0", "", "false")
            self._safe(lambda: get_shop(force))

        elif path == "/api/presets":
            self._safe(account_presets)

        elif path == "/api/notes":
            self._safe(notes_all)

        elif path == "/api/encounters":
            ids = [p for p in (q.get("puuids", [""])[0]).split(",") if p]
            self._safe(lambda: encounters_for(ids))

        elif path == "/api/premades":
            # Wer im Match mit wem zusammen in einer Party ist — auch Fremde
            self._safe(premades)

        elif path == "/api/matchid":
            self._safe(current_match_id)

        elif path == "/api/instalock":
            self._json(instalock_state())
        elif path == "/api/chat":
            self._safe(chat_state)
        elif path == "/api/chatfx":
            self._safe(chatfx_state)
        elif path == "/api/chattr":
            self._safe(chattr_state)
        elif path == "/api/chatfx/preview":
            self._safe(lambda: chatfx_preview(q.get("cmd", [""])[0], q.get("arg", [""])[0]))
        elif path == "/api/chat/debug":
            # Diagnose fuer den Online-Status (IDs geschwaerzt). Nur am PC selbst, direkt im Browser aufrufbar.
            if self._local_only():
                data = chat_debug_text().encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        elif path == "/api/ovl/state":
            if self._ovl_check():
                self._safe(ovl_state)

        elif path == "/api/gamestate":
            # Was Riot sagt — unabhängig davon, was vry.exe gerade anzeigt
            self._json(dict(game_state(), ok=True))

        elif path == "/api/rrhistory":
            puuid = q.get("puuid", [""])[0]
            try:
                n = max(3, min(20, int(q.get("n", ["15"])[0])))
            except ValueError:
                n = 15
            # Ohne Puuid (manche Heartbeat-Eintraege sind nur nach Namen
            # verschluesselt) kam hier frueher der Spielername an und landete
            # roh in der Riot-URL -> InvalidURL / UnicodeEncodeError.
            self._safe(lambda: rr_history(puuid, n) if _is_puuid(puuid)
                       else {"ok": False, "error": "Keine Spieler-ID verfügbar."})

        elif path == "/api/playsession":
            record_feature("session_view")
            self._safe(session_state)

        elif path == "/api/mmr-raw":
            # Fuer vry.exe (src/rank.py, seit 2.6.7): Rang-Rohdaten ueber den Dienst, damit Dienst
            # und vry.exe einen Spieler nicht je einmal bei Riot abfragen. Nur vom PC selbst und
            # nicht aus einer Webseite heraus (vry.exe schickt keinen Origin).
            puuid = q.get("puuid", [""])[0]
            if not _is_local(self._client_ip()) or self.headers.get("Origin"):
                self._json({"ok": False, "error": "Nur am PC selbst."}, 403)
            elif not _is_puuid(puuid):
                self._json({"ok": False, "error": "Keine Spieler-ID."})
            else:
                try:
                    raw = mmr_raw(puuid)
                except Exception:
                    raw = None
                if raw is not None and _game.get("matchId") and _mmr_raw_seen["match"] != _game["matchId"]:
                    _mmr_raw_seen["match"] = _game["matchId"]
                    record_feature("rank_shared")        # je Match einmal - zeigt im Dashboard, ob es greift
                # immo: RR-Grenzen der Immortal-Stufen/Radiant im laufenden Act (seit 2.7.0.1)
                self._json({"ok": raw is not None, "data": raw, "immo": _immo_cached()})

        elif path == "/api/player":
            puuid = q.get("puuid", [""])[0]
            try:
                count = max(1, min(50, int(q.get("n", ["5"])[0])))
            except ValueError:
                count = 5
            if not _is_puuid(puuid):
                self._json({"ok": False, "error": "Keine Spieler-ID verfügbar."})
                return
            data = player_stats(puuid, count)
            data["ok"] = "error" not in data
            self._json(data)

        elif path == "/api/pregame":
            try:
                d = pregame_state()
                if d.get("ok") and d.get("matchId"):
                    # erst hier ausrechnen - pregame_state() ist bis zu 0,7 s gecacht
                    d = dict(d, lockIn=round(manual_lock_wait(d["matchId"]), 1))
                self._json(d)
            except RiotError as e:
                self._json({"ok": False, "error": str(e)})
            except Exception as e:
                self._json({"ok": False, "error": "%s: %s" % (type(e).__name__, e)})

        elif path == "/api/dodge":
            # Seit 2.5.3 nur per POST: als GET reichte ein <img src=".../api/dodge"> auf
            # einer beliebigen Webseite, um den Nutzer aus der Agentenauswahl zu werfen
            self._json({"ok": False, "error": "Nur per POST."}, 405)

        elif path == "/api/live":
            # Live-Daten von vry.exe fuers Handy (seit 2.5.3): der WebSocket von vry.exe
            # ist nur noch am PC selbst erreichbar, das Handy holt sie hier - mit Kopplung
            try:
                since = int((q.get("since") or ["-1"])[0])
                wait = float((q.get("wait") or ["0"])[0])
            except ValueError:
                since, wait = -1, 0.0
            self._json(live_state(since, wait))

        elif path == "/api/activegame":
            self._json(detect_active_game())

        elif path == "/api/lol/session":
            try:
                self._json(lol_session())
            except LcuError as e:
                self._json({"ok": False, "error": str(e)})
            except Exception as e:
                self._json({"ok": False, "error": "%s: %s" % (type(e).__name__, e)})

        elif path == "/api/lol/gamestate":
            out = lol_gamestate()
            out["report"] = lol_match_report_state()
            self._json(out)

        elif path == "/api/lol/match-report":
            data = _lol_report_get()
            self._json({"ok": bool(data), "report": data, "pending": bool(_lol_report["pending"])})

        elif path == "/api/lol/lobby":
            self._json(lol_lobby())

        elif path == "/api/lol/searchstate":
            self._json(lol_search_state())

        elif path == "/api/lol/autobuild":
            self._json(lol_auto_build_state())
        elif path == "/api/lol/readycheck":
            self._json(lol_ready_check())

        elif path == "/api/lol/champselect":
            self._json(lol_champ_select())

        elif path == "/api/lol/ranked":
            puuid = q.get("puuid", [""])[0]
            if not puuid:
                self._json({"ok": False, "error": "puuid fehlt"})
                return
            self._json({"ok": True, "puuid": puuid, "ranked": lol_ranked(puuid)})

        elif path == "/api/lol/matches":
            puuid = q.get("puuid", [""])[0]
            try:
                count = max(1, min(10, int(q.get("n", ["5"])[0])))
            except ValueError:
                count = 5
            if not puuid:
                self._json({"ok": False, "error": "puuid fehlt"})
                return
            self._json(lol_match_history(puuid, count))

        elif path == "/api/lol/seasonstats":
            puuid = q.get("puuid", [""])[0]
            try:
                count = max(1, min(30, int(q.get("n", ["20"])[0])))
            except ValueError:
                count = 20
            if not puuid:
                self._json({"ok": False, "error": "puuid fehlt"})
                return
            self._json(lol_season_stats(puuid, count))

        elif path == "/api/lol/live":
            self._json(lol_live_game())

        elif path == "/api/lol/queues":
            self._json(lol_queue_list())

        elif path == "/api/lol/champions":
            self._json(lol_champion_list())

        elif path == "/api/lol/encounters":
            ids = [p for p in (q.get("puuids", [""])[0]).split(",") if p]
            self._safe(lambda: lol_encounters_for(ids))

        elif path == "/api/lol/presets":
            self._json(lol_presets_state())



        else:
            self._json({}, 404)


# ============================ System-Tray-Icon ============================
# Reines ctypes/Win32 statt eines Pakets wie pystray+Pillow - vermeidet eine
# zusaetzliche, binaerlastige Abhaengigkeit im Installer (RankYoinker bringt
# bewusst nur das eingebettete Python + wenige reine Python-Pakete mit, siehe
# python310._pth). Shell_NotifyIcon + eine klassische Win32-Nachrichtenschleife
# sind gut dokumentierte, seit Jahrzehnten stabile APIs.
#
# Laeuft in einem eigenen Daemon-Thread (siehe Aufruf unten in __main__) -
# bewusst NICHT der Haupt-Thread, damit ein Fehler hier (z.B. auf einer
# ungewoehnlichen Windows-Konfiguration) niemals den eigentlichen Log-Server
# mitreisst. Jede Win32-Interaktion ist entsprechend defensiv in try/except
# gekapselt und geloggt statt den Prozess abstuerzen zu lassen.

_TRAY_ICON_PATH = os.path.join(BASE, "rankyoinker.ico")
_TRAY_CLASS_NAME = "RankYoinkerTrayWndClass"
_WM_TRAYICON = 0x8001  # WM_APP + 1 - eigene Nachricht fuer Tray-Klicks
_ID_MENU_OPEN = 1001
_ID_MENU_QUIT = 1002
# Online-Status direkt im Tray umschalten (2.6.3-dev4)
_ID_MENU_STATUS = {1011: "online", 1012: "offline", 1013: "mobile"}


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", ctypes.c_uint),
        ("lpfnWndProc", ctypes.c_void_p),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", ctypes.c_void_p),
        ("hIcon", ctypes.c_void_p),
        ("hCursor", ctypes.c_void_p),
        ("hbrBackground", ctypes.c_void_p),
        ("lpszMenuName", ctypes.c_wchar_p),
        ("lpszClassName", ctypes.c_wchar_p),
    ]


class _MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", ctypes.c_void_p),
        ("message", ctypes.c_uint),
        ("wParam", ctypes.c_void_p),
        ("lParam", ctypes.c_void_p),
        ("time", ctypes.c_uint),
        ("pt", _POINT),
    ]


class _NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint),
        ("hWnd", ctypes.c_void_p),
        ("uID", ctypes.c_uint),
        ("uFlags", ctypes.c_uint),
        ("uCallbackMessage", ctypes.c_uint),
        ("hIcon", ctypes.c_void_p),
        ("szTip", ctypes.c_wchar * 128),
        ("dwState", ctypes.c_uint),
        ("dwStateMask", ctypes.c_uint),
        ("szInfo", ctypes.c_wchar * 256),
        ("uVersionOrTimeout", ctypes.c_uint),
        ("szInfoTitle", ctypes.c_wchar * 64),
        ("dwInfoFlags", ctypes.c_uint),
        ("guidItem", ctypes.c_byte * 16),
        ("hBalloonIcon", ctypes.c_void_p),
    ]


def _tray_setup_prototypes(user32, shell32, kernel32):
    """Explizite argtypes/restype fuer alle hier genutzten Win32-Funktionen.

    Ohne das behandelt ctypes Rueckgabewerte/Zeigerargumente standardmaessig
    als 32-bit c_int - auf 64-bit Windows sind Handles (HWND, HICON, HMENU, ...)
    aber 64-bit Zeiger. Ohne diese Deklarationen koennten hohe Handle-Werte
    beim Rueckgabe- oder Weiterreichen still abgeschnitten werden, ein
    Fehlerbild, das erst bei bestimmten Speicheradressen auftritt und darum
    lokal kaum zu reproduzieren waere. Einmalig beim Start des Tray-Threads
    aufgerufen."""
    kernel32.GetModuleHandleW.restype = ctypes.c_void_p
    kernel32.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]

    user32.RegisterClassW.argtypes = [ctypes.c_void_p]
    user32.CreateWindowExW.restype = ctypes.c_void_p
    user32.CreateWindowExW.argtypes = [
        ctypes.c_uint, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
    ]
    user32.LoadImageW.restype = ctypes.c_void_p
    user32.LoadImageW.argtypes = [
        ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint,
        ctypes.c_int, ctypes.c_int, ctypes.c_uint,
    ]
    user32.DefWindowProcW.restype = ctypes.c_ssize_t
    user32.DefWindowProcW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p]
    user32.CreatePopupMenu.restype = ctypes.c_void_p
    user32.AppendMenuW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_wchar_p]
    user32.TrackPopupMenu.argtypes = [
        ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p,
    ]
    user32.DestroyMenu.argtypes = [ctypes.c_void_p]
    user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
    user32.PostMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p]
    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    user32.GetMessageW.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint]
    user32.TranslateMessage.argtypes = [ctypes.c_void_p]
    user32.DispatchMessageW.argtypes = [ctypes.c_void_p]
    shell32.Shell_NotifyIconW.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    user32.CheckMenuRadioItem.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint]


_TRAY_STRINGS = {
    "de": {"open": "RankYoinker öffnen", "quit": "Programm schließen"},
    "en": {"open": "Open RankYoinker", "quit": "Quit program"},
    "pl": {"open": "Otwórz RankYoinker", "quit": "Zamknij program"},
    "fr": {"open": "Ouvrir RankYoinker", "quit": "Quitter le programme"},
    "es": {"open": "Abrir RankYoinker", "quit": "Cerrar programa"},
    "tr": {"open": "RankYoinker'ı aç", "quit": "Programı kapat"},
    "ko": {"open": "RankYoinker 열기", "quit": "프로그램 종료"},
    "pt": {"open": "Abrir RankYoinker", "quit": "Fechar programa"},
    "ru": {"open": "Открыть RankYoinker", "quit": "Закрыть программу"},
    "ja": {"open": "RankYoinkerを開く", "quit": "プログラムを終了"},
}


def _tray_strings():
    """Tray-Menuetexte in der eingestellten App-Sprache - waren bisher fest
    auf Deutsch verdrahtet, unabhaengig davon, was in den Einstellungen
    gewaehlt war. Gleiche Quelle wie Discord Rich Presence (config.json
    "lang", siehe _heartbeat_lang())."""
    return _TRAY_STRINGS.get(_heartbeat_lang(), _TRAY_STRINGS["de"])


def _tray_open_overlay():
    threading.Thread(target=open_overlay_in_browser, daemon=True).start()


def _tray_set_status(status):
    def run():
        try:
            if _chat["status"] != status:
                record_feature("chat_tray")
            chat_set_status(status)
        except Exception as e:
            report_error("chat-tray", e)
    threading.Thread(target=run, daemon=True).start()


def _tray_wndproc_factory(user32, shell32, nid):
    """nid wird hier nur PER REFERENZ gehalten (ctypes-Structures sind
    veraenderlich) - beim Aufruf ist es noch leer, wird aber laengst
    vollstaendig befuellt sein, bevor tatsaechlich eine erste Windows-
    Nachricht eintrifft (siehe Reihenfolge in _run_tray_icon)."""
    # LRESULT ist zeigergross (64-bit auf x64) - c_long waere hier nur 32-bit
    # und koennte auf 64-bit Windows zu einer falschen Calling-Convention-
    # Breite fuer den Rueckgabewert fuehren.
    WNDPROCTYPE = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p)

    def _show_menu(hwnd):
        hmenu = user32.CreatePopupMenu()
        if not hmenu:
            return
        try:
            MF_STRING = 0x00000000
            MF_GRAYED = 0x00000001
            MF_SEPARATOR = 0x00000800
            tray_strings = _tray_strings()
            # Session-Bilanz (seit 2.6.7): eine graue Zeile ganz oben, sobald ein Match gespielt ist
            try:
                sb = _session_brief()
                if sb["w"] + sb["l"] + sb["d"] > 0:
                    line = "%s:  %d\u2013%d" % (_lang_string("sess_title", "Session"), sb["w"], sb["l"])
                    if isinstance(sb.get("rr"), int):
                        line += "  \u00b7  %+d RR" % sb["rr"]
                    user32.AppendMenuW(hmenu, MF_STRING | MF_GRAYED, 0, line)
                    user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            except Exception as e:
                _ulog("Tray: Session-Zeile fehlgeschlagen: %s: %s" % (type(e).__name__, e))
            # Online-Status: Ueberschrift (grau) + drei Punkte, der aktuelle mit Radio-Punkt
            try:
                chat_s = _bot_strings()
                user32.AppendMenuW(hmenu, MF_STRING | MF_GRAYED, 0, chat_s.get("chat_title", "Online-Status"))
                for mid, st in sorted(_ID_MENU_STATUS.items()):
                    user32.AppendMenuW(hmenu, MF_STRING, mid, "   " + chat_s.get("chat_st_" + st, st))
                cur = [mid for mid, st in _ID_MENU_STATUS.items() if st == _chat["status"]]
                if cur:
                    user32.CheckMenuRadioItem(hmenu, min(_ID_MENU_STATUS), max(_ID_MENU_STATUS), cur[0], 0)
                user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            except Exception as e:
                _ulog("Tray: Status-Eintraege fehlgeschlagen: %s: %s" % (type(e).__name__, e))
            user32.AppendMenuW(hmenu, MF_STRING, _ID_MENU_OPEN, tray_strings["open"])
            user32.AppendMenuW(hmenu, MF_STRING, _ID_MENU_QUIT, tray_strings["quit"])
            pt = _POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            # Notwendig, damit sich das Menue bei einem Klick daneben wieder
            # schliesst - ohne das bleibt es haengen (bekannter Win32-Trick,
            # siehe MSDN-Doku zu TrackPopupMenu).
            user32.SetForegroundWindow(hwnd)
            TPM_BOTTOMALIGN = 0x0020
            TPM_LEFTALIGN = 0x0000
            user32.TrackPopupMenu(hmenu, TPM_LEFTALIGN | TPM_BOTTOMALIGN, pt.x, pt.y, 0, hwnd, None)
            user32.PostMessageW(hwnd, 0, 0, 0)  # WM_NULL - schliesst das Menue zuverlaessig
        finally:
            user32.DestroyMenu(hmenu)

    # Startet der Explorer neu (Absturz, Windows-Update), verschwinden alle Tray-Symbole; Windows
    # schickt dann "TaskbarCreated" an alle Fenster. Bis 2.5.7 kam das Symbol erst mit einem
    # Neustart des Dienstes zurueck - und "Programm schliessen" gibt es nur dort.
    try:
        user32.RegisterWindowMessageW.argtypes = [ctypes.c_wchar_p]
        user32.RegisterWindowMessageW.restype = ctypes.c_uint
        taskbar_created = user32.RegisterWindowMessageW("TaskbarCreated")
    except Exception:
        taskbar_created = None

    def _wndproc(hwnd, msg, wparam, lparam):
        WM_DESTROY = 0x0002
        WM_QUERYENDSESSION = 0x0011
        WM_ENDSESSION = 0x0016
        WM_LBUTTONDBLCLK = 0x0203
        WM_RBUTTONUP = 0x0205
        WM_COMMAND = 0x0111
        NIM_DELETE = 0x00000002

        try:
            if taskbar_created and msg == taskbar_created:
                shell32.Shell_NotifyIconW(0x00000000, ctypes.byref(nid))     # NIM_ADD
                _ulog("Tray: Explorer neu gestartet, Icon wieder eingetragen.")
                return 0
            if msg == _WM_TRAYICON:
                if lparam == WM_LBUTTONDBLCLK:
                    _tray_open_overlay()
                elif lparam == WM_RBUTTONUP:
                    _show_menu(hwnd)
                return 0
            if msg == WM_COMMAND:
                cmd = wparam & 0xFFFF
                if cmd in _ID_MENU_STATUS:
                    _tray_set_status(_ID_MENU_STATUS[cmd])
                elif cmd == _ID_MENU_OPEN:
                    _tray_open_overlay()
                elif cmd == _ID_MENU_QUIT:
                    try:
                        shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
                    except Exception:
                        pass
                    stop_everything()
                return 0
            if msg == WM_QUERYENDSESSION:
                _shutdown_mark(True, "WM_QUERYENDSESSION")
                return 1                                    # nichts dagegen
            if msg == WM_ENDSESSION:
                # wparam 0 = jemand hat das Herunterfahren abgebrochen
                _shutdown_mark(bool(wparam), "WM_ENDSESSION")
                return 0
            if msg == WM_DESTROY:
                user32.PostQuitMessage(0)
                return 0
        except Exception as e:
            _ulog("Tray: Fehler in wndproc (msg=%s): %s: %s" % (msg, type(e).__name__, e))
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    return WNDPROCTYPE(_wndproc)


def _run_tray_icon():
    """Registriert das Tray-Icon und laesst eine klassische Win32-
    Nachrichtenschleife laufen, bis das Programm beendet wird. Rein
    ergaenzendes Komfort-Feature - jeder Fehler hier wird geloggt und
    bricht nur diesen Thread ab, nie den eigentlichen Log-Server."""
    try:
        user32 = ctypes.windll.user32
        shell32 = ctypes.windll.shell32
        kernel32 = ctypes.windll.kernel32
        _tray_setup_prototypes(user32, shell32, kernel32)

        if not os.path.exists(_TRAY_ICON_PATH):
            _ulog("Tray: Icon-Datei fehlt (%s), Tray-Icon uebersprungen." % _TRAY_ICON_PATH)
            return

        hinstance = kernel32.GetModuleHandleW(None)

        # nid wird erst nach CreateWindowExW vollstaendig befuellt (braucht
        # hwnd), aber der WndProc-Callback wird schon jetzt gebaut - er haelt
        # nur eine Referenz darauf, siehe Docstring von _tray_wndproc_factory.
        nid = _NOTIFYICONDATAW()
        # Referenz MUSS am Leben bleiben, solange das Fenster existiert - sonst
        # sammelt der Garbage Collector den Callback ein und Windows ruft
        # danach in ungueltigen Speicher. Diese Funktion kehrt erst zurueck,
        # wenn die Nachrichtenschleife (weiter unten) endet, haelt die
        # Referenz also automatisch fuer die gesamte Laufzeit.
        real_wndproc = _tray_wndproc_factory(user32, shell32, nid)

        wndclass = _WNDCLASSW()
        wndclass.style = 0
        wndclass.lpfnWndProc = ctypes.cast(real_wndproc, ctypes.c_void_p)
        wndclass.cbClsExtra = 0
        wndclass.cbWndExtra = 0
        wndclass.hInstance = hinstance
        wndclass.hIcon = None
        wndclass.hCursor = None
        wndclass.hbrBackground = None
        wndclass.lpszMenuName = None
        wndclass.lpszClassName = _TRAY_CLASS_NAME

        if not user32.RegisterClassW(ctypes.byref(wndclass)):
            _ulog("Tray: RegisterClassW fehlgeschlagen, GetLastError=%s" % ctypes.GetLastError())
            return

        WS_OVERLAPPEDWINDOW = 0x00CF0000
        hwnd = user32.CreateWindowExW(
            0, _TRAY_CLASS_NAME, "RankYoinker", WS_OVERLAPPEDWINDOW,
            0, 0, 0, 0, None, None, hinstance, None,
        )
        if not hwnd:
            _ulog("Tray: CreateWindowExW fehlgeschlagen, GetLastError=%s" % ctypes.GetLastError())
            return
        # Fenster bleibt bewusst unsichtbar - existiert nur, damit Windows
        # Nachrichten an es zustellen kann (Tray-Klicks, Menue-Auswahl).

        IMAGE_ICON = 1
        LR_LOADFROMFILE = 0x00000010
        LR_DEFAULTSIZE = 0x00000040
        hicon = user32.LoadImageW(None, _TRAY_ICON_PATH, IMAGE_ICON, 0, 0, LR_LOADFROMFILE | LR_DEFAULTSIZE)
        if not hicon:
            _ulog("Tray: LoadImageW fehlgeschlagen, GetLastError=%s" % ctypes.GetLastError())
            return

        nid.cbSize = ctypes.sizeof(_NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = 1
        NIF_MESSAGE = 0x00000001
        NIF_ICON = 0x00000002
        NIF_TIP = 0x00000004
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = _WM_TRAYICON
        nid.hIcon = hicon
        nid.szTip = "RankYoinker"

        NIM_ADD = 0x00000000
        # Beim Anmelden ist die Taskleiste manchmal noch nicht bereit - ein paar Mal erneut versuchen
        # (bis 2.5.7 gab der Thread nach dem ersten Fehlschlag auf: kein Symbol bis zum Neustart)
        for attempt in range(20):
            if shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)):
                break
            if attempt == 0:
                _ulog("Tray: Shell_NotifyIconW(NIM_ADD) fehlgeschlagen, GetLastError=%s - neuer Versuch"
                      % ctypes.GetLastError())
            time.sleep(3)
        else:
            _ulog("Tray: Icon liess sich nicht eintragen - kommt mit TaskbarCreated (Explorer-Start).")

        _ulog("Tray: Icon eingerichtet, Nachrichtenschleife startet.")
        msg = _MSG()
        while True:
            ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if ret <= 0:
                break
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
    except Exception as e:
        _ulog("Tray: unerwarteter Fehler, Tray-Icon deaktiviert: %s: %s" % (type(e).__name__, e))


if __name__ == "__main__":
    if "--open-app" in sys.argv[1:]:
        # Nur die Seite im Browser oeffnen (open_app.vbs) - den laufenden Dienst NICHT
        # beenden, darum vor _kill_other_log_servers()
        raise SystemExit(0 if _open_app_cli() else 1)
    _kill_other_log_servers()  # Selbstheilung: egal wie gestartet, nie zwei Instanzen
    try:
        # Auf allen Netzwerkkarten hören, damit auch das Handy im selben Netz
        # drankommt. Fremde Geräte kommen nur mit Kopplung durch (siehe oben).
        #
        # WICHTIG: http.server.HTTPServer setzt allow_reuse_address=1 (für
        # POSIX, um TIME_WAIT nach einem Neustart zu vermeiden) - unter
        # Windows erlaubt SO_REUSEADDR aber oft, dass ein ZWEITER Prozess
        # denselben Port zusätzlich bindet, OHNE Fehler. Genau darauf
        # verlässt sich aber die "except OSError" unten ("Port belegt also
        # läuft schon eine Instanz") - ohne das explizit abzuschalten griff
        # dieses Sicherheitsnetz unter Windows nie zuverlässig, und zwei
        # Instanzen liefen parallel weiter, ohne dass es je einen Fehler gab.
        ThreadingHTTPServer.allow_reuse_address = False
        # Warteschlange fuer noch nicht angenommene Verbindungen: Python-Standard ist 5. Unter Windows
        # wird jede weitere Verbindung dann sofort abgewiesen (Linux wartet) - beim Laden schickt die
        # Seite aber 10 Sprachdateien + Bilder gleichzeitig, gerade nach einem Update-Neustart, wenn der
        # Dienst noch voll beschaeftigt ist. Bis 2.8.0 fehlten dann einzelne Sprachen (2.8.1-dev1).
        ThreadingHTTPServer.request_queue_size = 128
        main_server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    except OSError:
        raise SystemExit(0)  # Port belegt -> Instanz laeuft schon
    main_server.daemon_threads = True

    # Lief das letzte Selbst-Update wirklich durch? (sonst Telemetrie-Fehler)
    check_pending_update()

    # Wacht über vry.exe: genau eine Instanz, Neustart nach einem Absturz
    threading.Thread(target=_watchdog, daemon=True).start()
    # Erkennt einen Account-Wechsel und wirft dann alle Caches weg
    threading.Thread(target=_enc_cleanup_party, daemon=True).start()
    threading.Thread(target=_account_watcher, daemon=True).start()
    threading.Thread(target=_account_warmup, daemon=True).start()
    threading.Thread(target=_prune_vry_logs, daemon=True).start()
    # Verfolgt den echten Spielzustand und holt vry.exe zurück, wenn es ein
    # laufendes Match verpasst hat
    try:
        _digests_load()                         # abgeschlossene Matches aus frueheren Laeufen
    except Exception as e:
        report_error("match-digests", e)
    if os.path.exists(MATCH_SNAPSHOT_FILE):
        threading.Thread(target=_snapshot_restore, daemon=True).start()   # als Erstes: gehoert er zum Match?
    else:
        _snapshot_ready.set()
    threading.Thread(target=_game_watcher, daemon=True).start()
    # Instalock: läuft hier statt im Browser, damit ein Hintergrund-Tab die
    # Verzögerung nicht verschleppt. Ein frisches Scharfschalten überlebt
    # einen Neustart des Dienstes.
    _il_restore()
    threading.Thread(target=_instalock_watcher, daemon=True).start()
    # Spiel-Overlay (game_overlay.py): laeuft, solange VALORANT offen ist
    threading.Thread(target=_ovl_watcher, daemon=True).start()
    # Online-Status (Chat-Proxy wie Deceive): nur, wenn die Funktion schon mal benutzt wurde
    _chat_restore()
    threading.Thread(target=_chat_watcher, daemon=True).start()
    threading.Thread(target=_chat_auto_loop, daemon=True).start()
    # League of Legends: automatisches Annehmen der Spielfindung, unabhängig
    # vom VALORANT-Zweig oben — gleiches Prinzip wie der Instalock.
    _lol_cfg_restore()
    _lol_presets_restore()
    threading.Thread(target=_lol_watcher, daemon=True).start()
    threading.Thread(target=_lol_fast_watcher, daemon=True).start()
    # RankYoinker: anonymer Aktiv-Nutzer-Ping für die Website (siehe oben)
    threading.Thread(target=_active_user_heartbeat, daemon=True).start()
    # RankYoinker: Account+Feature-Bericht alle 5 Minuten fürs Admin-Dashboard
    threading.Thread(target=_client_report_loop, daemon=True).start()
    # Auto-Update bei grossem Rueckstand (2.7.7)
    threading.Thread(target=_auto_update_loop, daemon=True).start()
    # System-Tray-Icon (Doppelklick öffnet die Seite, Rechtsklick zeigt ein
    # Menü) - siehe _run_tray_icon weiter oben für die Begründung, warum das
    # in einem eigenen Thread statt im Haupt-Thread läuft.
    threading.Thread(target=_run_tray_icon, daemon=True).start()

    # Zusätzlich Port 80, damit die Seite unter http://vry erreichbar ist.
    # Ist er belegt, läuft trotzdem alles über Port 1101 weiter.
    for extra_port in (80,):
        try:
            extra = ThreadingHTTPServer(("0.0.0.0", extra_port), Handler)
        except OSError:
            continue
        extra.daemon_threads = True
        threading.Thread(target=extra.serve_forever, daemon=True).start()

    main_server.serve_forever()
