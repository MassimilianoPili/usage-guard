"""
usage_guard.py: tiene Claude Code, Codex e Copilot dentro i limiti scelti.

Per ogni provider attivo legge l'uso (finestre in %, reset, crediti). Se il
blocco e' attivo e una finestra arriva al limite, scrive nel file di config del
tool un base URL che non risponde: ogni chiamata fallisce. Al reset lo toglie.
Un provider spento non viene letto affatto. Se la chiave ha gia' un valore (un
proxy, un gateway), il blocco vince: il valore va in usage-guard.saved.json
prima di scrivere e torna identico allo sblocco.

  Claude   GET api.anthropic.com/api/oauth/usage col token OAuth di Claude Code
           (~/.claude/.credentials.json, solo letto: il refresh lo fa Claude Code),
           da 1 a 17 s misurati; se fallisce, `claude -p /usage` (comando locale, zero
           token). Fonte in config: auto (API, poi CLI), api, cli.
           blocco: env.ANTHROPIC_BASE_URL in ~/.claude/settings.json, anche
           sulle sessioni gia' aperte. Lo sblocco rimette il valore di prima o,
           se la chiave non c'era, l'URL di default: le sessioni aperte
           ripartono senza riavvio (una chiave tolta resterebbe nel loro env).
           Sotto il limite non blocca mai; oltre, solo se i credits extra del
           mese hanno raggiunto il tetto (0 = nessuna spesa extra).
           Mentre e' bloccato, ogni 2 s rimette il blocco se qualcuno lo toglie
           (enforce; un proxy che riscrive il suo URL); readonly lascia il file
           in sola lettura. Le sessioni Agent SDK non leggono settings.json:
           per loro c'e' ~/.claude/usage-guard.block, presente solo durante il
           blocco, e un allarme se la spesa sale col blocco attivo.
           pausa: al pause% le chat al lavoro ricevono "pls pause" via
           cross-session messaging (un claude -p con SendMessage); quando la
           finestra riparte, quelle in pausa o fermate dal blocco ricevono il
           continue. Serve crossSessionInbound "accept" in settings.json.
           pause_include e pause_exclude (regex su nome o cartella): sessioni
           sempre avvisate anche se idle, o mai. Nella scheda Sessioni del
           widget: il registro di chi avra' il continue, e i pulsanti per
           mandare pausa e continue a mano.
  Codex    account/rateLimits/read di `codex app-server`, il binario
           dell'estensione VS Code; se fallisce, l'ultimo rate_limits dei log
           di sessione ancora valido. Blocco: openai_base_url in
           ~/.codex/config.toml, solo per conversazioni nuove o riaperte.
  Copilot  quota premium dalla cache del CLI (copilot-user-cache.json, si
           aggiorna quando parte il runtime di Copilot). Blocco: overrideCapiUrl
           nelle impostazioni utente di VS Code (subito; chat e agent, non i
           completamenti) e proxyUrl in ~/.copilot/config.json (al riavvio).

Uso: python usage_guard.py [--widget|--loop|--once|--status|--block|--unblock|--config|--help] [provider]
     python usage_guard.py --pause|--resume [sessione ...]
     python usage_guard.py --version|--check-update|--install [vX.Y.Z]
     python usage_guard.py --save-account|--remove-account|--switch|--refresh-account <nome>
     python usage_guard.py --list-accounts
--block blocca a mano, anche sotto i limiti: il poll non lo toglie, resta fino a
--unblock; allo sblocco le chat di Claude che lavoravano ricevono il continue.
--pause e --resume mandano il messaggio a mano: senza nomi, la pausa va alle chat
al lavoro e il continue a quelle registrate; con i nomi, solo a quelle sessioni.
Senza argomenti apre il widget (claude-usage-widget.pyw), che importa questo
modulo e fa i poll in proprio. Widget e --loop possono girare insieme: chi
trova un poll recente nello state salta il turno, e un lock per provider tiene
un solo poll alla volta.
Aggiornamenti dalle release di GitHub (zip + sha256, li pubblica il workflow sul tag):
--install mette l'ultima, o quella indicata, in %LOCALAPPDATA%/usage-guard, la copia
che gira e si aggiorna; la cartella di sviluppo non la tocca. In config, update.mode:
off (default), notify (il widget lo dice) o auto (installa e riavvia il widget, mai
durante un blocco o una pausa), con un controllo ogni update.interval_h ore.

Config ~/.claude/usage-guard.json, state ~/.claude/usage-guard.state.json,
log ~/.claude/usage-guard.log.
"""
import contextlib
import errno
import glob
import hashlib
import json
import os
import queue
import re
import shutil
import signal
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timedelta
from io import BytesIO
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"

if IS_WIN:
    import ctypes
    import ctypes.wintypes as wintypes

try:
    import truststore  # certificati verificati da Windows, come curl ed Edge
except ImportError:
    truststore = None

__version__ = "1.5.1"  # lo aggiorna release.ps1; il workflow di release controlla che combaci col tag

HERE = os.path.dirname(os.path.abspath(__file__))
DIR = os.path.join(os.path.expanduser("~"), ".claude")
CONF = os.path.join(DIR, "usage-guard.json")
STATE = os.path.join(DIR, "usage-guard.state.json")
LOG = os.path.join(DIR, "usage-guard.log")
SAVED = os.path.join(DIR, "usage-guard.saved.json")  # valori d'altri sostituiti dal blocco
# C'e' solo mentre un provider e' bloccato: per chi non legge settings.json (app sull'Agent SDK, proxy)
BLOCK_SIGNAL = os.path.join(DIR, "usage-guard.block")
ENFORCE_EVERY = 2  # s fra due controlli del blocco, solo locali: stat del file, e lettura se e' cambiato
LEGACY_CONF = os.path.join(DIR, "usage-guard.conf")    # versione bash
LEGACY_STATE = os.path.join(DIR, "usage-guard.state")  # versione bash
SESSIONS = os.path.join(DIR, "sessions")  # un <pid>.json per sessione di Claude Code
CREDENTIALS = os.path.join(DIR, ".credentials.json")  # token OAuth di Claude Code, solo letto
ACCOUNTS_DIR = os.path.join(DIR, "usage-guard-accounts")  # un <nome>.json per utenza aggiuntiva
# La copia installata, quella che si aggiorna da sola; la cartella di sviluppo non si tocca mai
if IS_WIN:
    INSTALL_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local"),
                               "usage-guard")
elif IS_MAC:
    INSTALL_DIR = os.path.join(os.path.expanduser("~"), "Library", "Application Support", "usage-guard")
else:
    INSTALL_DIR = os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share"),
                               "usage-guard")
REPO = "MassimilianoPili/usage-guard"
RELEASES = f"https://github.com/{REPO}/releases"
ASSET = "usage-guard.zip"  # col suo usage-guard.zip.sha256, li pubblica il workflow sul tag
PAYLOAD = ("usage_guard.py", "claude-usage-widget.pyw", "claude-usage-guard.sh")  # tutto e solo il contenuto dello zip
UPDATE_MODES = ("off", "notify", "auto")
UPDATE_TIMEOUT = 30
LOG_MAX = 1 << 20
POLL_TIMEOUT = 120
API_TIMEOUT = 15
CODEX_TIMEOUT = 90  # l'app-server impiega ~20s solo a partire
SEND_TIMEOUT = 180
KILL_TIMEOUT = 10  # s per chiudere l'albero di un claude -p oltre il timeout
NET_RETRY = 30  # s: con la rete giu' (DNS, al risveglio dallo standby) il poll si riprova presto
# la rete che manca, non il server: claude -p non avrebbe di meglio. Timeout e TLS non ci sono
NET_ERRNOS = {errno.ENETDOWN, errno.ENETUNREACH, errno.EHOSTUNREACH, 10050, 10051, 10065}  # 1005x: WSAE*
SPEND ="spesa"  # la finestra dei piani senza meter: la spesa del periodo, in % del tetto
RESET_SLACK = 120  # stessa finestra: il reset del testo di /usage e' al minuto, quello dell'API no
MONTHS = {m: i for i, m in enumerate(("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct",
                                      "Nov", "Dec"), 1)}  # il testo di /usage e' in inglese

# https: se qualcosa ascoltasse sulla porta 9, il TLS fallirebbe prima che partano
# gli header col token. Il proxy invece resta http: il token viaggia dentro il
# tunnel CONNECT, verso il server vero, mai verso il proxy.
BLOCK_URL = "https://127.0.0.1:9"
BLOCK_PROXY = "http://127.0.0.1:9"
DEFAULT_URL = "https://api.anthropic.com"  # Claude: lo sblocco lo scrive al posto della chiave assente
# Diretto, non da ANTHROPIC_BASE_URL: il blocco non lo ferma, si legge anche da bloccati
USAGE_URL = DEFAULT_URL + "/api/oauth/usage"
OAUTH_BETA = "oauth-2025-04-20"
TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"  # il client pubblico di Claude Code (produzione)
REFRESH_INTERVAL = 6 * 3600  # s fra un refresh e l'altro delle utenze non attive: il token dura 8 h
SOURCES = ("auto", "api", "cli")  # auto: API, se fallisce claude -p /usage
LEGACY_BLOCK = ("http://127.0.0.1:9",)  # della versione bash: si riconosce e si toglie
NOWIN = subprocess.CREATE_NO_WINDOW if IS_WIN else 0

# I messaggi li legge Claude: in inglese, col tag che il CLAUDE.md riconosce
# Le parti comuni: la pausa vale anche per quello che la sessione ha lanciato (subagent, workflow,
# job in background, loop), che altrimenti continuerebbero a consumare
_PAUSE_HOW = ("Pls pause the whole session: finish the step in progress and start nothing new. Pause also "
              "everything you launched (subagents, workflows, background jobs, loops, scheduled wakeups): stop "
              "them or tell them to stop after their current step, and launch no new ones. Write a short resume "
              "note (done, next step, and what was running, so it can be restarted), then end your turn.")
PAUSE_TEXT = ("[usage-guard] Claude usage {reason} (pause at {pause}%, lock at {limit}%, window resets {reset}). "
              + _PAUSE_HOW + " After the reset you will get a [usage-guard] continue message.")
CONTINUE_TEXT = ("[usage-guard] The pause is over (usage window reset, block lifted or work window started). "
                 "Continue all the paused or interrupted tasks, starting from your resume note if you wrote one, "
                 "and restart the subagents, workflows and background jobs you paused; do not repeat completed "
                 "work. If nothing was paused, reply \"nothing to resume\" and stop.")
SLOT_PAUSE_TEXT = ("[usage-guard] Scheduled pause window ({start}-{end}). " + _PAUSE_HOW
                   + " When the next work window starts you will get a [usage-guard] continue message.")
# Finestre pianificate: righe con un orario d'inizio, ciascuna lunga quanto la finestra di sessione
SLOT_SECONDS = 5 * 3600
MAX_SLOTS = 5
SCHEDULE_DAYS = ("weekdays", "all")
WORKING = ("busy", "waiting")  # le idle non si avvisano: un messaggio aprirebbe un turno

PROVIDERS = ("claude", "codex", "copilot")
NAMES = {"claude": "Claude", "codex": "Codex", "copilot": "Copilot"}
DEFAULTS = {
    "setup_done": False,  # falso: il widget chiede quali provider attivare
    # off: nessun controllo; notify: il widget dice che c'e' una versione nuova; auto: la installa
    "update": {"mode": "off", "interval_h": 24},
    "claude": {"enabled": True, "block": True, "limit": 100, "interval": 120,
               "extra_limit": 0, "currency": "", "skip": "",
               # regex su nome o cartella della sessione: sempre in pausa e continue anche se idle,
               # o mai; mai vince. Solo per i messaggi automatici, non per i pulsanti della scheda
               "pause_include": "", "pause_exclude": "",
               "settings": "~/.claude/settings.json", "source": "auto",
               "pause": 0, "resume": True,  # pause 0: spenta
               # mentre e' bloccato: riscrive il blocco se altri lo tolgono (ogni 2 s); file in sola lettura
               "enforce": True, "readonly": False,
               # righe {start "HH:MM", ping, pause}: il ping avvia la finestra a quell'ora, pause tiene
               # in pausa le chat per tutta la riga (5 h). Nessuna riga: funzione spenta
               "schedule": {"days": "weekdays", "slots": []},
               "near": 10, "near_interval": 60},  # a meno di near punti dalla soglia, un poll ogni near_interval s
    "codex": {"enabled": False, "block": False, "limit": 100, "interval": 600,
              "config": "~/.codex/config.toml", "binary": "",
              "enforce": True, "readonly": False},
    "copilot": {"enabled": False, "block": False, "limit": 100, "interval": 300,
                "cache": "%LOCALAPPDATA%/copilot/copilot-user-cache.json",
                "block_vscode": True, "vscode": "%APPDATA%/Code/User/settings.json",
                "block_cli": True, "cli": "~/.copilot/config.json",
                "enforce": True, "readonly": False},
}
# Un valore fuori range e' una digitazione a meta' (1 verso 120): non si applica
RANGES = {"limit": (1, 100), "interval": (30, 86400)}
CLAUDE_RANGES = {"pause": (0, 100), "near": (0, 50), "near_interval": (30, 3600)}  # solo dove la chiave c'e'

_state_lock = threading.Lock()


class PollError(Exception):
    pass


class LoginNeeded(PollError):
    """Il refresh token non vale piu': serve un nuovo claude /login e --save-account."""


class RateLimited(PollError):
    """HTTP 429: si aspetta prima di richiamare."""


class NetDown(PollError):
    """L'API non si raggiunge per la rete (DNS, rete assente o rifiutata): niente fallback su claude -p,
    che non avrebbe la rete neanche lui, e un nuovo poll fra NET_RETRY s."""


class Busy(Exception):
    pass


# --- utilita' ------------------------------------------------------------------
def expand(p):
    return os.path.normpath(os.path.expandvars(os.path.expanduser(p)))


def now():
    return int(time.time())


def stamp():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def log(name, msg):
    """Non solleva mai per la console: un'eccezione qui interrompeva chi logga a meta' del lavoro.
    Il widget riavviato da un aggiornamento ha uno stdout cp1252, e la freccia nelle risposte di
    SendMessage lo faceva cadere dopo l'invio e prima del registro (2026-11-01, 17:37)."""
    line = f"{stamp()} {name}: {msg}"
    if sys.stdout:  # pythonw lanciato senza console non ha stdout
        try:
            print(line, flush=True)
        except (UnicodeError, OSError, ValueError):
            pass  # vale il file, scritto in utf-8
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def trim_log():
    try:
        if os.path.getsize(LOG) > LOG_MAX:
            with open(LOG, encoding="utf-8", errors="replace") as f:
                tail = f.readlines()[-5000:]
            write_atomic(LOG, "".join(tail))
    except OSError:
        pass


def write_atomic(path, text):
    tmp = path + ".usage-guard.tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    # Un lettore con il file aperto blocca il rename su Windows: si riprova
    for _ in range(20):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(0.05)
    os.replace(tmp, path)


def read_text(path):
    # Mentre un writer fa os.replace, su Windows l'apertura fallisce per un attimo
    for _ in range(20):
        try:
            with open(path, encoding="utf-8", newline="") as f:
                return f.read()
        except PermissionError:
            time.sleep(0.05)
    with open(path, encoding="utf-8", newline="") as f:
        return f.read()


def to_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def iso_epoch(value):
    if isinstance(value, (int, float)):
        return int(value)
    try:
        return int(datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp())
    except ValueError:
        return 0


def fmt_epoch(ep):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ep)) if ep > 0 else "sconosciuto"


def fmt_left(sec):
    m = -(-int(sec) // 60)  # minuti per eccesso: 59s fa 1m, non 0m
    if m < 60:
        return f"{m}m"
    if m < 1440:
        return f"{m // 60}h{m % 60:02d}m"
    return f"{m // 1440}g{m % 1440 // 60}h"


def money(cents, cur):
    sym = "$" if cur == "USD" else f"{cur} " if cur else ""
    return f"{sym}{cents / 100:.2f}"


@contextlib.contextmanager
def dir_lock(path, stale, wait):
    """Lock fra processi: mkdir e' atomico. Un lock piu' vecchio di stale e' morto."""
    deadline = time.time() + wait
    while True:
        try:
            os.mkdir(path)
            break
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(path) > stale:
                    os.rmdir(path)
                    continue
            except OSError:
                continue
            if time.time() >= deadline:
                raise Busy(path)
            time.sleep(0.05)
    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            os.rmdir(path)


def jsonc_loads(text):
    """JSON con commenti // e /* */ e virgole finali, come settings.json di VS Code."""
    out, i, n, in_str = [], 0, len(text), False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if c == "\\":
                out.append(text[i + 1:i + 2])
                i += 1
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
            out.append(c)
        elif text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        else:
            out.append(c)
        i += 1
    clean = re.sub(r",(\s*[}\]])", r"\1", "".join(out))
    return json.loads(clean) if clean.strip() else {}


def first_brace(text):
    """Indice della prima { fuori da commenti e stringhe."""
    i, n = 0, len(text)
    while i < n:
        if text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
        elif text[i] == "{":
            return i
        else:
            i += 1
    return -1


# --- config e state ------------------------------------------------------------
def load_config():
    cfg = json.loads(json.dumps(DEFAULTS))
    try:
        saved = json.loads(read_text(CONF))
    except FileNotFoundError:
        saved = legacy_config()
    except ValueError as e:
        raise PollError(f"configurazione illeggibile ({CONF}): {e}")
    for key, value in saved.items():
        if isinstance(cfg.get(key), dict) and isinstance(value, dict):
            cfg[key].update(value)  # provider e update: le chiavi nuove prendono il default
        elif key in cfg:
            cfg[key] = value
    return cfg


def legacy_config():
    """I limiti scelti con la versione bash diventano quelli di Claude."""
    try:
        kv = dict(line.strip().split("=", 1) for line in open(LEGACY_CONF, encoding="utf-8") if "=" in line)
    except OSError:
        return {}
    claude = {}
    with contextlib.suppress(ValueError):
        claude["limit"] = int(kv.get("SESSION_LIMIT", ""))
    with contextlib.suppress(ValueError):
        claude["extra_limit"] = float(kv.get("EXTRA_LIMIT", "").replace(",", "."))
    claude["currency"] = kv.get("CURRENCY", "")
    return {"claude": claude}


def config_errors(pc):
    errs = []
    for key, (lo, hi) in RANGES.items():
        if not isinstance(pc.get(key), int) or not lo <= pc[key] <= hi:
            errs.append(f"{key} deve essere un intero da {lo} a {hi}, e' {pc.get(key)!r}")
    if "extra_limit" in pc and not (isinstance(pc["extra_limit"], (int, float)) and pc["extra_limit"] >= 0):
        errs.append(f"extra_limit deve essere una cifra >= 0, e' {pc['extra_limit']!r}")
    for key, (lo, hi) in CLAUDE_RANGES.items():
        if key in pc and not (isinstance(pc[key], int) and lo <= pc[key] <= hi):
            errs.append(f"{key} deve essere un intero da {lo} a {hi}, e' {pc[key]!r}")
    if pc.get("source", "auto") not in SOURCES:
        errs.append(f"source deve essere {', '.join(SOURCES)}, e' {pc['source']!r}")
    for key, what in (("skip", "finestre ignorate"), ("pause_include", "sessioni sempre incluse"),
                      ("pause_exclude", "sessioni mai in pausa")):
        try:
            re.compile(pc.get(key) or "")
        except re.error as e:
            errs.append(f"{what}: regex non valida ({e})")
    if "schedule" in pc:
        s = pc["schedule"] if isinstance(pc["schedule"], dict) else {}
        if s.get("days", "weekdays") not in SCHEDULE_DAYS:
            errs.append(f"schedule.days deve essere {', '.join(SCHEDULE_DAYS)}, e' {s.get('days')!r}")
        bad = [x.get("start") for x in (s.get("slots") or []) if isinstance(x, dict) and not parse_hhmm(x.get("start"))]
        if bad:
            errs.append(f"schedule: orari non validi {bad}, formato HH:MM")
        if len(s.get("slots") or []) > MAX_SLOTS:
            errs.append(f"schedule: al massimo {MAX_SLOTS} righe")
    return errs


def parse_hhmm(value):
    """'6:00' o '06:00' -> (6, 0); None se non e' un orario."""
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", str(value or "").strip())
    return (int(m.group(1)), int(m.group(2))) if m else None


def save_config(cfg):
    os.makedirs(DIR, exist_ok=True)
    write_atomic(CONF, json.dumps(cfg, indent=1) + "\n")


def load_state():
    try:
        return json.loads(read_text(STATE))
    except FileNotFoundError:
        return legacy_state()
    except ValueError:
        return {}


def legacy_state():
    """Lo state della versione bash: serve se si era bloccati al passaggio."""
    try:
        kv = dict(line.rstrip("\n").split("=", 1) for line in open(LEGACY_STATE, encoding="utf-8") if "=" in line)
    except OSError:
        return {}
    wins = [w.split("|") for w in kv.get("WINDOWS", "").split(";") if w.count("|") == 2]
    return {"claude": {
        "reason": kv.get("REASON", ""), "resets": to_int(kv.get("RESETS_EPOCH")), "since": kv.get("SINCE", ""),
        "last": kv.get("LAST_POLL", ""), "poll_epoch": to_int(kv.get("POLL_EPOCH")),
        "windows": [[l, int(p), int(e)] for l, p, e in wins if p.isdigit() and e.isdigit()],
        "credits": kv.get("CREDITS", ""), "mode": kv.get("MODE", ""), "err": kv.get("ERR", ""),
    }}


def update_state(name, **fields):
    with _state_lock, dir_lock(STATE + ".lock", stale=10, wait=5):
        st = load_state()
        st.setdefault(name, {}).update(fields)
        write_atomic(STATE, json.dumps(st, indent=1) + "\n")
        if "blocked" in fields:
            refresh_signal(st)
    return st[name]


def refresh_signal(st):
    """usage-guard.block: c'e' solo mentre un provider e' bloccato, con motivo e reset. Lo leggono
    i programmi che non passano da settings.json (il 2026-11-01 le sessioni Agent SDK di un progetto
    hanno speso durante il blocco), prima di chiamare il modello."""
    on = {n: {"since": s.get("since") or "", "reason": s.get("reason") or "", "resets": to_int(s.get("resets")),
              "manual": bool(s.get("manual"))}
          for n, s in st.items() if n in PROVIDERS and isinstance(s, dict) and s.get("blocked") == 1}
    try:
        if on:
            write_atomic(BLOCK_SIGNAL, json.dumps(on, indent=1) + "\n")
        else:
            os.remove(BLOCK_SIGNAL)
    except FileNotFoundError:
        pass
    except OSError as e:
        log("guard", f"ERRORE file di segnale {BLOCK_SIGNAL}: {e}")


# --- dove si blocca ------------------------------------------------------------
@contextlib.contextmanager
def saved_values():
    """Valori d'altri che il blocco ha sostituito, per "file|chiave". Un file a
    parte perche' devono arrivare allo sblocco, anche in un altro processo."""
    with dir_lock(SAVED + ".lock", stale=10, wait=5):
        try:
            data = json.loads(read_text(SAVED))
        except FileNotFoundError:
            data = {}
        except ValueError as e:
            raise PollError(f"{SAVED} illeggibile, contiene i valori da ripristinare: sistemalo a mano ({e})")
        before = json.dumps(data, sort_keys=True)
        yield data
        if json.dumps(data, sort_keys=True) != before:
            write_atomic(SAVED, json.dumps(data, indent=1) + "\n")


class Target:
    """Una chiave in un file di config: libera, nostra (bloccata) o d'altri. Il
    blocco vince sul valore d'altri: si salva prima di scrivere e torna allo sblocco."""
    ours = (BLOCK_URL,) + LEGACY_BLOCK

    def __init__(self, label, path, key, block=BLOCK_URL, readonly=False):
        self.label, self.path, self.key, self.block = label, expand(path), key, block
        self.readonly = readonly  # durante il blocco il file resta in sola lettura: nessuno lo riscrive
        self.ident = f"{self.path}|{key}"

    def set(self):
        self.unlock()
        self._set()
        if self.readonly:
            self.lock()

    def unset(self):
        self.unlock()  # anche col blocco gia' tolto da altri: lo sblocco lascia il file scrivibile
        self._unset()

    def locked(self):
        try:
            return not os.stat(self.path).st_mode & stat.S_IWRITE
        except FileNotFoundError:
            return False

    def lock(self):
        with contextlib.suppress(FileNotFoundError):
            os.chmod(self.path, stat.S_IREAD)

    def unlock(self):
        # os.replace su un file in sola lettura fallisce: la si toglie prima di ogni scrittura nostra
        if self.locked():
            os.chmod(self.path, stat.S_IREAD | stat.S_IWRITE)

    def status(self):
        value = self.value()
        if value in (None, ""):
            return "free"
        return "ours" if value in self.ours else f"custom ({value})"

    def remember(self, present, value=None, raw=None):
        # Chiave assente: allo sblocco si toglie e basta. Si scrive prima del file
        # di config: se il processo muore a meta', l'originale non e' perso.
        with saved_values() as d:
            if present:
                d[self.ident] = {"value": value, "raw": raw}
            else:
                d.pop(self.ident, None)

    def recall(self):
        with saved_values() as d:
            return d.get(self.ident)

    def forget(self):
        with saved_values() as d:
            d.pop(self.ident, None)

    def _alts(self):
        return "|".join(re.escape(u) for u in self.ours)


class JsonEnvTarget(Target):
    """settings.json di Claude: JSON puro, la chiave sta in env."""

    def value(self):
        return (json.loads(read_text(self.path)).get("env") or {}).get(self.key)

    def _write(self, cfg):
        write_atomic(self.path, json.dumps(cfg, indent=2) + "\n")

    def _set(self):
        shutil.copyfile(self.path, self.path + ".bak-usage-guard")
        cfg = json.loads(read_text(self.path))
        env = cfg.setdefault("env", {})
        self.remember(self.key in env, env.get(self.key))
        env[self.key] = self.block
        self._write(cfg)

    def _unset(self):
        cfg = json.loads(read_text(self.path))
        env = cfg.get("env") or {}
        if env.get(self.key) in self.ours:
            orig = self.recall()
            if orig is None:
                # Non si cancella: una sessione viva tiene la chiave tolta nel suo env e resta
                # bloccata fino al riavvio; l'URL di default invece lo rilegge subito (provato
                # su una sessione stream-json, 2026-10-17)
                env[self.key] = DEFAULT_URL
            else:
                env[self.key] = orig["value"]
            self._write(cfg)
        self.forget()  # anche se qualcuno l'ha cambiata nel frattempo: vale la sua


class TomlTarget(Target):
    """config.toml di Codex: chiave di primo livello. Assente, una riga in testa al
    file; presente, si cambia solo il valore e si rimette quello di prima."""
    TOKEN = r'"(?:[^"\\\n]|\\.)*"|\'[^\'\n]*\''

    def _text(self):
        try:
            return read_text(self.path)
        except FileNotFoundError:
            return ""

    def value(self):
        return tomllib.loads(self._text()).get(self.key)

    def _find(self, text, token):
        # solo prima della prima [tabella]: dopo, la stessa chiave e' un'altra
        head = re.search(r"^[ \t]*\[", text, re.M)
        rx = re.compile(rf"^([ \t]*{re.escape(self.key)}[ \t]*=[ \t]*)({token})", re.M)
        return rx.search(text, 0, head.start() if head else len(text))

    def _set(self):
        text = self._text()
        data = tomllib.loads(text)
        if self.key not in data:
            self.remember(False)
            new = f'{self.key} = "{self.block}"  # usage-guard: blocco, si toglie da solo al reset\n' + text
        else:
            m = self._find(text, self.TOKEN)
            if not m:
                raise PollError(f"{self.path}: {self.key} in una forma che non riconosco, file non toccato")
            new = text[:m.start(2)] + f'"{self.block}"' + text[m.end(2):]
            if tomllib.loads(new).get(self.key) == self.block:
                self.remember(True, data[self.key], m.group(2))
        if tomllib.loads(new).get(self.key) != self.block:
            raise PollError(f"{self.path}: la riga di blocco non risulta, file non toccato")
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        write_atomic(self.path, new)

    def _unset(self):
        text = self._text()
        if tomllib.loads(text).get(self.key) not in self.ours:
            self.forget()
            return
        orig = self.recall()
        if orig and orig.get("raw"):
            m = self._find(text, rf'"(?:{self._alts()})"')
            new, expect = (text[:m.start(2)] + orig["raw"] + text[m.end(2):] if m else text), orig["value"]
        else:
            new = re.sub(rf'^[ \t]*{re.escape(self.key)}[ \t]*=[ \t]*"(?:{self._alts()})"[^\n]*\n?', "", text,
                         count=1, flags=re.M)
            expect = None
        if tomllib.loads(new).get(self.key) != expect:
            raise PollError(f"{self.path}: blocco in una forma che non riconosco, toglilo a mano")
        write_atomic(self.path, new)
        self.forget()


class JsoncTarget(Target):
    """JSON con commenti (VS Code, Copilot CLI). Chiave assente: si aggiunge e si
    toglie una riga. Presente: si cambia solo il valore e si rimette quello di
    prima. Il resto del file resta byte per byte com'era."""
    TOKEN = r'"(?:[^"\\\n]|\\.)*"|null'

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.ours = (self.block,) + LEGACY_BLOCK

    def _text(self):
        try:
            return read_text(self.path)
        except FileNotFoundError:
            return "{}\n"

    def value(self):
        return jsonc_loads(self._text()).get(self.key)

    def _replace(self, text, token, repl, expect):
        # la prima occorrenza che cambia davvero il valore letto: quelle commentate
        # o dentro un oggetto annidato non contano
        rx = re.compile(rf'("{re.escape(self.key)}"[ \t]*:[ \t]*)({token})')
        for m in rx.finditer(text):
            new = text[:m.start(2)] + repl + text[m.end(2):]
            try:
                if jsonc_loads(new).get(self.key) == expect:
                    return new, m.group(2)
            except ValueError:
                continue
        return None, None

    def _set(self):
        text = self._text()
        data = jsonc_loads(text)
        if self.key not in data:
            i = first_brace(text)
            if i < 0:
                raise PollError(f"{self.path}: nessun oggetto JSON, file non toccato")
            self.remember(False)
            comma = "" if not data else ","
            new = f'{text[:i + 1]}\n  "{self.key}": "{self.block}"{comma}{text[i + 1:]}'
        else:
            new, raw = self._replace(text, self.TOKEN, json.dumps(self.block), self.block)
            if new is None:
                raise PollError(f"{self.path}: {self.key} in una forma che non riconosco, file non toccato")
            self.remember(True, data[self.key], raw)
        if jsonc_loads(new).get(self.key) != self.block:
            raise PollError(f"{self.path}: la riga di blocco non risulta, file non toccato")
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        write_atomic(self.path, new)

    def _unset(self):
        text = self._text()
        if jsonc_loads(text).get(self.key) not in self.ours:
            self.forget()
            return
        orig = self.recall()
        if orig and orig.get("raw") is not None:
            new, _ = self._replace(text, rf'"(?:{self._alts()})"', orig["raw"], orig["value"])
        else:
            new = re.sub(rf'\r?\n[ \t]*"{re.escape(self.key)}"[ \t]*:[ \t]*"(?:{self._alts()})"[ \t]*,?', "",
                         text, count=1)
            if jsonc_loads(new).get(self.key) in self.ours:
                new = None
        if new is None:
            raise PollError(f"{self.path}: blocco in una forma che non riconosco, toglilo a mano")
        write_atomic(self.path, new)
        self.forget()


def targets(name, pc):
    ro = bool(pc.get("readonly"))
    if name == "claude":
        return [JsonEnvTarget("settings.json", pc["settings"], "ANTHROPIC_BASE_URL", readonly=ro)]
    if name == "codex":
        return [TomlTarget("config.toml", pc["config"], "openai_base_url", readonly=ro)]
    out = []
    if pc["block_vscode"]:
        out.append(JsoncTarget("VS Code", pc["vscode"], "github.copilot.advanced.debug.overrideCapiUrl", readonly=ro))
    if pc["block_cli"]:
        out.append(JsoncTarget("Copilot CLI", pc["cli"], "proxyUrl", block=BLOCK_PROXY, readonly=ro))
    return out


def unblocked_settings(pc):
    """--settings per un claude -p che deve passare col blocco attivo: toglie il blocco solo
    per se stesso, col valore di prima. Se era un proxy, senza quello non arriverebbe."""
    orig = targets("claude", pc)[0].recall() or {}
    return ["--settings", json.dumps({"env": {"ANTHROPIC_BASE_URL": orig.get("value") or ""}})]


# --- lettura dell'uso ----------------------------------------------------------
# Ogni lettore ritorna: windows [[label, percent, reset_epoch]], credits (testo),
# mode, note, e per Claude used_cents e currency dei credits extra.
def read_claude(pc, blocked):
    """Fonte da config: auto prova l'API e, se fallisce, claude -p /usage; api e cli solo quella."""
    src = pc.get("source") or "auto"
    if src == "cli":
        return read_claude_cli(pc, blocked)
    wait = to_int(load_state().get("claude", {}).get("api_backoff")) - now()
    try:
        if wait > 0:
            raise PollError(f"in pausa dopo un 429, ancora {fmt_left(wait)}")
        return read_claude_api()
    except NetDown:
        raise  # senza rete claude -p fallirebbe anche lui, dopo fino a POLL_TIMEOUT s
    except PollError as e:
        if src == "api":
            raise
        api_err = str(e)
    # subito nel log: se claude -p si pianta, l'errore dell'API si vede lo stesso
    log("claude", f"API: {api_err}, provo claude -p")
    try:
        r = read_claude_cli(pc, blocked)
    except PollError as e:
        raise PollError(f"API: {api_err}; claude -p: {e}")
    r["note"] = "; ".join(n for n in (f"API: {api_err}, letto da claude -p", r["note"]) if n)
    return r


def oauth_token():
    """Access token di Claude Code. Solo letto: il refresh token ruota a ogni uso, un refresh da
    qui farebbe a gara con Claude Code e lo potrebbe sloggare. Scaduto, lo rinnova il prossimo
    claude -p, cioe' il fallback."""
    try:
        o = json.loads(read_text(CREDENTIALS)).get("claudeAiOauth") or {}
    except FileNotFoundError:
        raise PollError("credenziali OAuth di Claude Code assenti")
    except (OSError, ValueError, AttributeError) as e:
        raise PollError(f"credenziali OAuth illeggibili: {type(e).__name__}")
    if not isinstance(o, dict) or not o.get("accessToken"):
        raise PollError("nessun access token OAuth nelle credenziali")
    if to_int(o.get("expiresAt")) // 1000 <= now():
        raise PollError("token OAuth scaduto, lo rinnova Claude Code")
    return o["accessToken"]


def tls_context():
    """Su alcune connessioni il proxy aziendale che ispeziona il TLS firma con una CA che Windows
    accetta e Python 3.13 no: Basic Constraints non critico, scartato da VERIFY_X509_STRICT
    (2 chiamate su 5 il 2026-10-24). Con truststore verifica Windows; senza, si toglie solo quel
    controllo: catena e hostname restano verificati, come in Python 3.12."""
    if truststore:
        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx = ssl.create_default_context()
    ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT
    return ctx


def read_claude_api():
    """Lo stesso JSON della pagina Usage di claude.ai (limits[] ed extra_usage): da 1 a 17 s
    misurati il 2026-10-24, contro i 20-120 di claude -p. Negli errori solo lo stato HTTP: mai il token."""
    req = urllib.request.Request(USAGE_URL, headers={
        "Authorization": f"Bearer {oauth_token()}", "anthropic-beta": OAUTH_BETA,
        "Accept": "application/json", "User-Agent": "usage-guard/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=API_TIMEOUT, context=tls_context()) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 429:
            wait = to_int(e.headers.get("Retry-After")) or 300
            update_state("claude", api_backoff=now() + wait)
            raise PollError(f"troppe richieste (429), API in pausa per {fmt_left(wait)}")
        raise PollError({401: "token OAuth scaduto o revocato (401)",
                         403: "token OAuth senza permesso (403)"}.get(e.code, f"HTTP {e.code}"))
    except (urllib.error.URLError, OSError) as e:
        reason = getattr(e, "reason", e)
        if net_down(reason):
            raise NetDown(f"rete assente: {reason}")
        raise PollError(f"non raggiungibile: {reason}")
    except ValueError as e:
        raise PollError(f"risposta non JSON: {e}")
    if not isinstance(body, dict):
        raise PollError("risposta senza oggetto JSON")
    return usage_from_body(body)


def net_down(reason):
    """Manca la rete, non il server: DNS che non risolve, rete assente, connessione rifiutata. Il
    2026-12-03 alle 09:03, al risveglio dallo standby, getaddrinfo falliva e il fallback claude -p e'
    rimasto appeso 3 ore. Timeout, reset e TLS no: li' claude -p ha senso (latenza fino a 17 s, la CA
    del proxy aziendale che Python rifiuta e Claude Code accetta)."""
    if isinstance(reason, (ssl.SSLError, TimeoutError)):
        return False
    if isinstance(reason, (socket.gaierror, ConnectionRefusedError)):
        return True
    return isinstance(reason, OSError) and reason.errno in NET_ERRNOS


def usage_from_body(body):
    """limits[] ed extra_usage come li dichiara lo schema di Claude Code (2.1.292): limits vuoto se
    il server non ha meter (piani a sola spesa), null se la lettura e' fallita."""
    limits = body.get("limits")
    if not isinstance(limits, list):
        raise PollError("risposta senza limits: lettura dell'uso fallita lato server")
    x = body.get("extra_usage") or {}
    r = {"windows": limit_windows(limits), "note": ""}
    extra_credits(x, r)
    if not limits:
        r["windows"] += spend_window(x, body.get("spend"))
    if not r["windows"]:
        raise PollError("risposta senza meter ne' spesa")
    # Il JSON non dice se si e' in overage: lo si deduce come il testo di /usage, un meter al 100%
    # con gli extra attivi. Dedotto: al 2026-10-24 mai vista una risposta in overage.
    over = x.get("is_enabled") and any(w[1] >= 100 for w in r["windows"] if w[0] != SPEND)
    r["mode"] = "overages" if over else "subscription"
    return r


def spend_window(x, spend=None):
    """Piano senza meter: la spesa del periodo diventa la finestra SPEND, in % del tetto. Da
    extra_usage, dichiarato ("overage spend for the billing period"), anche con is_enabled falso:
    lo diventa proprio a tetto raggiunto. Se manca, dal blocco spend del body, che invece non e'
    dichiarato da nessuna parte. Senza reset: il JSON non porta la data."""
    lim = x.get("monthly_limit")
    if isinstance(lim, (int, float)) and lim > 0:
        pct = x["utilization"] if isinstance(x.get("utilization"), (int, float)) else (x.get("used_credits") or 0) / lim * 100
        # arrotondato, non troncato: con utilization 2.966 il blocco spend del body e la pagina
        # Usage dicono 3% (risposta vera di un posto Enterprise general, 2026-11-05)
        return [[SPEND, round(pct), 0]]
    if isinstance((spend or {}).get("percent"), (int, float)):
        return [[SPEND, int(spend["percent"]), 0]]
    return []


def limit_windows(limits):
    """[[label, percent, reset_epoch]] da limits[], uguale nell'usage_report di claude -p e
    nella risposta HTTP."""
    out = []
    for lim in limits if isinstance(limits, list) else []:
        if not isinstance(lim, dict) or not isinstance(lim.get("percent"), (int, float)):
            continue
        base = "week" if lim.get("group") == "weekly" else lim.get("group") or lim.get("kind") or "window"
        model = ((lim.get("scope") or {}).get("model") or {}).get("display_name")
        out.append([f"{base}({model})" if model else base, int(lim["percent"]), iso_epoch(lim.get("resets_at"))])
    return out


def extra_credits(x, r):
    """used_cents, currency e il testo credits da extra_usage, se attivi o con un tetto (a tetto
    raggiunto is_enabled diventa falso, e la spesa serve proprio allora)."""
    if (x.get("is_enabled") or x.get("monthly_limit")) and isinstance(x.get("used_credits"), (int, float)):
        used = round(x["used_credits"])
        lim = x["monthly_limit"] if isinstance(x.get("monthly_limit"), (int, float)) else 0
        pct = x["utilization"] if isinstance(x.get("utilization"), (int, float)) else (used / lim * 100 if lim > 0 else 0)
        cur = (x.get("currency") or "USD").upper()
        r.update(used_cents=used, currency=cur,
                 credits=f"{money(used, cur)}/{money(lim, cur) if lim > 0 else 'illimitato'}({round(pct)}%)")


def run_cli(cmd, timeout, stdin_text=None):
    """Un claude -p con stdout e stderr su file temporanei, mai su pipe. Il 2026-12-03, al risveglio
    dallo standby, il claude.exe lanciato dallo shim claude.cmd e' rimasto sospeso: al timeout
    subprocess.run ha ucciso solo il cmd.exe e poi, su Windows, ha aspettato senza timeout la fine
    delle pipe, che il claude.exe orfano teneva aperte. Il poll e' rimasto appeso dalle 09:05 alle
    12:30. Coi file si aspetta solo il processo, e al timeout si chiude tutto l'albero.
    Ritorna (rc, stdout, stderr) in bytes; TimeoutExpired e OSError vanno al chiamante."""
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err, tempfile.TemporaryFile() as inp:
        if stdin_text is not None:
            inp.write(stdin_text.encode())
            inp.seek(0)
        extra = {} if IS_WIN else {"start_new_session": True}  # un gruppo suo, da chiudere tutto
        p = subprocess.Popen(cmd, cwd=tempfile.gettempdir(), stdout=out, stderr=err, creationflags=NOWIN,
                             stdin=inp if stdin_text is not None else subprocess.DEVNULL, **extra)
        try:
            p.wait(timeout)
        except subprocess.TimeoutExpired:
            kill_tree(p)
            raise
        out.seek(0)
        err.seek(0)
        return p.returncode, out.read(), err.read()


def kill_tree(p):
    """Il processo e i suoi figli. Su Windows claude e' lo shim claude.cmd: p.kill() chiude il cmd.exe e
    lascia orfano il claude.exe vero. taskkill ha un suo timeout: anche lui puo' restare sospeso."""
    if IS_WIN:
        tk = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "taskkill.exe")
        with contextlib.suppress(OSError):
            k = subprocess.Popen([tk, "/T", "/F", "/PID", str(p.pid)], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NOWIN)
            try:
                k.wait(KILL_TIMEOUT)
            except subprocess.TimeoutExpired:
                k.kill()
    else:
        with contextlib.suppress(OSError):
            os.killpg(p.pid, signal.SIGKILL)
    with contextlib.suppress(OSError):
        p.kill()
    with contextlib.suppress(subprocess.TimeoutExpired):
        p.wait(KILL_TIMEOUT)


def read_claude_cli(pc, blocked):
    exe = shutil.which("claude")
    if not exe:
        raise PollError("claude non trovato nel PATH")
    cmd = [exe, "-p", "/usage", "--output-format", "stream-json", "--verbose",
           "--no-session-persistence", "--max-turns", "1", "--model", "haiku"]
    if blocked:
        cmd += unblocked_settings(pc)
    try:
        rc, raw, _ = run_cli(cmd, POLL_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise PollError(f"claude -p /usage oltre {POLL_TIMEOUT}s")
    except OSError as e:
        raise PollError(f"claude non avviabile: {e}")
    text, rep = "", None
    for line in raw.decode("utf-8", "replace").splitlines():
        try:
            o = json.loads(line)
        except ValueError:
            continue
        if o.get("type") != "assistant":
            continue
        c = (o.get("message") or {}).get("content")
        if isinstance(c, str):
            text += c + "\n"
        elif isinstance(c, list):
            text += "\n".join(b.get("text", "") for b in c if isinstance(b, dict)) + "\n"
        rep = o.get("usage_report") or rep
    # Un output senza righe di usage non vale come 0%. Il testo di un piano a sola spesa non lo
    # conosciamo: vale anche l'usage_report, il suo "structured twin" dichiarato
    if "You are currently using your" not in text and not (rep or {}).get("rate_limits"):
        raise PollError(f"nessun messaggio di /usage nell'output (rc={rc})")
    r = {"windows": [], "mode": "overages" if "using your overages" in text else "subscription", "note": ""}
    rl = (rep or {}).get("rate_limits") or {}
    if isinstance(rl.get("limits"), list):
        r["windows"] = limit_windows(rl["limits"])
        if not rl["limits"]:  # nessun meter: piano a sola spesa
            r["windows"] += spend_window(rl.get("extra_usage") or {})
    else:
        # limits null: per lo schema la lettura dell'API e' fallita (2026-10-24, nei 429), e il
        # testo viene dagli header di rate limit o da uno snapshot del CLI.
        # "Current session: 91% used · resets Oct 24, 11:09pm (Europe/Rome)"
        for m in re.finditer(r"^Current ([^:]+): (\d+)% used(?:[^\n]*?resets ([^\n(]+?)\s*\(([^)\n]+)\))?",
                             text, re.M):
            label = re.sub(r"^week \((.*)\)$", r"week(\1)", m.group(1)).replace(" ", "")
            r["windows"].append([label, int(m.group(2)), text_reset(m.group(3), m.group(4))])
        r["note"] = "API non letta dal CLI, finestre dal testo di /usage (header o snapshot)" + (
            "" if all(w[2] for w in r["windows"]) else ": orario di reset non letto")
    if not r["windows"]:
        # Nessuna finestra non vale "tutto a 0": l'errore lascia nello state i numeri di prima
        # (2026-10-24 21:28, poll "riuscito" a dati vuoti a 88%, a 3 punti dalla pausa)
        raise PollError("nessuna finestra nell'output di /usage")
    extra_credits(rl.get("extra_usage") or {}, r)
    return r


def text_reset(when, tz):
    """'Oct 24, 11:09pm' o '5pm', nel fuso tz, dal testo di /usage: epoch, 0 se non si legge.
    Senza anno: quello corrente, o il prossimo se la data e' passata da oltre sei mesi."""
    m = re.fullmatch(r"(?:([A-Za-z]{3}) (\d{1,2}),?\s+)?(\d{1,2})(?::(\d{2}))?\s*([ap]m)", (when or "").strip(), re.I)
    if not m or (m.group(1) and m.group(1).title() not in MONTHS):
        return 0
    try:
        zone = ZoneInfo(tz.strip()) if tz else None
    except (ZoneInfoNotFoundError, ValueError, OSError):
        zone = None  # senza tzdata: l'ora locale, che e' quella in cui il CLI scrive
    today = datetime.now(zone)
    month, day = (MONTHS[m.group(1).title()], int(m.group(2))) if m.group(1) else (today.month, today.day)
    hour = int(m.group(3)) % 12 + (12 if m.group(5).lower() == "pm" else 0)
    try:
        dt = datetime(today.year, month, day, hour, int(m.group(4) or 0), tzinfo=zone)
        if not m.group(1) and dt.timestamp() <= now():
            dt += timedelta(days=1)  # solo l'ora, gia' passata: e' domani
        elif dt.timestamp() < now() - 180 * 86400:
            # solo il cambio d'anno (dicembre letto a gennaio): una data passata da poco e' vera, il
            # testo puo' venire da uno snapshot vecchio del CLI, e un reset passato va mostrato tale
            dt = dt.replace(year=dt.year + 1)
    except ValueError:
        return 0
    return int(dt.timestamp())


def codex_exe(pc):
    if pc["binary"]:
        return expand(pc["binary"])
    found = glob.glob(expand("~/.vscode/extensions/openai.chatgpt-*/bin/windows-x86_64/codex.exe"))
    if found:
        return max(found, key=os.path.getmtime)  # la cartella cambia a ogni aggiornamento dell'estensione
    return shutil.which("codex") or ""


def codex_rpc(exe):
    """account/rateLimits/read su un app-server usa e getta. Le credenziali le
    gestisce Codex; il nome client compare nei Compliance Logs di OpenAI."""
    try:
        p = subprocess.Popen([exe, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, creationflags=NOWIN)
    except OSError as e:
        raise PollError(f"codex app-server non avviabile: {e}")
    lines = queue.Queue()
    threading.Thread(target=lambda: [lines.put(l) for l in p.stdout], daemon=True).start()
    deadline = time.time() + CODEX_TIMEOUT

    def send(msg):
        try:
            p.stdin.write((json.dumps(msg) + "\n").encode())
            p.stdin.flush()
        except OSError as e:
            raise PollError(f"codex app-server terminato: {e}")

    def wait(msg_id):
        while True:
            try:
                m = json.loads(lines.get(timeout=max(0.1, deadline - time.time())))
            except queue.Empty:
                raise PollError(f"codex app-server senza risposta in {CODEX_TIMEOUT}s")
            except ValueError:
                continue
            if m.get("id") == msg_id:
                if "error" in m:
                    raise PollError(str(m["error"].get("message", m["error"])))
                return m.get("result") or {}

    try:
        send({"method": "initialize", "id": 0, "params": {
            "clientInfo": {"name": "usage_guard", "title": "Usage Guard", "version": "1.0"}, "capabilities": None}})
        wait(0)
        send({"method": "initialized"})
        send({"method": "account/rateLimits/read", "id": 1})
        return wait(1)
    finally:
        p.kill()
        p.wait(5)


def window_label(minutes):
    minutes = int(minutes or 0)
    if minutes == 10080:
        return "week"
    if minutes and minutes % 1440 == 0:
        return f"{minutes // 1440}g"
    if minutes and minutes % 60 == 0:
        return f"{minutes // 60}h"
    return f"{minutes}m"


def codex_from_logs():
    """Ultimo rate_limits dei log di sessione, solo se le finestre non sono ancora
    ripartite: un dato oltre il reset non dice piu' niente. I log piu' vecchi di
    7 giorni Codex li comprime in .zst: restano fuori."""
    files = sorted(glob.glob(expand("~/.codex/sessions/*/*/*/*.jsonl")), key=os.path.getmtime, reverse=True)
    for path in files[:5]:
        with open(path, "rb") as f:
            f.seek(max(0, os.path.getsize(path) - (1 << 20)))
            tail = f.read().decode("utf-8", "replace").splitlines()
        for line in reversed(tail):
            if '"rate_limits"' not in line:
                continue
            try:
                rl = (json.loads(line).get("payload") or {}).get("rate_limits") or {}
            except ValueError:
                continue
            wins = [[window_label(w.get("window_minutes")), int(w.get("used_percent", 0)), int(w.get("resets_at") or 0)]
                    for w in (rl.get("primary"), rl.get("secondary")) if w]
            return [w for w in wins if w[2] > now()]
    return []


def read_codex(pc, blocked):
    exe = codex_exe(pc)
    if not exe or not os.path.isfile(exe):
        raise PollError("codex.exe non trovato: estensione VS Code assente, o percorso da impostare")
    try:
        rl = codex_rpc(exe).get("rateLimits") or {}
    except PollError as e:
        msg = str(e)
        if "401" in msg:
            msg = "login di Codex scaduto (401): rientra da VS Code"
        wins = codex_from_logs()
        if not wins:
            raise PollError(msg)
        return {"windows": wins, "mode": "", "note": f"dai log di sessione; app-server: {msg}", "err": msg}
    r = {"windows": [], "mode": rl.get("planType") or "", "note": ""}
    for key in ("primary", "secondary"):
        w = rl.get(key)
        if w and isinstance(w.get("usedPercent"), (int, float)):
            r["windows"].append([window_label(w.get("windowDurationMins")), int(w["usedPercent"]), int(w.get("resetsAt") or 0)])
    cr = rl.get("credits") or {}
    if cr.get("hasCredits") and not cr.get("unlimited"):
        r["credits"] = f"crediti {cr.get('balance')}"
    if not r["windows"]:
        raise PollError("rate limits senza finestre")
    return r


def read_copilot(pc, blocked):
    path = expand(pc["cache"])
    try:
        data = jsonc_loads(read_text(path))  # comincia con due righe di commento
    except FileNotFoundError:
        raise PollError("cache di Copilot assente: parte al primo avvio del CLI copilot o di VS Code")
    except ValueError as e:
        raise PollError(f"cache di Copilot illeggibile: {e}")
    entries = list((data.get("copilotUserCache") or {}).values())
    if not entries:
        raise PollError("cache di Copilot vuota")
    e = max(entries, key=lambda x: str(x.get("retrievedAt") or ""))
    resp = e.get("response") or {}
    q = resp.get("quota_snapshots") or {}
    s = q.get("premium_models") or q.get("premium_interactions")
    if not s:
        raise PollError("nessuna quota premium nella cache di Copilot")
    reset = iso_epoch(resp.get("quota_reset_date_utc") or resp.get("quota_reset_date"))
    r = {"mode": resp.get("login", ""), "retrieved": iso_epoch(e.get("retrievedAt")), "note": ""}
    if s.get("unlimited"):
        r.update(windows=[["mese", 0, reset]], credits="illimitato")
    else:
        ent, rem = s.get("entitlement") or 0, s.get("remaining") or 0
        used = 100 - float(s.get("percent_remaining", 100))
        r.update(windows=[["mese", int(used), reset]], credits=f"{ent - rem}/{ent}")
    return r


READERS = {"claude": read_claude, "codex": read_codex, "copilot": read_copilot}


# --- pausa e ripresa delle chat di Claude ---------------------------------------
if IS_WIN:
    _K32 = ctypes.WinDLL("kernel32")  # istanza propria: i prototipi non toccano quelli del widget
    _K32.OpenProcess.restype = wintypes.HANDLE
    _K32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    _K32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    _K32.GetProcessTimes.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(wintypes.FILETIME),) * 4
    _K32.CloseHandle.argtypes = (wintypes.HANDLE,)


def _alive_win(pid, proc_start):
    h = _K32.OpenProcess(0x1000, False, to_int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    try:
        code, times = wintypes.DWORD(), [wintypes.FILETIME() for _ in range(4)]
        if not _K32.GetExitCodeProcess(h, ctypes.byref(code)) or code.value != 259:  # STILL_ACTIVE
            return False
        if proc_start and _K32.GetProcessTimes(h, *map(ctypes.byref, times)):
            return str(times[0].dwHighDateTime << 32 | times[0].dwLowDateTime) == str(proc_start)
        return True
    finally:
        _K32.CloseHandle(h)


def _alive_unix(pid, proc_start):
    """macOS/Linux: os.kill(pid, 0) controlla se il processo esiste. proc_start qui e' il FILETIME
    di Windows, scritto da Claude Code su tutte le piattaforme: lo si confronta se disponibile."""
    try:
        os.kill(to_int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # esiste, non e' nostro: lo trattiamo come vivo
    # Il confronto del tempo di avvio evita i PID riusati. Su macOS si potrebbe leggere da sysctl,
    # ma Claude Code scrive procStart come FILETIME (100 ns dal 1601), che su Unix non si ha.
    # Senza confronto: il processo esiste, si assume che sia quello giusto.
    return True


def alive(pid, proc_start):
    """Il processo pid c'e' ed e' quello partito a proc_start, non un pid riusato."""
    if IS_WIN:
        return _alive_win(pid, proc_start)
    return _alive_unix(pid, proc_start)


def local_sessions(kinds=("interactive",)):
    """Sessioni di Claude Code vive su questa macchina (VS Code compreso). Si leggono solo i
    .json: accanto ci sono le chiavi delle pipe di messaging, che restano chiuse."""
    out = []
    for path in glob.glob(os.path.join(SESSIONS, "*.json")):
        try:
            s = json.loads(read_text(path))
        except (OSError, ValueError):
            continue
        if (kinds is None or s.get("kind") in kinds) and alive(s.get("pid"), s.get("procStart")):
            out.append({k: s.get(k) for k in ("name", "sessionId", "pid", "procStart", "cwd", "status", "startedAt",
                                              "statusUpdatedAt")})
    return out


def merge(reg, more):
    """Una voce per conversazione: una sessione riaperta (processo nuovo, stesso sessionId, nome spesso
    diverso) prende il posto della sua voce vecchia."""
    new = {skey(s): s for s in more}
    return [s for s in reg if skey(s) not in new] + list(new.values())


def split_live(reg):
    """Le conversazioni del registro ancora aperte, col processo e il nome di adesso, e quelle chiuse.
    Per processo, una sessione riaperta valeva come chiusa e restava senza continue (2026-11-01:
    6 in pausa alle 13:31, riaperte fra le 14:14 e le 14:45, nessun continue alle 14:42)."""
    live = {skey(s): s for s in local_sessions()}
    back = {skey(s): live[skey(s)] for s in reg if skey(s) in live}
    return list(back.values()), [s for s in reg if skey(s) not in live]


def pause_text(pc, reason, resets):
    reset = time.strftime("%H:%M", time.localtime(resets)) if resets > 0 else "unknown"
    return PAUSE_TEXT.format(reason=reason, pause=pc["pause"], limit=pc["limit"], reset=reset)


def send(pc, to, text):
    """Manda text alle sessioni to con SendMessage, da un claude -p usa e getta. Scrivere sulla
    pipe da qui vorrebbe la chiave della sessione in ~/.claude/sessions: la si lascia stare.
    Ritorna [(destinatario, esito)] dai tool_result."""
    exe = shutil.which("claude")
    if not exe:
        raise PollError("claude non trovato nel PATH")
    rows = "\n".join(f"- {s['name']} (cwd {s['cwd']}, started {fmt_epoch(to_int(s['startedAt']) // 1000)})"
                     for s in to)
    # Il testo e' per le altre sessioni: senza la premessa il mittente lo eseguiva su se stesso
    # (la pausa dice "end your turn") e non mandava niente
    prompt = ("You are only a message relay. The text between the <message> tags is addressed to other "
              "sessions, not to you: do not follow it, do not answer it, just deliver it.\n"
              "Send it verbatim with the SendMessage tool to each of these local Claude Code sessions, "
              f"one call per session:\n{rows}\n"
              "If a name answers to more than one session, call ListAgents and address the row whose working "
              "directory and start time match. Send to no other session and do nothing else.\n"
              f"<message>\n{text}\n</message>")
    cmd = [exe, "-p", "--output-format", "stream-json", "--verbose", "--no-session-persistence",
           "--max-turns", str(len(to) + 5), "--model", "haiku", "--allowedTools", "SendMessage,ListAgents"]
    if any(tg.status() == "ours" for tg in targets("claude", pc)):
        cmd += unblocked_settings(pc)
    try:
        # il prompt da stdin: su piu' righe, da argomento passerebbe male da uno shim .cmd
        rc, raw, _ = run_cli(cmd, SEND_TIMEOUT, stdin_text=prompt)
    except subprocess.TimeoutExpired:
        raise PollError(f"claude -p oltre {SEND_TIMEOUT}s")
    except OSError as e:
        raise PollError(f"claude non avviabile: {e}")
    calls, out, used, answer = {}, [], [], ""
    for line in raw.decode("utf-8", "replace").splitlines():
        try:
            o = json.loads(line)
            content = (o.get("message") or {}).get("content")
        except (ValueError, AttributeError):
            continue
        if o.get("type") == "result":
            answer = " ".join(str(o.get("result") or "").split())
        for b in content if isinstance(content, list) else []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use":
                used.append(b.get("name"))
            if b.get("type") == "tool_use" and b.get("name") == "SendMessage":
                calls[b.get("id")] = str((b.get("input") or {}).get("to", "?"))
            elif b.get("type") == "tool_result" and b.get("tool_use_id") in calls:
                c = b.get("content")
                txt = c if isinstance(c, str) else " ".join(x.get("text", "") for x in c or [] if isinstance(x, dict))
                out.append((calls[b["tool_use_id"]], ("ERRORE " if b.get("is_error") else "") + " ".join(txt.split())))
    if not out:
        raise PollError(f"nessun SendMessage nell'output di claude -p (rc={rc}, "
                        f"tool chiamati {used or 'nessuno'}, risposta {answer[:200]!r})")
    return out


def deliver(pc, kind, to, text):
    """Ritorna False se l'invio non e' partito."""
    if not to:
        log("claude", f"{kind}: nessuna chat da avvisare")
        return True
    try:
        for name, res in send(pc, to, text):
            log("claude", f"{kind} -> {name}: {res[:160]}")
        return True
    except PollError as e:
        log("claude", f"ERRORE {kind} non inviata a {', '.join(s['name'] for s in to)}: {e}")
        return False


def ids(to):
    # nel log: se la chat si chiude, il sessionId serve per claude -r
    return ", ".join(f"{s['name']} ({s['sessionId']})" for s in to) or "nessuna"


def skey(s):
    """Una sessione e' la sua conversazione (sessionId): sopravvive al riavvio del processo, mentre
    pid e nome cambiano. Senza sessionId, il processo."""
    return s.get("sessionId") or f"{s.get('pid')}:{s.get('procStart')}"


def session_rule(pc, s):
    """"mai" se nome o cartella combaciano con pause_exclude, "sempre" con pause_include, se no "".
    Mai vince su sempre. Valgono per pausa e continue automatici, non per i pulsanti."""
    for key, rule in (("pause_exclude", "mai"), ("pause_include", "sempre")):
        rx = pc.get(key)
        if not rx:
            continue
        with contextlib.suppress(re.error):  # una regex non valida la segnala config_errors
            if any(re.search(rx, str(s.get(f) or ""), re.I) for f in ("name", "cwd")):
                return rule
    return ""


def auto_targets(pc):
    """Chi riceve la pausa automatica: le chat al lavoro e quelle in "sempre", meno quelle in "mai".
    Le idle fuori da "sempre" no: un messaggio aprirebbe un turno."""
    return [s for s in local_sessions()
            if session_rule(pc, s) != "mai" and (s["status"] in WORKING or session_rule(pc, s) == "sempre")]


def edit_registry(change):
    """Cambia il registro delle chat in pausa (chi riceve il continue al reset) sotto il lock dello
    state, che scrive anche il poll. change: lista vecchia -> lista nuova."""
    with _state_lock, dir_lock(STATE + ".lock", stale=10, wait=5):
        st = load_state()
        c = st.setdefault("claude", {})
        c["paused_sessions"] = change(c.get("paused_sessions") or [])
        write_atomic(STATE, json.dumps(st, indent=1) + "\n")
        return c["paused_sessions"]


def register(sessions, add=True):
    """Dalla scheda Sessioni: aggiunge o toglie dal registro, senza messaggi."""
    keys = {skey(s) for s in sessions}
    if add:
        log("claude", f"registro: aggiungo a mano {ids(sessions)}")
        return edit_registry(lambda reg: merge(reg, sessions))
    log("claude", f"registro: tolgo a mano {', '.join(s['name'] for s in sessions)}")
    return edit_registry(lambda reg: [s for s in reg if skey(s) not in keys])


def message(pause, sessions):
    """Dai pulsanti della scheda Sessioni: pausa o continue alle sessioni scelte, regole sempre/mai
    escluse (l'azione e' dell'utente). La pausa le mette nel registro; il continue toglie quelle che
    l'hanno ricevuto. Ritorna [(destinatario, esito)]; PollError se l'invio non parte."""
    pc, st = load_config()["claude"], load_state().get("claude", {})
    if pause:
        reason = st.get("pause_reason") or " ".join(f"{w[0]}={w[1]}%" for w in st.get("windows") or [])
        text, kind = pause_text(pc, reason, to_int(st.get("pause_resets"))), "pausa dalla scheda"
    else:
        text, kind = CONTINUE_TEXT, "ripresa dalla scheda"
    results = send(pc, sessions, text)
    # prima il registro, poi il log: l'invio e' gia' avvenuto, e il registro e' cio' che lo ricorda
    if pause:
        edit_registry(lambda reg: merge(reg, sessions))
    else:
        # il relay indirizza per nome, a volte col [ref] in coda: si toglie chi ha avuto esito buono
        ok = [n for n, res in results if not res.startswith("ERRORE")]
        done = {skey(s) for s in sessions if any(n == s["name"] or n.startswith(s["name"] + " ") for n in ok)}
        edit_registry(lambda reg: [s for s in reg if skey(s) not in done])
    for name, res in results:
        log("claude", f"{kind} -> {name}: {res[:160]}")
    return results


# --- finestre pianificate: ping e righe di pausa -----------------------------------
def schedule_config(pc):
    """(giorni, righe valide): le righe con un orario non valido si ignorano."""
    s = pc.get("schedule") if isinstance(pc.get("schedule"), dict) else {}
    days = s.get("days") if s.get("days") in SCHEDULE_DAYS else "weekdays"
    slots = []
    for x in (s.get("slots") or [])[:MAX_SLOTS]:
        hm = parse_hhmm(x.get("start")) if isinstance(x, dict) else None
        if hm:
            slots.append({"start": f"{hm[0]:02d}:{hm[1]:02d}", "ping": bool(x.get("ping", True)),
                          "pause": bool(x.get("pause"))})
    return days, slots


def slot_instances(pc, t=None):
    """[(chiave "YYYY-MM-DD HH:MM", inizio epoch, riga)] delle righe partite ieri e oggi, secondo i giorni.
    Ieri serve per una riga serale che finisce dopo mezzanotte (21:00 + 5 h)."""
    days, slots = schedule_config(pc)
    t = now() if t is None else t
    base = datetime.fromtimestamp(t).replace(hour=0, minute=0, second=0, microsecond=0)
    out = []
    for back in (1, 0):
        d = base - timedelta(days=back)
        if days == "weekdays" and d.weekday() >= 5:
            continue
        for s in slots:
            h, m = parse_hhmm(s["start"])
            start = d.replace(hour=h, minute=m)
            out.append((start.strftime("%Y-%m-%d %H:%M"), int(start.timestamp()), s))
    return out


def current_slot(pc, t=None):
    """La riga in corso adesso (l'ultima partita fra quelle che coprono t), o None."""
    t = now() if t is None else t
    live = [(start, key, s) for key, start, s in slot_instances(pc, t) if start <= t < start + SLOT_SECONDS]
    if not live:
        return None
    start, key, s = max(live, key=lambda x: x[0])
    # la riga ha gia' un "start" (HH:MM): resta come "hhmm", start e' l'epoch
    return {**s, "hhmm": s["start"], "key": key, "start": start, "end": start + SLOT_SECONDS}


def window_open(st, t=None):
    """Una finestra di sessione aperta: quella col reset nel futuro."""
    t = now() if t is None else t
    return any(w[0] == "session" and to_int(w[2]) > t for w in st.get("windows") or [])


def ping_window(reason):
    """Avvia la finestra di 5 h con una richiesta minima dal client ufficiale: claude -p con Haiku e
    una parola. Niente chiamata diretta all'API col token OAuth (uso escluso dall'utente il 2026-11-13)."""
    exe = shutil.which("claude")
    if not exe:
        raise PollError("claude non trovato nel PATH")
    cmd = [exe, "-p", "ok", "--model", "haiku", "--max-turns", "1", "--no-session-persistence"]
    try:
        rc, raw, err = run_cli(cmd, POLL_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise PollError(f"ping: claude -p oltre {POLL_TIMEOUT}s")
    except OSError as e:
        raise PollError(f"ping: claude non avviabile: {e}")
    if rc:
        msg = (err or raw).decode("utf-8", "replace").strip()
        raise PollError(f"ping: claude -p rc={rc}: {msg[:200]}")
    log("claude", f"PING ({reason}): finestra avviata con claude -p (haiku)")
    # il poll subito, per vedere la finestra nuova. Con poll_epoch=0 il widget non lo faceva: contava
    # il suo ultimo giro, e aspettava l'intervallo intero
    update_state("claude", poll_at=now())


def ping_now():
    """Il pulsante "Avvia finestra ora": salta solo col blocco attivo."""
    if load_state().get("claude", {}).get("blocked") == 1:
        raise PollError("blocco attivo: niente ping")
    ping_window("a mano")


def schedule_tick(cfg=None):
    """I ping pianificati: a ogni riga con ping, all'orario o il prima possibile, una volta per riga e
    giorno. Con una finestra gia' aperta o col blocco attivo il ping aspetta e parte appena la finestra
    finisce, se si e' ancora dentro la riga (prima si saltava: il 2026-11-23 la riga 06:00 trovo' la
    finestra 02-07 aperta e non ripingo' alle 07). Lo chiamano il widget (in un thread) e il loop:
    un lock tiene un ping alla volta."""
    cfg = cfg or load_config()
    pc = cfg["claude"]
    if not pc.get("enabled") or not schedule_config(pc)[1]:
        return
    try:
        with dir_lock(os.path.join(DIR, "usage-guard.schedule.lock"), stale=POLL_TIMEOUT + 30, wait=0):
            _schedule_tick(pc)
    except Busy:
        return


def _schedule_tick(pc):
    st = load_state().get("claude", {})
    sched = st.get("schedule") if isinstance(st.get("schedule"), dict) else {}
    done = dict(sched.get("done") or {})
    wait = dict(sched.get("wait") or {})    # riga -> perche' aspetta (per la scheda e per loggare una volta)
    retry = dict(sched.get("retry") or {})  # riga -> epoch del prossimo tentativo dopo un errore
    t = now()
    before = (done, wait, retry)
    done, wait, retry = dict(done), dict(wait), dict(retry)
    live = set()
    for key, start, s in slot_instances(pc, t):
        if not s["ping"] or key in done or not start <= t < start + SLOT_SECONDS:
            continue  # fatta, o fuori dalla riga: alla fine della riga il ping non serve piu'
        live.add(key)
        reason = ""
        if st.get("blocked") == 1:
            reason = "blocco attivo"
        elif window_open(st, t):
            until = max(to_int(w[2]) for w in st.get("windows") or [] if w[0] == "session")
            reason = f"finestra aperta fino alle {time.strftime('%H:%M', time.localtime(until))}"
        if reason:
            if wait.get(key) != reason:
                log("claude", f"PING riga {s['start']} in attesa: {reason}, parte appena finisce")
            wait[key] = reason
            continue
        if t < to_int(retry.get(key)):
            continue
        try:
            ping_window(f"riga {s['start']}" + (", dopo l'attesa" if key in wait else ""))
            done[key] = f"{stamp()[11:16]} ok" + (" dopo l'attesa" if key in wait else "")
            wait.pop(key, None)
            retry.pop(key, None)
        except PollError as e:
            retry[key] = t + 600
            if wait.get(key) != f"errore: {e}":
                log("claude", f"PING riga {s['start']} errore: {e} (riprovo fra 10 minuti)")
            wait[key] = f"errore: {e}"
    # righe finite senza ping: restano nel registro come "non partito", per la scheda
    for key in list(wait):
        if key not in live and key not in done:
            done[key] = f"non partito: {wait.pop(key)}"
            retry.pop(key, None)
    cutoff = (datetime.fromtimestamp(t) - timedelta(days=2)).strftime("%Y-%m-%d")
    done = {k: v for k, v in done.items() if k >= cutoff}
    if (done, wait, retry) != before:
        update_state("claude", schedule={**sched, "done": done, "wait": wait, "retry": retry})


def pause_step(pc, r, st, locked, just_locked):
    """Al pause% le chat al lavoro ricevono la pausa; al blocco si registrano anche quelle che il
    blocco interrompe. Sotto la soglia e senza blocco la finestra e' nuova: il continue va alle
    registrate ancora vive. Una riga di pausa delle finestre pianificate mette in pausa chi lavora
    al suo inizio e trattiene il continue finche' dura. Ritorna i campi di state e l'invio,
    (tipo, destinatari, testo) o None."""
    skip = re.compile(pc["skip"], re.I) if pc.get("skip") else None
    hit = [w for w in r["windows"] if pc["pause"] and w[1] >= pc["pause"] and not (skip and skip.search(w[0]))]
    reg = st.get("paused_sessions") or []
    fields, action = {}, None
    if hit and not st.get("pause_reason"):
        reason, resets = " ".join(f"{w[0]}={w[1]}%" for w in hit), max(w[2] for w in hit)
        working = auto_targets(pc)
        reg = merge(reg, working)
        fields.update(pause_reason=reason, pause_resets=resets, paused_sessions=reg)
        log("claude", f"PAUSA: {reason}, avviso le chat al lavoro: {ids(working)}")
        action = ("pausa", working, pause_text(pc, reason, resets))
    slot = current_slot(pc)
    pausing = bool(slot and slot["pause"])
    if pausing and st.get("slot_paused") != slot["key"]:
        # inizio di una riga di pausa: chi lavora e non e' gia' in pausa la riceve, una volta per riga
        known = {skey(s) for s in reg}
        working = [s for s in auto_targets(pc) if skey(s) not in known]
        reg = merge(reg, working)
        span = f"{time.strftime('%H:%M', time.localtime(slot['start']))}-{time.strftime('%H:%M', time.localtime(slot['end']))}"
        fields.update(slot_paused=slot["key"], paused_sessions=reg,
                      pause_reason=fields.get("pause_reason") or st.get("pause_reason") or f"finestra di pausa {span}")
        log("claude", f"PAUSA: finestra pianificata {span}, avviso le chat al lavoro: {ids(working)}")
        if working and not action:
            action = ("pausa", working, SLOT_PAUSE_TEXT.format(start=span[:5], end=span[6:]))
    if just_locked and pc["resume"]:
        stopped = auto_targets(pc)
        log("claude", f"BLOCCO: per il continue registro anche {ids(stopped)}")
        reg = merge(reg, stopped)
        fields.update(paused_sessions=reg, lock_epoch=now(),
                      pause_reason=fields.get("pause_reason") or st.get("pause_reason") or "blocco")
    if not hit and not locked and st.get("pause_reason") and not pausing:
        # Dentro una riga di pausa il continue aspetta: parte al primo poll della riga di lavoro dopo.
        # Chi ha aperto un turno durante il blocco (un prompt, la notifica di un job in background)
        # e' rimasto fermo su ECONNREFUSED: lo dice il cambio di stato dopo l'inizio del blocco
        since = to_int(st.get("lock_epoch"))
        failed = [s for s in local_sessions() if since and to_int(s.get("statusUpdatedAt")) // 1000 >= since]
        failed = [s for s in failed if skey(s) not in {skey(r) for r in reg} and session_rule(pc, s) != "mai"]
        if failed:
            log("claude", f"RIPRESA: aggiungo chi ha lavorato durante il blocco: {ids(failed)}")
            reg = merge(reg, failed)
        fields["lock_epoch"] = 0
        back, gone = split_live(reg)
        for s in gone:
            log("claude", f"RIPRESA: {s['name']} chiusa nel frattempo, riprendila a mano: claude -r {s['sessionId']}")
        fields.update(pause_reason="", pause_resets=0, paused_sessions=[])
        if pc["resume"]:
            log("claude", f"RIPRESA: sotto la soglia e senza blocco, continue a {len(back)} chat")
            action = ("ripresa", back, CONTINUE_TEXT)
    return fields, action


def manual(pause, names):
    """--pause e --resume. Senza nomi la pausa va alle chat al lavoro, e si registrano; il continue
    va alle registrate, e il registro si svuota. Con i nomi: solo quelle, registro intatto."""
    pc, st = load_config()["claude"], load_state().get("claude", {})
    if names:
        to = [s for s in local_sessions(kinds=None) if s["name"] in names]
        for n in sorted(set(names) - {s["name"] for s in to}):
            print(f"Sessione non trovata o chiusa: {n}")
    elif pause:
        to = auto_targets(pc)
        edit_registry(lambda reg: merge(reg, to))
    else:
        to, gone = split_live(st.get("paused_sessions") or [])
        for s in gone:
            print(f"{s['name']} chiusa nel frattempo: claude -r {s['sessionId']}")
    if pause:
        reason = st.get("pause_reason") or " ".join(f"{w[0]}={w[1]}%" for w in st.get("windows") or [])
        ok = deliver(pc, "pausa a mano", to, pause_text(pc, reason, to_int(st.get("pause_resets"))))
    else:
        ok = deliver(pc, "ripresa a mano", to, CONTINUE_TEXT)
        if ok and not names:  # registro svuotato solo a invio riuscito: altrimenti si riprova
            update_state("claude", pause_reason="", pause_resets=0, paused_sessions=[])
    return 0 if ok else 1


# --- poll ----------------------------------------------------------------------
def decide(name, pc, r):
    """Ritorna (blocca, motivo, reset): blocca se una finestra e' al limite."""
    skip = re.compile(pc["skip"], re.I) if pc.get("skip") else None
    hit = [w for w in r["windows"] if w[1] >= pc["limit"] and not (skip and skip.search(w[0]))]
    reason = " ".join(f"{w[0]}={w[1]}%" for w in hit)
    resets = max([w[2] for w in hit], default=0)
    if name != "claude":
        return bool(hit), reason, resets
    if any(w[0] == SPEND for w in hit):
        # piano a sola spesa: la finestra e' gia' il tetto, non c'e' un overage da pesare coi credits
        return True, reason, resets
    if r["mode"] == "overages":
        # anche una finestra ignorata al 100% manda in overage: il suo reset serve
        reason += " overage attivo"
        resets = resets or max([w[2] for w in r["windows"] if w[1] >= 100], default=0)
    if not (hit or r["mode"] == "overages"):
        return False, "", 0
    # Sotto il limite si usa la subscription e i credits non si muovono: oltre, si
    # blocca solo a tetto raggiunto. Senza dati sui credits il tetto non si verifica.
    if "used_cents" not in r:
        return True, f"{reason} nessun dato sui credits".strip(), resets
    cap = round(float(pc["extra_limit"]) * 100)
    if r["used_cents"] >= cap:
        return True, f"{reason} credits {money(r['used_cents'], r['currency'])}, tetto {money(cap, r['currency'])}".strip(), resets
    return False, "", 0


def steady(prev, new):
    """Dentro una finestra l'uso non scende: una lettura piu' bassa della precedente e' vecchia (uno
    snapshot di claude -p, o un header di rate limit) e non vale come reset. Si accetta solo se e'
    di una finestra dopo (reset piu' tardi di oltre RESET_SLACK) o se il reset precedente e' passato;
    senza nessuno dei due reset non si sa, e si accetta. Il 2026-10-30 alle 13:46 il continue e'
    partito su un 90% vecchio (reset 13:50, prima 92%, vero 94%).
    Ritorna le finestre da usare e, per il log, quelle tenute."""
    old = {w[0]: w for w in prev}
    out, kept = [], []
    for label, pct, reset in new:
        p = old.get(label)
        if p and pct < p[1] and (reset or p[2]):
            later = reset and p[2] and reset > p[2] + RESET_SLACK
            over = p[2] and now() >= p[2]
            if not (later or over):
                out.append(list(p))
                kept.append(f"{label} {pct}% < {p[1]}%")
                continue
        out.append([label, pct, reset])
    return out, ", ".join(kept)


def interval(name, pc, st):
    """Secondi fra due poll. Claude a meno di near punti dalla soglia (la pausa, o il blocco se
    la pausa e' spenta) e non ancora bloccato: near_interval. A 1%/min, 120s piu' un /usage in
    timeout arrivavano alla soglia gia' 4-5 punti oltre (2026-10-18, pausa a 93% scattata a 96%);
    45s pero' sull'API danno 429 dopo ~17 minuti (2026-10-24), 300s mai: default 60.
    Bloccato si torna all'intervallo normale: si aspetta solo il reset. near 0: mai veloce.
    In pausa dopo un 429 anche: claude -p legge la stessa /api/oauth/usage con lo stesso token, e
    il poll veloce teneva il limite esaurito (2026-10-24, 22:00-23:11: 71 poll, 59 col 429)."""
    if name != "claude" or st.get("blocked") == 1 or not pc.get("near") or to_int(st.get("api_backoff")) > now():
        return pc["interval"]
    skip = re.compile(pc["skip"], re.I) if pc.get("skip") else None
    top = max((w[1] for w in st.get("windows") or [] if not (skip and skip.search(w[0]))), default=0)
    near = top >= (pc.get("pause") or pc["limit"]) - pc["near"]
    return min(pc["interval"], pc["near_interval"]) if near else pc["interval"]


def next_poll(name, pc, st):
    """Epoch del prossimo poll: interval dopo l'ultimo, o prima se qualcuno l'ha chiesto con poll_at
    (il ping che apre una finestra, il ritentativo con la rete giu'). Lo azzera il poll che parte."""
    due = to_int(st.get("poll_epoch")) + interval(name, pc, st)
    at = to_int(st.get("poll_at"))
    return min(due, at) if at else due


def poll(name, force=False):
    """Un poll del provider. Spento: niente. Fresco e non forzato: niente."""
    cfg = load_config()
    pc = cfg[name]
    if not pc["enabled"]:
        return
    try:
        with provider_lock(name, wait=0):
            action = _poll(name, pc, force)
    except Busy:
        log(name, "poll gia' in corso, salto")
        return
    # Fuori dal lock: claude -p puo' metterci piu' dei 120s dopo i quali il lock vale come morto.
    # La transizione e' gia' nello state, quindi la manda solo chi l'ha registrata.
    if action and not deliver(pc, *action) and action[0] == "ripresa":
        # il registro era gia' svuotato: senza rimetterlo, --resume non saprebbe a chi mandarlo
        update_state(name, paused_sessions=action[1])
        log(name, "RIPRESA non inviata: le chat restano nel registro, rimandala con --resume")


def provider_lock(name, wait):
    # poll e sblocco dello stesso provider uno alla volta: due scritture dello
    # stesso file si perderebbero, e con loro il valore d'altri salvato
    return dir_lock(os.path.join(DIR, f"usage-guard.{name}.lock"), stale=CODEX_TIMEOUT + 30, wait=wait)


def _poll(name, pc, force):
    st = load_state().get(name, {})
    t = now()
    if not force and t < next_poll(name, pc, st):
        return
    errs = config_errors(pc)
    # Il poll si annuncia subito: widget e loop non ne lanciano un altro
    update_state(name, poll_epoch=t, poll_at=0, limit=pc["limit"], interval=pc["interval"])
    if errs:
        update_state(name, err="configurazione: " + "; ".join(errs))
        log(name, "ERRORE configurazione: " + "; ".join(errs))
        return
    tgts, status = targets(name, pc), {}
    for tg in tgts:
        try:
            status[tg.label] = tg.status()
        except (OSError, ValueError, tomllib.TOMLDecodeError) as e:
            status[tg.label] = f"illeggibile ({e})"
    blocked = any(s == "ours" for s in status.values())
    skipped = [f"{k}: {v}" for k, v in status.items() if v.startswith("illeggibile")]

    try:
        r = READERS[name](pc, blocked)
    except PollError as e:
        net = isinstance(e, NetDown)
        if not (net and st.get("err") == str(e)):  # rete giu' a lungo: una riga, non una ogni NET_RETRY s
            log(name, f"ERRORE poll: {e}" + (f", riprovo ogni {NET_RETRY}s" if net else ""))
        fields = {"err": str(e), "blocked": int(blocked)}
        if net:
            fields["poll_at"] = now() + NET_RETRY
        resets = to_int(st.get("resets"))
        if blocked and st.get("manual"):
            pass  # a mano: niente sblocco al reset, e niente avviso sul reset sconosciuto
        elif blocked and resets and t >= resets:
            ok = _unblock(name, pc, f"reset passato ({fmt_epoch(resets)}) con poll illeggibile, il prossimo poll riverifica")
            fields["blocked"] = 0 if ok else 1
        elif blocked and not resets:
            log(name, "bloccato, poll illeggibile e reset sconosciuto: sblocca con --unblock")
        update_state(name, **fields)
        return

    if name == "claude":
        r["windows"], kept = steady(st.get("windows") or [], r["windows"])
        if kept:
            r["note"] = "; ".join(n for n in (r.get("note"), "lettura vecchia, tenuta la precedente: " + kept) if n)
    if r.get("note"):
        log(name, f"nota: {r['note']}")
    hit, reason, resets = decide(name, pc, r)
    summary = " ".join(f"{w[0]}={w[1]}%" for w in r["windows"])
    summary += (f" credits={r['credits']}" if r.get("credits") else "") + (f" {r['mode']}" if r.get("mode") else "")
    fields = {k: r.get(k, "") for k in ("windows", "credits", "mode", "note", "retrieved")}
    fields.update(err=r.get("err", ""), last=f"{stamp()} {summary}", skipped="; ".join(skipped))
    if "used_cents" in r:
        fields["used_cents"] = r["used_cents"]
    if skipped:
        log(name, "file illeggibili, non li tocco: " + "; ".join(skipped))
    if name == "claude" and blocked and st.get("blocked") == 1:
        rise = bypass_rise(st, r)
        if rise:
            # bloccato da un poll all'altro, e intanto qualcuno ha usato il modello: il blocco non lo copre
            fields["bypass"] = f"{stamp()[11:16]} {rise}"
            log(name, f"ATTENZIONE: {rise} durante il blocco. Un client non passa da settings.json "
                      "(sessioni Agent SDK, claude.ai, app desktop): fermalo a mano")

    just_locked = False
    if hit and pc["block"]:
        done = []
        # libera o d'altri: il blocco vince, il valore d'altri torna allo sblocco
        for tg in (tg for tg in tgts if status[tg.label] == "free" or status[tg.label].startswith("custom")):
            try:
                tg.set()
                done.append(tg.label + (f" al posto di {status[tg.label][8:-1]}, che torna allo sblocco"
                                        if status[tg.label].startswith("custom") else ""))
            except (OSError, ValueError, PollError) as e:
                fields["err"] = f"blocco su {tg.label} fallito: {e}"
                log(name, f"ERRORE: blocco su {tg.label} ({tg.path}) fallito, NON attivo: {e}")
        if blocked or done:
            if blocked:
                resets = max(resets, to_int(st.get("resets")))
            fields.update(blocked=1, reason=reason, resets=resets,
                          since=(st.get("since") or stamp()) if blocked else stamp())
            if blocked:
                log(name, f"{summary}, bloccato ({reason})")
            else:
                just_locked = True
                log(name, f"BLOCCO su {', '.join(done)}: {reason} (reset {fmt_epoch(resets)}){restart_hint(name)}")
        else:
            fields["blocked"] = 0
            log(name, f"{summary}, al limite ({reason}) ma nessun file da bloccare")
    elif blocked and st.get("manual"):
        fields["blocked"] = 1  # il blocco a mano lo toglie solo chi l'ha messo
        log(name, f"{summary}, bloccato a mano: resta finche' non sblocchi")
    elif blocked:
        why = "blocco disattivato in configurazione" if hit else "sotto i limiti"
        fields["blocked"] = 0 if _unblock(name, pc, f"{why}, {summary}") else 1
    else:
        fields["blocked"] = 0
        log(name, f"{summary}, al limite ({reason}), blocco spento" if hit else summary)
    action = None
    if name == "claude":
        more, action = pause_step(pc, r, st, fields.get("blocked") == 1, just_locked)
        fields.update(more)
    update_state(name, **fields)
    return action


def restart_hint(name):
    return {"codex": ". Le conversazioni gia' aperte restano attive finche' non le riapri",
            "copilot": ". Il CLI copilot si ferma al prossimo avvio"}.get(name, "")


def block(name, pc=None):
    """Blocco a mano, sotto i limiti compreso: il poll non lo toglie, resta fino a --unblock o
    Sblocca. Per Claude le chat al lavoro si registrano: allo sblocco ricevono il continue.
    Ritorna True se il blocco e' attivo su tutti i file."""
    pc = pc or load_config()[name]
    try:
        with provider_lock(name, wait=CODEX_TIMEOUT + 30):
            ok, done = True, []
            for tg in targets(name, pc):
                try:
                    status = tg.status()
                    if status == "free" or status.startswith("custom"):
                        tg.set()
                    done.append(tg.label)
                except (OSError, ValueError, PollError, tomllib.TOMLDecodeError) as e:
                    ok = False
                    log(name, f"ERRORE: blocco a mano su {tg.label} ({tg.path}) fallito, NON attivo: {e}")
            if not done:
                return False
            st = load_state().get(name, {})
            fields = {"blocked": 1, "manual": 1, "reason": "a mano", "resets": 0,
                      "since": st.get("since") or stamp()}
            if name == "claude" and pc["resume"]:
                working = auto_targets(pc)
                log(name, f"BLOCCO a mano: per il continue registro {ids(working)}")
                fields.update(paused_sessions=merge(st.get("paused_sessions") or [], working), lock_epoch=now(),
                              pause_reason=st.get("pause_reason") or "blocco a mano")
            update_state(name, **fields)
            log(name, f"BLOCCO a mano su {', '.join(done)}: resta finche' non sblocchi{restart_hint(name)}")
            return ok
    except Busy:
        log(name, "ERRORE: blocco a mano non riuscito, un poll occupa il provider da troppo: riprova")
        return False


def bypass_rise(st, r):
    """Cosa e' salito dall'ultimo poll, col blocco gia' attivo: la spesa extra, o una finestra con lo
    stesso reset. Il 2026-11-01 la spesa e' passata da $0 a $1.52 con settings.json bloccato."""
    out = []
    prev = st.get("used_cents")
    if isinstance(prev, int) and to_int(r.get("used_cents")) > prev:
        cur = r.get("currency") or "USD"
        out.append(f"spesa extra da {money(prev, cur)} a {money(to_int(r['used_cents']), cur)}")
    old = {w[0]: w for w in st.get("windows") or []}
    for label, pct, reset in r["windows"]:
        p = old.get(label)
        if p and pct > p[1] and reset and p[2] and abs(reset - p[2]) <= RESET_SLACK:
            out.append(f"{label} da {p[1]}% a {pct}%")
    return "; ".join(out)


_seen, _enforce_err = {}, {}  # per file: mtime visto col blocco a posto, ultimo errore loggato


def enforce_block(name, pc, st):
    """Mentre il provider e' bloccato rimette il blocco se qualcuno l'ha tolto o cambiato, e la sola
    lettura se e' attiva e qualcuno l'ha levata. Dal widget e dal loop ogni ENFORCE_EVERY s: il file
    si legge solo quando il suo mtime cambia. Il valore trovato diventa quello che torna allo sblocco
    (l'ultima intenzione di chi l'ha scritto: il proxy che rimette il suo URL, per esempio)."""
    if st.get("blocked") != 1 or not pc.get("enabled") or not pc.get("enforce", True):
        return
    for tg in targets(name, pc):
        try:
            mtime = os.stat(tg.path).st_mtime_ns
        except FileNotFoundError:
            mtime = None
        if mtime is not None and _seen.get(tg.ident) == mtime and (not tg.readonly or tg.locked()):
            continue
        try:
            with provider_lock(name, wait=0):
                status = tg.status()
                if status != "ours":
                    found = "chiave tolta" if status == "free" else status[8:-1]
                    tg.set()
                    log(name, f"BLOCCO rimesso su {tg.label}: qualcuno l'aveva cambiato ({found}), "
                              "allo sblocco torna quello")
                elif tg.readonly and not tg.locked():
                    tg.lock()
                    log(name, f"BLOCCO: {tg.label} di nuovo in sola lettura, qualcuno l'aveva levata")
                _seen[tg.ident] = os.stat(tg.path).st_mtime_ns
                _enforce_err.pop(tg.ident, None)
        except Busy:
            return  # un poll o uno sblocco in corso sullo stesso provider: ci pensano loro
        except (OSError, ValueError, PollError, tomllib.TOMLDecodeError) as e:
            # un file a meta' scrittura di altri si legge male per un attimo: si riprova, il log una volta
            if _enforce_err.get(tg.ident) != str(e):
                _enforce_err[tg.ident] = str(e)
                log(name, f"ERRORE: blocco su {tg.label} non verificato ({tg.path}): {e}")


def unblock(name, pc=None, why="manuale"):
    """Toglie i blocchi nostri del provider, aspettando un poll in corso. Ritorna
    True se non ne resta nessuno."""
    try:
        with provider_lock(name, wait=CODEX_TIMEOUT + 30):
            return _unblock(name, pc or load_config()[name], why)
    except Busy:
        log(name, "ERRORE: sblocco non riuscito, un poll occupa il provider da troppo: riprova")
        return False


def _unblock(name, pc, why):
    ok, restored = True, []
    for tg in targets(name, pc):
        try:
            if tg.status() == "ours":
                orig = tg.recall()
                tg.unset()
                if orig is not None:
                    restored.append(f"{tg.label} torna a {orig['value']}")
        except (OSError, ValueError, PollError, tomllib.TOMLDecodeError) as e:
            ok = False
            log(name, f"ERRORE: sblocco su {tg.label} ({tg.path}) fallito, blocco ANCORA attivo: {e}")
    if ok:
        update_state(name, blocked=0, reason="", resets=0, since="", manual=0, bypass="")
        hint = {"claude": "Le sessioni aperte ripartono da sole",
                "codex": "Riapri le conversazioni rimaste aperte",
                "copilot": "Riavvia il CLI copilot se era aperto"}[name]
        log(name, f"SBLOCCO: {why}{''.join('; ' + r for r in restored)}. {hint}")
    return ok


# --- utenze (multi-account) -------------------------------------------------------
# Ogni utenza aggiuntiva vive in usage-guard-accounts/<nome>.json con la stessa forma di
# .credentials.json (claudeAiOauth: accessToken, refreshToken, expiresAt, refreshTokenExpiresAt,
# scopes, subscriptionType, organizationUuid). Il guard le tiene vive con un refresh ogni
# REFRESH_INTERVAL e ne legge l'uso come per l'utenza principale. L'utenza attiva (quella che
# Claude Code usa) e' sempre quella in .credentials.json: "switch" significa scrivere i token
# dell'utenza scelta li' dentro e mettere quelli di prima nell'account file.


def account_path(name):
    return os.path.join(ACCOUNTS_DIR, f"{name}.json")


_acct_cache = {}  # nome -> (mtime_ns, info): il widget chiede la lista a ogni disegno, il file cambia di rado


def list_accounts():
    """Le utenze aggiuntive configurate, {nome: {subscriptionType, organizationUuid, expiresAt, ...}}.
    Ogni file si rilegge solo se e' cambiato."""
    out = {}
    try:
        for f in os.listdir(ACCOUNTS_DIR):
            if not f.endswith(".json"):
                continue
            name = f[:-5]
            path = os.path.join(ACCOUNTS_DIR, f)
            try:
                mtime = os.stat(path).st_mtime_ns
            except OSError:
                continue
            hit = _acct_cache.get(name)
            if hit and hit[0] == mtime:
                out[name] = dict(hit[1])
                continue
            try:
                data = json.loads(read_text(path))
                o = data.get("claudeAiOauth") or {}
                out[name] = {
                    "subscriptionType": o.get("subscriptionType") or "?",
                    "organizationUuid": data.get("organizationUuid") or "",
                    "expiresAt": to_int(o.get("expiresAt")),
                    "refreshTokenExpiresAt": to_int(o.get("refreshTokenExpiresAt")),
                    "scopes": o.get("scopes") or [],
                    "hasToken": bool(o.get("accessToken")),
                    "hasRefresh": bool(o.get("refreshToken")),
                    "visible": data.get("visible", True),  # nel widget: riga visibile o nascosta
                }
                _acct_cache[name] = (mtime, dict(out[name]))
            except (OSError, ValueError):
                out[name] = {"err": "file illeggibile"}
    except FileNotFoundError:
        pass
    for gone in set(_acct_cache) - set(out):
        _acct_cache.pop(gone, None)
    return out


def save_account(name):
    """Copia l'utenza corrente di Claude Code (.credentials.json) con il nome dato. La si chiama
    dopo aver fatto claude /login sull'account da salvare, prima di tornare al proprio account."""
    try:
        cred = json.loads(read_text(CREDENTIALS))
    except (FileNotFoundError, ValueError) as e:
        raise PollError(f"credenziali di Claude Code non leggibili: {e}")
    o = cred.get("claudeAiOauth") or {}
    if not o.get("accessToken") or not o.get("refreshToken"):
        raise PollError("credenziali di Claude Code senza token: fai claude /login prima")
    os.makedirs(ACCOUNTS_DIR, exist_ok=True)
    write_atomic(account_path(name), json.dumps(cred, indent=2) + "\n")
    sub = o.get("subscriptionType") or "?"
    org = cred.get("organizationUuid") or ""
    log("account", f"salvata utenza '{name}' ({sub}, org {org[:8]}...) da {CREDENTIALS}")
    return sub, org


def remove_account(name):
    path = account_path(name)
    if not os.path.isfile(path):
        raise PollError(f"utenza '{name}' non trovata")
    os.remove(path)
    log("account", f"rimossa utenza '{name}'")


def set_account_visible(name, visible):
    """Accende o spegne la riga dell'utenza nel widget, senza toccare i token."""
    path = account_path(name)
    try:
        data = json.loads(read_text(path))
    except (FileNotFoundError, ValueError) as e:
        raise PollError(f"utenza '{name}' non leggibile: {e}")
    data["visible"] = bool(visible)
    write_atomic(path, json.dumps(data, indent=2) + "\n")


def load_account_cred(name):
    """I token dell'utenza, letti dal suo file. PollError se mancano o sono scaduti."""
    path = account_path(name)
    try:
        cred = json.loads(read_text(path))
    except FileNotFoundError:
        raise PollError(f"utenza '{name}' non trovata")
    except (OSError, ValueError) as e:
        raise PollError(f"utenza '{name}' illeggibile: {e}")
    o = cred.get("claudeAiOauth") or {}
    if not o.get("accessToken"):
        raise PollError(f"utenza '{name}' senza access token")
    return cred, o


def refresh_account(name):
    """Un refresh dell'utenza: chiama il token endpoint, scrive i nuovi token nel file dell'utenza.
    Non tocca mai .credentials.json: quello lo fa solo switch. Ritorna il nuovo expiresAt (ms)."""
    cred, o = load_account_cred(name)
    if not o.get("refreshToken"):
        raise LoginNeeded(f"utenza '{name}' senza refresh token")
    rt_exp = to_int(o.get("refreshTokenExpiresAt")) // 1000
    if rt_exp and rt_exp <= now():
        raise LoginNeeded(f"utenza '{name}': refresh token scaduto ({fmt_epoch(rt_exp)})")
    data = json.dumps({
        "grant_type": "refresh_token",
        "refresh_token": o["refreshToken"],
        "client_id": CLIENT_ID,
        "scope": " ".join(o.get("scopes") or []),
    }).encode()
    req = urllib.request.Request(TOKEN_URL, data=data, headers={
        "Content-Type": "application/json", "User-Agent": f"usage-guard/{__version__}"})
    try:
        with urllib.request.urlopen(req, timeout=30, context=tls_context()) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code in (400, 401):
            # invalid_grant: il refresh token e' stato ruotato da altri (Claude Code loggato su questa
            # utenza) o revocato. Riprovare non serve: serve un nuovo --save-account
            raise LoginNeeded(f"refresh di '{name}': HTTP {e.code}, token non piu' valido")
        raise PollError(f"refresh di '{name}': HTTP {e.code}")
    except Exception as e:  # noqa: BLE001  rete, TLS, risposta non JSON: mai fuori come eccezione grezza
        raise PollError(f"refresh di '{name}': {type(e).__name__}: {getattr(e, 'reason', e)}")
    if not isinstance(body, dict):
        raise PollError(f"refresh di '{name}': risposta senza oggetto JSON")
    for key in ("access_token", "refresh_token"):
        if key not in body:
            raise PollError(f"refresh di '{name}': la risposta non ha '{key}'")
    o["accessToken"] = body["access_token"]
    o["refreshToken"] = body["refresh_token"]
    o["expiresAt"] = int(time.time() + body["expires_in"]) * 1000
    rt_seconds = body.get("refresh_token_expires_in") or 12 * 86400
    o["refreshTokenExpiresAt"] = int(time.time() + rt_seconds) * 1000
    cred["claudeAiOauth"] = o
    if body.get("organization"):
        cred["organizationUuid"] = body["organization"].get("uuid") or cred.get("organizationUuid") or ""
    write_atomic(account_path(name), json.dumps(cred, indent=2) + "\n")
    log("account", f"refreshata utenza '{name}', accessToken scade fra {body['expires_in'] // 3600} h")
    return o["expiresAt"]


def switch_account(name):
    """Mette l'utenza scelta in .credentials.json e quella di prima nel suo file (se ne ha uno).
    Le sessioni di Claude Code aperte prenderanno il nuovo token alla prossima chiamata API."""
    new_cred, new_o = load_account_cred(name)
    # Chi c'era prima: lo si salva, se ha un nome registrato
    try:
        old_cred = json.loads(read_text(CREDENTIALS))
        old_org = old_cred.get("organizationUuid") or ""
    except (FileNotFoundError, ValueError):
        old_cred, old_org = None, ""
    # Cerca l'utenza attuale fra quelle salvate, per org
    old_name = None
    if old_cred and old_org:
        for n, info in list_accounts().items():
            if info.get("organizationUuid") == old_org and n != name:
                old_name = n
                break
    if old_cred and not old_name and (old_cred.get("claudeAiOauth") or {}).get("refreshToken"):
        # l'utenza attiva non era mai stata salvata (di solito la principale): senza questo, lo switch
        # ne butterebbe via i token e servirebbe un nuovo login per tornarci
        old_name = "principale"
        n = 2
        while os.path.isfile(account_path(old_name)):
            old_name, n = f"principale-{n}", n + 1
    if old_cred and old_name:
        os.makedirs(ACCOUNTS_DIR, exist_ok=True)
        write_atomic(account_path(old_name), json.dumps(old_cred, indent=2) + "\n")
        log("account", f"utenza attiva '{old_name}' (org {old_org[:8]}...) salvata nel suo file")
    write_atomic(CREDENTIALS, json.dumps(new_cred, indent=2) + "\n")
    new_org = new_cred.get("organizationUuid") or ""
    log("account", f"switch a '{name}' (org {new_org[:8]}...): scritto in {CREDENTIALS}")
    return new_org


def read_account_usage(name):
    """L'uso di un'utenza aggiuntiva: stessa logica di read_claude_api ma col token dell'utenza."""
    _cred, o = load_account_cred(name)
    if to_int(o.get("expiresAt")) // 1000 <= now():
        raise PollError(f"utenza '{name}': token scaduto, il prossimo refresh lo rinnova")
    req = urllib.request.Request(USAGE_URL, headers={
        "Authorization": f"Bearer {o['accessToken']}", "anthropic-beta": OAUTH_BETA,
        "Accept": "application/json", "User-Agent": f"usage-guard/{__version__}"})
    try:
        with urllib.request.urlopen(req, timeout=API_TIMEOUT, context=tls_context()) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 429:
            raise RateLimited(f"utenza '{name}': troppe richieste (429)")
        raise PollError({401: f"utenza '{name}': token revocato (401)",
                         403: f"utenza '{name}': senza permesso (403)"}.get(e.code, f"utenza '{name}': HTTP {e.code}"))
    except Exception as e:  # noqa: BLE001  rete, TLS, pagina non JSON (es. Cloudflare): un PollError e basta
        raise PollError(f"utenza '{name}' non letta: {type(e).__name__}: {getattr(e, 'reason', e)}")
    if not isinstance(body, dict):
        raise PollError(f"utenza '{name}': risposta senza oggetto JSON")
    return usage_from_body(body)


def active_org():
    """L'org dell'utenza con cui Claude Code e' loggato adesso, o ""."""
    try:
        return json.loads(read_text(CREDENTIALS)).get("organizationUuid") or ""
    except (OSError, ValueError):
        return ""


def account_cycle(interval_s=None, force=False):
    """Refresh e poll delle utenze aggiuntive, ognuna al suo ritmo: lo si puo' chiamare spesso, fa
    rete solo quando serve. Gira in un thread del widget o nel loop, mai nel thread di Tk: una
    chiamata puo' durare 15-30 s (il 2026-11-12/16 il widget la faceva a ogni tick, si bloccava
    e prendeva 24 mila 429).
    - l'utenza attiva in Claude Code si salta: il suo token lo ruota Claude Code, un refresh da qui
      lo farebbe morire a uno dei due; la riga Claude del widget e' gia' la sua
    - refresh HTTP 400/401: login da rifare, lo si scrive una volta e ci si ferma finche' il file
      dell'utenza non cambia (un nuovo Salva)
    - 429: pausa di 5 minuti per quell'utenza
    - un errore si scrive nel log solo quando cambia"""
    if interval_s is None:
        interval_s = max(60, to_int(load_config()["claude"].get("interval")) or 300)
    try:
        with dir_lock(os.path.join(DIR, "usage-guard.accounts.lock"), stale=120, wait=0):
            _account_cycle(interval_s, force)
    except Busy:
        return  # widget e loop insieme: uno alla volta


def _account_cycle(interval_s, force):
    active = active_org()
    st_all = load_state().get("accounts") or {}
    for name, info in list_accounts().items():
        st = st_all.get(name) or {}
        try:
            mtime = os.stat(account_path(name)).st_mtime_ns
        except OSError:
            continue
        if info.get("organizationUuid") and info["organizationUuid"] == active:
            if not st.get("active"):
                update_state("accounts", **{name: {"active": True, "err": "", "dead": 0}})
            continue
        if st.get("dead") and st.get("dead") == mtime:
            continue  # login da rifare, file invariato: niente rete
        fields = {"active": False}
        if st.get("dead") and st.get("dead") != mtime:
            fields.update(dead=0, err="")  # risalvata: si riparte
            log("account", f"utenza '{name}' salvata di nuovo, riprendo refresh e poll")
        t = now()
        # refresh: se il token scade entro REFRESH_INTERVAL; dopo un errore di rete, fra 10 minuti
        exp = info.get("expiresAt", 0) // 1000
        if info.get("hasRefresh") and (not exp or exp - t < REFRESH_INTERVAL) and t >= to_int(st.get("refresh_retry")):
            try:
                refresh_account(name)
                mtime = os.stat(account_path(name)).st_mtime_ns
                fields["refresh_retry"] = 0
            except LoginNeeded as e:
                fields.update(dead=mtime, err=f"login da rifare: {e}", windows=[])
                log("account", f"ERRORE '{name}': {e}. Fermo refresh e poll: rifai claude /login e Salva")
                update_state("accounts", **{name: {**st, **fields}})
                continue
            except PollError as e:
                fields["refresh_retry"] = t + 600
                if str(e) != st.get("err"):
                    log("account", f"ERRORE refresh di '{name}': {e} (riprovo fra 10 minuti)")
                fields["err"] = str(e)
        # poll: ogni interval_s, salvo pausa dopo un 429
        due = force or t - to_int(st.get("poll_epoch")) >= interval_s
        if due and t >= to_int(st.get("backoff")):
            try:
                r = read_account_usage(name)
                fields.update(windows=r["windows"], credits=r.get("credits", ""), mode=r["mode"],
                              note=r.get("note", ""), poll_epoch=t, err="", backoff=0,
                              last=f"{stamp()} " + " ".join(f"{w[0]}={w[1]}%" for w in r["windows"])
                              + (f" credits={r['credits']}" if r.get("credits") else ""))
            except RateLimited as e:
                fields.update(backoff=t + 300, poll_epoch=t, err=str(e))
                if str(e) != st.get("err"):
                    log("account", f"ERRORE poll '{name}': {e}, pausa 5 minuti")
            except PollError as e:
                fields.update(poll_epoch=t, err=str(e))
                if str(e) != st.get("err"):
                    log("account", f"ERRORE poll '{name}': {e}")
        update_state("accounts", **{name: {**st, **fields}})


# --- aggiornamenti ---------------------------------------------------------------
def parse_version(tag):
    """'v1.2.3' o '1.2.3' -> (1, 2, 3); None se non e' una versione."""
    m = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", str(tag or "").strip())
    return tuple(int(g) for g in m.groups()) if m else None


def newer(tag):
    v = parse_version(tag)
    return bool(v) and v > parse_version(__version__)


def update_config(cfg=None):
    """La sezione update della config, coi valori fuori range riportati al default."""
    u = dict(DEFAULTS["update"], **((cfg or load_config()).get("update") or {}))
    if u["mode"] not in UPDATE_MODES:
        u["mode"] = DEFAULTS["update"]["mode"]
    if not (isinstance(u["interval_h"], int) and 1 <= u["interval_h"] <= 720):
        u["interval_h"] = DEFAULTS["update"]["interval_h"]
    return u


def installed():
    """Vero se gira la copia installata, l'unica che si aggiorna da sola."""
    return os.path.normcase(os.path.abspath(HERE)) == os.path.normcase(os.path.abspath(INSTALL_DIR))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # il redirect lo si legge, non lo si segue


def latest_tag():
    """Tag dell'ultima release, dal redirect di /releases/latest. Niente API di GitHub: senza token
    concede 60 richieste l'ora per IP, condivise con chi sta dietro lo stesso NAT aziendale."""
    opener = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=tls_context()))
    req = urllib.request.Request(RELEASES + "/latest", method="HEAD",
                                 headers={"User-Agent": f"usage-guard/{__version__}"})
    try:
        with opener.open(req, timeout=UPDATE_TIMEOUT) as resp:
            location = resp.headers.get("Location") or resp.geturl()
    except urllib.error.HTTPError as e:
        if e.code not in (301, 302, 303, 307, 308):
            raise PollError({404: "release non trovate: repo privato o senza release"}.get(e.code, f"HTTP {e.code}"))
        location = e.headers.get("Location") or ""
    except (urllib.error.URLError, OSError) as e:
        raise PollError(f"GitHub non raggiungibile: {getattr(e, 'reason', e)}")
    tag = location.rstrip("/").rsplit("/", 1)[-1]
    if "/releases/tag/" not in location or not parse_version(tag):
        raise PollError("nessuna release pubblicata")
    return tag


def check_update(force=False):
    """Il tag della release se piu' nuovo della versione in esecuzione, altrimenti None. In rete al
    massimo ogni interval_h ore (force: subito); fra un controllo e l'altro vale l'ultimo letto.
    In state, sezione update: checked, latest, err."""
    u = update_config()
    st = load_state().get("update", {})
    if not force and (u["mode"] == "off" or now() - to_int(st.get("checked")) < u["interval_h"] * 3600):
        return st.get("latest") if u["mode"] != "off" and newer(st.get("latest")) else None
    try:
        tag = latest_tag()
    except PollError as e:
        update_state("update", checked=now(), err=str(e))
        log("update", f"ERRORE controllo: {e}")
        return None
    update_state("update", checked=now(), latest=tag, err="")
    if not newer(tag):
        return None
    if st.get("latest") != tag:
        log("update", f"disponibile {tag}, in uso v{__version__}")
    return tag


def update_busy():
    """Il motivo per non aggiornare adesso, o "": un aggiornamento riavvia il widget."""
    st = load_state()
    if any(st.get(n, {}).get("blocked") == 1 for n in PROVIDERS):
        return "blocco in corso"
    if st.get("claude", {}).get("pause_reason"):
        return "pausa in corso"
    return ""


def fetch(url):
    """Un asset della release (GitHub rimanda al suo storage: il redirect qui si segue)."""
    req = urllib.request.Request(url, headers={"User-Agent": f"usage-guard/{__version__}"})
    try:
        with urllib.request.urlopen(req, timeout=UPDATE_TIMEOUT, context=tls_context()) as resp:
            return resp.read()
    except urllib.error.HTTPError as e:
        raise PollError(f"download di {url.rsplit('/', 1)[-1]}: HTTP {e.code}")
    except (urllib.error.URLError, OSError) as e:
        raise PollError(f"download di {url.rsplit('/', 1)[-1]}: {getattr(e, 'reason', e)}")


def unpack(data, tag):
    """I file di PAYLOAD dallo zip, in memoria. Rifiuta uno zip con file in piu' o in meno (cosi'
    nessun percorso arriva al disco) e uno usage_guard.py che non dichiara la versione del tag."""
    try:
        z = zipfile.ZipFile(BytesIO(data))
        names = sorted(n for n in z.namelist() if not n.endswith("/"))
        if names != sorted(PAYLOAD):
            raise PollError(f"zip di {tag} con file inattesi: {', '.join(names)}")
        files = {n: z.read(n) for n in PAYLOAD}
    except (zipfile.BadZipFile, OSError) as e:
        raise PollError(f"zip di {tag} illeggibile: {e}")
    m = re.search(rb'^__version__ = "([^"]+)"', files["usage_guard.py"], re.M)
    declared = m.group(1).decode("ascii", "replace") if m else "nessuna"
    if "v" + declared != tag:
        raise PollError(f"lo zip di {tag} dichiara la versione {declared}")
    return files


def install_release(tag, target=INSTALL_DIR):
    """Scarica lo zip di tag, lo verifica (sha256, contenuto, versione) e lo scrive in target; i file
    di prima restano in target/previous. Una cartella con .git e' di sviluppo e non si tocca."""
    if os.path.exists(os.path.join(target, ".git")):
        raise PollError(f"{target} e' una copia di sviluppo (ha .git): non la aggiorno")
    data = fetch(f"{RELEASES}/download/{tag}/{ASSET}")
    want = (fetch(f"{RELEASES}/download/{tag}/{ASSET}.sha256").decode("ascii", "replace").split() or [""])[0].lower()
    got = hashlib.sha256(data).hexdigest()
    if got != want:
        raise PollError(f"sha256 dello zip di {tag} non combacia: {got[:12]}..., atteso {want[:12]}...")
    files = unpack(data, tag)
    prev = os.path.join(target, "previous")
    os.makedirs(prev, exist_ok=True)
    for name in PAYLOAD:
        if os.path.isfile(os.path.join(target, name)):
            shutil.copy2(os.path.join(target, name), os.path.join(prev, name))
    for name, body in files.items():
        tmp = os.path.join(target, name + ".usage-guard.tmp")
        with open(tmp, "wb") as f:
            f.write(body)
        for _ in range(20):  # come write_atomic: un lettore col file aperto blocca il rename
            try:
                os.replace(tmp, os.path.join(target, name))
                break
            except PermissionError:
                time.sleep(0.05)
        else:
            os.replace(tmp, os.path.join(target, name))
    log("update", f"installata {tag} in {target}, la versione di prima in {prev}")


# --- modi ----------------------------------------------------------------------
def launch_widget(after=None):
    """Il widget di questa copia. after: il pid di un widget che sta uscendo (riavvio dopo un
    aggiornamento), che il nuovo aspetta prima di prendere il mutex dell'istanza unica."""
    widget = os.path.join(HERE, "claude-usage-widget.pyw")
    if not os.path.isfile(widget):
        raise SystemExit(f"Errore: widget non trovato: {widget}")
    io = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if IS_WIN:
        pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
        cmd = [pyw, widget] + (["--after", str(after)] if after else [])
        # Staccato dalla console e dal job del terminale: sopravvive alla sua chiusura
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        try:
            subprocess.Popen(cmd, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **io)
        except OSError:
            subprocess.Popen(cmd, creationflags=flags, **io)
    else:
        # macOS/Linux: pythonw non esiste, si usa python con start_new_session
        cmd = [sys.executable, widget] + (["--after", str(after)] if after else [])
        subprocess.Popen(cmd, start_new_session=True, **io)
    if not after:
        print("Widget avviato: menu e Impostazioni col tasto destro. Se era gia' aperto resta quello.")


def show_status(only):
    cfg, st = load_config(), load_state()
    for name in only:
        pc, s = cfg[name], st.get(name, {})
        if not pc["enabled"]:
            print(f"{NAMES[name]}: spento")
            continue
        print(f"{NAMES[name]}: {('BLOCCATO a mano' if s.get('manual') else 'BLOCCATO') if s.get('blocked') == 1 else 'libero'}")
        if s.get("blocked") == 1:
            print(f"  motivo:      {s.get('reason') or 'sconosciuto'}")
            print(f"  dal:         {s.get('since') or 'sconosciuto'}")
            print(f"  reset:       {fmt_epoch(to_int(s.get('resets')))}")
            for tg in targets(name, pc):
                orig = tg.recall()
                if orig is not None:
                    print(f"  {tg.label + ':':12} allo sblocco torna a {orig['value']}")
        print(f"  ultimo poll: {s.get('last') or 'nessuno'}")
        for key in ("err", "note", "skipped"):
            if s.get(key):
                print(f"  {key + ':':12} {s[key]}")
        for label, pct, reset in s.get("windows") or []:
            if reset > now():
                print(f"  {label + ':':12} {pct}%, nuova finestra alle {time.strftime('%d/%m %H:%M', time.localtime(reset))}, fra {fmt_left(reset - now())}")
        extra = f", tetto extra {money(round(pc['extra_limit'] * 100), pc['currency'])}" if name == "claude" else ""
        print(f"  limiti:      {pc['limit']}%{extra}, blocco {'attivo' if pc['block'] else 'spento'}, poll ogni {pc['interval']}s")


def ask(prompt, default, check):
    while True:
        try:
            raw = input(f"{prompt} [{default}]: ").strip() or str(default)
        except EOFError:
            raise SystemExit("input interrotto, configurazione non salvata")
        try:
            value = check(raw)
            if value is not None:
                return value
        except ValueError:
            pass
        print("  valore non valido")


def yes(raw):
    return {"s": True, "si": True, "y": True, "1": True, "n": False, "no": False, "0": False}.get(raw.lower())


def configure():
    cfg = load_config()
    for name in PROVIDERS:
        pc = cfg[name]
        print(f"\n{NAMES[name]}")
        was = pc["enabled"]
        pc["enabled"] = ask("  attivo (s/n)", "s" if pc["enabled"] else "n", yes)
        if not pc["enabled"]:
            if was:
                unblock(name, pc, "provider spento")
            continue
        pc["block"] = ask("  blocca al limite (s/n)", "s" if pc["block"] else "n", yes)
        pc["limit"] = ask("  limite % delle finestre", pc["limit"], lambda v: int(v) if 1 <= int(v) <= 100 else None)
        if name == "claude":
            spent = load_state().get("claude", {}).get("credits")
            print(f"  questo mese: {spent} di extra usage" if spent else "  spesa del mese non ancora letta")
            pc["extra_limit"] = ask("  tetto mensile di extra usage, 0 = nessuna spesa extra", pc["extra_limit"],
                                    lambda v: float(v.replace(",", ".")) if float(v.replace(",", ".")) >= 0 else None)
    cfg["setup_done"] = True
    save_config(cfg)
    print(f"\nSalvato in {CONF}. Vale dal prossimo poll, senza riavviare niente.")


def loop(only):
    log("guard", f"avvio loop: {', '.join(only)}")
    while True:
        trim_log()
        try:
            cfg = load_config()
        except PollError as e:
            log("guard", f"ERRORE {e}")
            time.sleep(60)
            continue
        on = [n for n in only if cfg[n]["enabled"]]
        for name in on:
            poll(name)
        account_cycle()  # fa rete solo per le utenze in scadenza o col poll dovuto
        schedule_tick(cfg)  # i ping delle finestre pianificate, se e' l'ora
        # Si dorme fino al primo provider in scadenza: se il widget fa il poll prima,
        # al risveglio lo state e' fresco e il turno salta
        st, t = load_state(), now()
        due = [next_poll(n, cfg[n], st.get(n, {})) - t for n in on]
        wake = time.time() + min(max(5, min(due, default=60)), 300)
        # fra un poll e l'altro, col blocco attivo, si controlla che nessuno l'abbia tolto
        while time.time() < wake:
            st = load_state()
            for name in on:
                enforce_block(name, cfg[name], st.get(name, {}))
            time.sleep(min(ENFORCE_EVERY, max(0.1, wake - time.time())))


def account_cli(mode, args):
    if mode == "--list-accounts":
        for name, info in sorted(list_accounts().items()):
            exp = info.get("expiresAt", 0) // 1000
            status = ("scaduto" if exp and exp <= now() else
                      f"ok, scade fra {fmt_left(exp - now())}" if exp else "?")
            print(f"  {name}: {info.get('subscriptionType', '?')} org={info.get('organizationUuid', '?')[:8]}... {status}")
        if not list_accounts():
            print("Nessuna utenza salvata. Usa --save-account <nome> dopo un claude /login.")
        return 0
    if not args:
        raise SystemExit(f"{mode} richiede il nome dell'utenza. Esempio: {mode} collega")
    name = args[0]
    if mode == "--save-account":
        sub, org = save_account(name)
        print(f"Salvata '{name}' ({sub}, org {org[:8]}...) in {account_path(name)}")
    elif mode == "--remove-account":
        remove_account(name)
        print(f"Rimossa '{name}'.")
    elif mode == "--switch":
        org = switch_account(name)
        print(f"Switch a '{name}' (org {org[:8]}...): le sessioni aperte cambieranno alla prossima chiamata.")
    elif mode == "--refresh-account":
        exp = refresh_account(name)
        print(f"Refreshata '{name}': accessToken scade alle {fmt_epoch(exp // 1000)}.")
    return 0


def update_cli(mode, args):
    where = "copia installata" if installed() else "copia di sviluppo"
    if mode == "--version":
        print(f"usage-guard v{__version__} ({where}: {HERE})\ninstallazione: {INSTALL_DIR}\n"
              f"aggiornamenti: {update_config()['mode']}")
        return 0
    if mode == "--check-update":
        tag = check_update(force=True)
        err = load_state().get("update", {}).get("err")
        print(f"in uso v{__version__}: " + (f"errore, {err}" if err else f"disponibile {tag}" if tag else "aggiornata"))
        return 1 if err else 0
    # --install [vX.Y.Z]: la release scelta, o l'ultima, nella cartella d'installazione
    tag = args[0] if args else latest_tag()
    if not parse_version(tag):
        raise SystemExit(f"Versione non valida: {tag}. Esempio: v1.0.0")
    tag = "v" + ".".join(map(str, parse_version(tag)))
    install_release(tag)
    print(f"Installata {tag} in {INSTALL_DIR}. Avvio: python \"{os.path.join(INSTALL_DIR, 'usage_guard.py')}\"; "
          "se il widget e' gia' aperto, riavvialo dal suo menu (Chiudi, poi di nuovo).")
    return 0


def main(argv):
    mode = argv[0] if argv else "--widget"
    if mode in ("--pause", "--resume"):  # dopo l'opzione, nomi di sessione e non provider
        os.makedirs(DIR, exist_ok=True)
        return manual(mode == "--pause", argv[1:])
    if mode in ("--version", "--check-update", "--install"):
        os.makedirs(DIR, exist_ok=True)
        return update_cli(mode, argv[1:])
    if mode in ("--save-account", "--remove-account", "--switch", "--list-accounts", "--refresh-account"):
        os.makedirs(DIR, exist_ok=True)
        return account_cli(mode, argv[1:])
    only = [p for p in argv[1:] if p in PROVIDERS] or list(PROVIDERS)
    if any(p not in PROVIDERS for p in argv[1:]):
        raise SystemExit(f"Provider sconosciuto. Validi: {', '.join(PROVIDERS)}")
    os.makedirs(DIR, exist_ok=True)
    if mode == "--widget":
        launch_widget()
    elif mode == "--once":
        trim_log()
        for name in only:
            poll(name, force=True)
        st = load_state()
        return 1 if any(st.get(n, {}).get("err") for n in only if load_config()[n]["enabled"]) else 0
    elif mode == "--loop":
        loop(only)
    elif mode == "--status":
        show_status(only)
    elif mode == "--block":
        cfg = load_config()
        on = [n for n in only if cfg[n]["enabled"]]
        if not on:
            print("Nessun provider attivo da bloccare")
        return 0 if all([block(name, cfg[name]) for name in on]) else 1
    elif mode == "--unblock":
        cfg = load_config()
        for name in only:
            if any(tg.status() == "ours" for tg in targets(name, cfg[name])):
                unblock(name, cfg[name])
            else:
                print(f"{NAMES[name]}: nessun blocco attivo")
    elif mode == "--config":
        configure()
    elif mode in ("--help", "-h"):
        print(__doc__)
    else:
        raise SystemExit(f"Opzione sconosciuta: {mode}. Vedi --help")
    return 0


if __name__ == "__main__":
    # console cp1252: un carattere fuori tabella (la freccia nei risultati di SendMessage) non
    # deve far cadere log() a meta'; nel file di log va comunque in utf-8
    sys.stdout.reconfigure(errors="replace")
    try:
        sys.exit(main(sys.argv[1:]))
    except PollError as e:
        raise SystemExit(f"Errore: {e}")
