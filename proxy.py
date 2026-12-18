#!/usr/bin/env python3
"""Proxy local: junta Muse, OpenCode e provedores HTTP compativeis numa API so, no formato OpenAI.

Qualquer CLI que aceite uma base URL OpenAI pode usar:
  base_url = http://127.0.0.1:8787/v1
O campo model escolhe a ferramenta (ver /v1/models):
  muse-ember-1.1                  -> Muse (padrao)
  antigravity/flash               -> Antigravity (app aberto; ids reais em /v1/models)
  <provedor>/<modelo>             -> provedor HTTP OpenAI-compatible cadastrado
                        (providers.json ou PROXY_PROVIDER_<NOME>_*; ver README)
  opencode/meta/muse-spark-1.3    -> OpenCode, modelo meta/muse-spark-1.3
  opencode                      -> OpenCode no modelo padrao dele

So biblioteca padrao do Python, nada para instalar.
Liga so em 127.0.0.1 por padrao: o proxy nao fica exposto na rede.

Variaveis de ambiente (todas opcionais):
  PORT                  porta local (padrao 8787)
  HOST                  endereco (padrao 127.0.0.1)
  MUSE_BIN              caminho do executavel muse (padrao: PATH ou ~/.local/bin/muse)
  MUSE_PROXY_MODEL      se definido, esse id e repassado ao muse via --model;
                        sem ele, vale o modelo padrao da sua conta no muse
  MUSE_PROXY_PROVIDER   meta (padrao) ou echo (teste, sem gastar cota)
  MUSE_PROXY_KEY        se definido, usa essa chave; senao uma e gerada e
                        salva em ~/.config/cli-proxy/api-key (0600).
                        Exige "Authorization: Bearer <chave>" no chat.
  MUSE_PROXY_TIMEOUT    segundos por chamada (padrao 900)
  MUSE_PROXY_WORKSPACE  pasta de trabalho do muse (padrao: pasta atual)
  MUSE_PROXY_EFFORT     reasoning effort: none|minimal|low|medium|high|xhigh|max|ultra
  OPENCODE_BIN          caminho do executavel opencode (padrao: PATH)
  OPENCODE_AGENT        agente do opencode run (padrao: plan no readonly, build no workspace)
  PROXY_WRITE_MODE      readonly|workspace (padrao workspace): escrita+shell dos backends
                        restritas ao workspace da sessao; readonly = comportamento antigo.
                        Por pedido: headers X-Proxy-Write e X-Proxy-Workspace (ver README)
  PROXY_PROVIDERS_FILE  arquivo de provedores (padrao ~/.config/cli-proxy/providers.json)
  PROXY_PROVIDER_<NOME>_BASE_URL (+ _KEY_ENV / _API_KEY / _TIMEOUT)
                        cadastro de provedor por ambiente; a base nunca vem do pedido
  PROXY_PRICES_URL / _TTL / _FILE
                        catalogo de precos vivo (models.dev, cache 1h) +
                        overrides curados; exposto em /v1/models e /v1/usage
  PROXY_QUOTA_TTL / PROXY_COOLDOWN_S / PROXY_COOLDOWN_FALLBACK
                        cota viva (muse usage / agy usage / opencode stats +
                        OpenCode Go / codex rollout) e cooldown apos 429/quota;
                        fallback so sem modelo explicito (ou =1)
  PROXY_JEV             off|shadow|on (padrao off): roteador Jev (TypeSafe
                        System One) atras do pseudo-modelo auto/router; shadow
                        so registra a decisao, on aplica. Chave via
                        PROXY_JEV_KEY_ENV (padrao TYPESAFE_API_KEY) ou campo
                        na UI (arquivo ~/.config/cli-proxy/typesafe-key, 0600)
  PROXY_JEV_CATALOG_FILE cache externo opcional de metadados de modelo
  PROXY_HISTORY_FILE / _MAX
                        historico persistente JSONL (padrao
                        ~/.config/cli-proxy/history.jsonl, ultimos 1000;
                        PROXY_HISTORY_FORCE=1 forca em testes)
  PROXY_JEV_STICKY_TTL  segundos de cache de rota do Jev (padrao 1800; 0=off)
                        (JSON estilo /v1/models): so enriquece candidatos ja
                        descobertos; nunca vira provedor/rota sozinho
"""
import glob
import hashlib
import hmac
import html
import json
import os
import plistlib
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MUSE_BIN = os.environ.get("MUSE_BIN") or shutil.which("muse") or os.path.expanduser("~/.local/bin/muse")
OPENCODE_BIN = os.path.expanduser(os.environ.get("OPENCODE_BIN") or shutil.which("opencode")
                                       or next((p for p in ("~/.opencode/bin/opencode", "~/.local/bin/opencode")
                                                if os.path.isfile(os.path.expanduser(p))), "opencode"))
OPENCODE_AGENT = os.environ.get("OPENCODE_AGENT") or None  # None: plan (readonly) ou build (workspace)


def find_codex_bin():
    # standalone (npm) primeiro; senao o binario que o OpenBot ja baixou p/ uso proprio
    env = os.environ.get("CODEX_BIN")
    if env:
        return env
    found = shutil.which("codex")
    if found:
        return found
    for cand in ("~/.npm-global/bin/codex", "~/.local/bin/codex"):
        path = os.path.expanduser(cand)
        if os.path.isfile(path):
            return path
    base = os.path.expanduser("~/Library/Application Support/OpenBot/provider-runtimes/codex")
    matches = sorted(glob.glob(os.path.join(base, "*", "bin", "codex"))
                     + glob.glob(os.path.join(base, "*", "*", "bin", "codex")), reverse=True)
    return matches[0] if matches else "codex"


CODEX_BIN = find_codex_bin()
CLAUDE_BIN = os.environ.get("CLAUDE_BIN") or shutil.which("claude") or os.path.expanduser("~/.local/bin/claude")
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8787"))
# shortcut: nesta conta, --model com os ids do catalogo (ex. muse-ember-1.1)
# devolve "does not exist or you lack access"; sem --model o muse usa o lane
# padrao liberado da conta. Entao o id so e repassado se voce definir a variavel.
PASS_MODEL = os.environ.get("MUSE_PROXY_MODEL", "")
PUBLIC_MODEL = PASS_MODEL or "muse-ember-1.1"
PROVIDER = os.environ.get("MUSE_PROXY_PROVIDER", "meta")
API_KEY_FILE = os.path.expanduser(os.environ.get("MUSE_PROXY_KEY_FILE", "~/.config/cli-proxy/api-key"))


def _load_or_create_api_key():
    """Chave da API do proxy: env sobrescreve; sem env, le/cria o arquivo
    ~/.config/cli-proxy/api-key (dir 0700, arquivo 0600). A geracao usa
    secrets.token_urlsafe (32 bytes). MUSE_PROXY_KEY_FILE=off desliga a
    exigencia (modo local sem chave, como antes)."""
    env_key = os.environ.get("MUSE_PROXY_KEY", "").strip()
    if env_key:
        return env_key
    if os.environ.get("MUSE_PROXY_KEY_FILE", "").strip().lower() in ("off", "none", "0"):
        return ""
    try:
        with open(API_KEY_FILE, encoding="utf-8") as fh:
            existing = fh.read().strip()
        if existing:
            try:
                os.chmod(API_KEY_FILE, 0o600)
            except OSError:
                pass
            return existing
    except FileNotFoundError:
        pass
    except OSError as exc:
        print(f"llm-proxy: nao consegui ler a chave em {API_KEY_FILE} ({exc})", file=sys.stderr)
    key = "sk-cli-proxy-" + secrets.token_urlsafe(32)
    try:
        parent = os.path.dirname(API_KEY_FILE)
        if parent:
            os.makedirs(parent, mode=0o700, exist_ok=True)
        fd = os.open(API_KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, (key + "\n").encode("utf-8"))
        finally:
            os.close(fd)
        print(f"llm-proxy: chave de API gerada em {API_KEY_FILE}; envie Authorization: Bearer <chave> (copie no painel, aba Ajustes)", file=sys.stderr)
        return key
    except FileExistsError:
        try:
            with open(API_KEY_FILE, encoding="utf-8") as fh:
                return fh.read().strip() or key
        except OSError:
            return key
    except OSError as exc:
        print(f"llm-proxy: AVISO nao foi possivel persistir a chave ({exc}); chave temporaria desta sessao", file=sys.stderr)
        return key


API_KEY = _load_or_create_api_key()
# Compressao de prompt (Headroom embutido no proxy-tray, 127.0.0.1:8788/compress).
# ON por padrao; desligue com PROXY_COMPRESS=0/false/off (ou por request com
# "X-Proxy-Compress: 0"). PROXY_COMPRESS_LOSSY=1 repassa o opt-in de braços
# com perda (log/search/diff) ao tray; default so lossless.
def _env_bool(name, default=True):
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() not in ("0", "false", "no", "off", "")

# Nivel de economia (escolhivel no painel do tray, aba Ajustes):
#   original    -> nenhuma: prompt integral, sem Headroom nem historico
#   essencial   -> baixa: so lossless do Headroom na ultima mensagem
#   equilibrada -> media: + historico antigo compactado (padrao)
#   maxima      -> maxima: + lossy do Headroom + dedupe do system +
#                  digest extrativo do historico antigo (ver slim_system/
#                  digest_history; so as variantes seguras validadas)
# Env: PROXY_ECONOMY_LEVEL=original|essencial|equilibrada|maxima.
# Sem ele, deriva das variaveis legadas PROXY_COMPRESS/PROXY_COMPRESS_LOSSY/
# PROXY_COMPACT_HISTORY (compress=0 -> original; lossy=1 -> maxima;
# compact_history=0 -> essencial; sem nenhuma variavel -> maxima).
ECONOMY_LEVELS = ("original", "essencial", "equilibrada", "maxima")
_ECONOMY_ALIASES = {"none": "original", "off": "original", "0": "original",
                    "low": "essencial", "medium": "equilibrada", "media": "equilibrada",
                    "média": "equilibrada", "max": "maxima", "máxima": "maxima"}


def _normalize_economy(value):
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < len(ECONOMY_LEVELS):
        return ECONOMY_LEVELS[value]
    v = str(value or "").strip().lower()
    v = _ECONOMY_ALIASES.get(v, v)
    return v if v in ECONOMY_LEVELS else None


def _initial_economy_level():
    lvl = _normalize_economy(os.environ.get("PROXY_ECONOMY_LEVEL", ""))
    if lvl:
        return lvl
    # Sem PROXY_ECONOMY_LEVEL e sem nenhuma variavel legada explicita,
    # o padrao e maxima (lossy ligado + compactacao de historico).
    if not any(k in os.environ for k in ("PROXY_COMPRESS", "PROXY_COMPRESS_LOSSY", "PROXY_COMPACT_HISTORY")):
        return "maxima"
    if not _env_bool("PROXY_COMPRESS", True):
        return "original"
    if _env_bool("PROXY_COMPRESS_LOSSY", False):
        return "maxima"
    return "equilibrada" if _env_bool("PROXY_COMPACT_HISTORY", True) else "essencial"


ECONOMY_LEVEL = "equilibrada"
COMPRESS = True
COMPRESS_LOSSY = False
COMPRESS_URL = os.environ.get("PROXY_COMPRESS_URL", "http://127.0.0.1:8788/compress")
COMPRESS_TIMEOUT_MIN = float(os.environ.get("PROXY_COMPRESS_TIMEOUT_MIN", "4"))
COMPRESS_TIMEOUT_PER_MB = float(os.environ.get("PROXY_COMPRESS_TIMEOUT_PER_MB", "6"))
COMPRESS_TIMEOUT_MAX = float(os.environ.get("PROXY_COMPRESS_TIMEOUT_MAX", "60"))
# Compactacao local do historico (so reescreve mensagens antigas; ver
# compact_history): ligada nos niveis equilibrada/maxima (derivada do
# nivel; PROXY_COMPACT_HISTORY=0 legado so vale na subida sem nivel).
COMPACT_HISTORY = True


def _apply_economy_level(level):
    global ECONOMY_LEVEL, COMPRESS, COMPRESS_LOSSY, COMPACT_HISTORY
    ECONOMY_LEVEL = level
    COMPRESS = level != "original"
    COMPRESS_LOSSY = level == "maxima"
    COMPACT_HISTORY = level in ("equilibrada", "maxima")


_apply_economy_level(_initial_economy_level())
# API Anthropic nativa (POST /v1/messages) para Claude Code e afins.
ANTHROPIC_API = _env_bool("PROXY_ANTHROPIC", True)
# --- Jev (TypeSafe System One) - Fase 0: pseudo-modelo auto/router -----------
# O Jev NAO e OpenAI-compativel: nao gera texto. Ele responde perguntas
# tipadas (Choice/Noul) sobre um state; o codigo decide a rota. Fase 0:
# mode=shadow chama o Jev e so registra a decisao (a rota nao muda);
# mode=on aplica a escolha SOMENTE p/ pedidos com model auto/router|auto (jev/router legado).
# Falha/timeout/sem chave = fail-open p/ a rota deterministica atual.
JEV_ROUTER_ID = "auto/router"
JEV_MODES = ("off", "shadow", "on")
JEV_KEY_ENV_NAME = os.environ.get("PROXY_JEV_KEY_ENV", "TYPESAFE_API_KEY").strip() or "TYPESAFE_API_KEY"
JEV_KEY_FILE = os.path.expanduser(os.environ.get("PROXY_JEV_KEY_FILE", "~/.config/cli-proxy/typesafe-key"))
JEV_URL = os.environ.get("PROXY_JEV_URL", "https://api.typesafe.ai/v1/systemone").strip() or "https://api.typesafe.ai/v1/systemone"
JEV_MODEL = os.environ.get("PROXY_JEV_MODEL", "jev-1.16.0").strip() or "jev-1.16.0"
JEV_TIMEOUT = 10  # ajustado apos _env_int (secao de precos)
JEV_MODE = "off"
HISTORY_FILE = os.path.expanduser(os.environ.get("PROXY_HISTORY_FILE", "~/.config/cli-proxy/history.jsonl"))
_HISTORY_FORCE = os.environ.get("PROXY_HISTORY_FORCE", "").strip().lower() in ("1", "true", "on", "yes")
try:
    HISTORY_MAX = max(50, int(float(os.environ.get("PROXY_HISTORY_MAX") or 1000)))
except (TypeError, ValueError):
    HISTORY_MAX = 1000


def _normalize_jev_mode(value):
    v = str(value or "").strip().lower()
    aliases = {"sombra": "shadow", "desligado": "off", "off": "off", "0": "off",
               "shadow": "shadow", "on": "on", "1": "on", "true": "on"}
    v = aliases.get(v, v)
    return v if v in JEV_MODES else None


def _read_jev_key_file():
    try:
        with open(JEV_KEY_FILE, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


_JEV_KEY_FROM_FILE = _read_jev_key_file()
_JEV_RUNTIME_KEY = None  # chave vinda da UI (None = nao definida nesta subida)
_JEV_STATS = {"calls": 0, "ok": 0, "failed": 0, "shadow": 0, "applied": 0, "sticky_hits": 0, "by_tier": {}, "last": {}}
_JEV_STATS_LOCK = threading.Lock()
_JEV_STICKY = {}  # chave -> (expira_em, tier, modelo)
_JEV_STICKY_LOCK = threading.Lock()


def jev_api_key():
    if _JEV_RUNTIME_KEY:
        return _JEV_RUNTIME_KEY
    env_key = os.environ.get(JEV_KEY_ENV_NAME, "").strip()
    if env_key:
        return env_key
    return _JEV_KEY_FROM_FILE or ""


def jev_key_source():
    if _JEV_RUNTIME_KEY:
        return "settings"
    if os.environ.get(JEV_KEY_ENV_NAME, "").strip():
        return "env"
    if _JEV_KEY_FROM_FILE:
        return "file"
    return "none"


def set_jev_api_key(value):
    # Grava/remove a chave do Jev (arquivo 0600). Nunca logar o valor.
    global _JEV_RUNTIME_KEY, _JEV_KEY_FROM_FILE
    key = str(value or "").strip()
    if len(key) > 512:
        raise ValueError("chave do Jev muito longa")
    if not key:
        _JEV_RUNTIME_KEY = ""
        _JEV_KEY_FROM_FILE = ""
        try:
            os.unlink(JEV_KEY_FILE)
        except OSError:
            pass
        return
    parent = os.path.dirname(JEV_KEY_FILE)
    if parent:
        os.makedirs(parent, mode=0o700, exist_ok=True)
    tmp_path = os.path.join(parent or ".", f".typesafe-key.{os.getpid()}.tmp")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(key + "\n")
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    os.replace(tmp_path, JEV_KEY_FILE)
    try:
        os.chmod(JEV_KEY_FILE, 0o600)
    except OSError:
        pass
    _JEV_RUNTIME_KEY = key
    _JEV_KEY_FROM_FILE = key


def jev_stats_snapshot():
    with _JEV_STATS_LOCK:
        return {"calls": _JEV_STATS["calls"], "ok": _JEV_STATS["ok"], "failed": _JEV_STATS["failed"],
                "shadow": _JEV_STATS["shadow"], "applied": _JEV_STATS["applied"],
                "sticky_hits": _JEV_STATS.get("sticky_hits", 0),
                "by_tier": dict(_JEV_STATS["by_tier"]), "last": dict(_JEV_STATS["last"])}


def jev_status():
    # Resumo do Jev p/ settings/status. NUNCA inclui a chave.
    return {"mode": JEV_MODE, "model": JEV_MODEL, "url": JEV_URL, "timeout_s": JEV_TIMEOUT,
            "key_configured": bool(jev_api_key()), "key_source": jev_key_source(),
            "key_env": JEV_KEY_ENV_NAME, "key_file": JEV_KEY_FILE,
            "history_persisted": _history_persistence_active(),
            "history_file": HISTORY_FILE if _history_persistence_active() else "",
            "history_events": len(_HISTORY),
            "observed": db_observed_costs(),
            "sticky_ttl_s": JEV_STICKY_TTL,
            "router_id": JEV_ROUTER_ID, "stats": jev_stats_snapshot()}


def is_jev_pseudo(name):
    return str(name or "").strip().lower() in ("auto/router", "auto", "jev/router", "jev")


def jev_enabled():
    return JEV_MODE != "off"

TIMEOUT = int(os.environ.get("MUSE_PROXY_TIMEOUT", "900"))
WORKSPACE = os.path.expanduser(os.environ.get("MUSE_PROXY_WORKSPACE", os.getcwd()))
if ".app/Contents" in WORKSPACE.replace(os.sep, "/"):
    # subiu pelo bundle do tray: workspace util e o repo, nao o miolo do .app
    _repo = os.path.expanduser("~/Documents/cli-proxy")
    WORKSPACE = _repo if os.path.isdir(_repo) else os.path.expanduser("~")
EFFORT = os.environ.get("MUSE_PROXY_EFFORT", "")

# Modo de escrita dos backends agentes (muse/opencode/codex/claude/agy):
#   workspace -> agente edita e roda shell COM EXECUCAO CONFINADA ao workspace
#                da sessao (sandbox do muse/codex; acceptEdits/build/auto nos demais)
#   readonly  -> comportamento historico: backend so responde texto
# Padrao workspace (igual a sessao direta); volte com PROXY_WRITE_MODE=readonly,
# POST /v1/settings {"write_mode":"readonly"} (painel Ajustes) ou header
# X-Proxy-Write: readonly por pedido. Provedores HTTP nao mudam (tools do cliente).
def _normalize_write_mode(value):
    if isinstance(value, bool):
        return "workspace" if value else "readonly"
    v = str(value or "").strip().lower()
    if v in ("workspace", "write", "on", "1", "true", "yes"):
        return "workspace"
    if v in ("readonly", "read-only", "off", "0", "false", "no"):
        return "readonly"
    return None


def _initial_write_mode():
    m = _normalize_write_mode(os.environ.get("PROXY_WRITE_MODE", ""))
    if m:
        return m
    if "PROXY_ALLOW_WRITE" in os.environ:
        return _normalize_write_mode(os.environ.get("PROXY_ALLOW_WRITE")) or "workspace"
    return "workspace"


WRITE_MODE = _initial_write_mode()


def _mode_or_global(write_mode):
    return _normalize_write_mode(write_mode) or WRITE_MODE


def _header_value(headers, name):
    if not headers:
        return ""
    try:
        return str(headers.get(name) or headers.get(name.lower()) or "").strip()
    except Exception:
        return ""


def resolve_write_mode(headers=None, write_mode=None):
    """Efetivo por pedido: header X-Proxy-Write vence o estado global."""
    return _normalize_write_mode(_header_value(headers, "X-Proxy-Write")) or _mode_or_global(write_mode)


_WORKSPACE_HINT_RE = re.compile(r"(?i)(?:working\s+(?:directory|dir)|cwd|workdir|workspace|diret[oó]rio\s+de\s+trabalho|raiz\s+do\s+(?:workspace|projeto))\s*[:=]\s*`?(\S+)")


def _explicit_workspace(value):
    raw = str(value or "").strip()
    p = os.path.expanduser(raw.strip("`\"'"))
    if not p:
        return ""
    if not os.path.isabs(p):
        p = os.path.join(WORKSPACE, p)
    p = os.path.normpath(p)
    if not os.path.isdir(p):
        raise MuseError(f"workspace nao existe ou nao e pasta: {raw[:200]}", status=400)
    return p


def resolve_workspace(headers=None, body=None, messages=None):
    """Workspace efetivo: header X-Proxy-Workspace > campo workspace/cwd/workdir
    do corpo > 'cwd:'/'working directory:' das mensagens system/developer
    (como os harnesses declaram o cwd da sessao) > MUSE_PROXY_WORKSPACE/cwd.
    Explícito inexistente e erro 400; a heuristica so vale p/ pasta existente."""
    h = _header_value(headers, "X-Proxy-Workspace")
    if h:
        return _explicit_workspace(h)
    if isinstance(body, dict):
        for k in ("workspace", "cwd", "workdir"):
            if body.get(k):
                return _explicit_workspace(body[k])
    for m in messages or []:
        if isinstance(m, dict) and str(m.get("role") or "").lower() in ("system", "developer"):
            for cand in _WORKSPACE_HINT_RE.findall(text_of(m.get("content"))):
                p = os.path.expanduser(cand.strip("`\"'").rstrip(".,;:)>]"))
                if p and os.path.isdir(p):
                    return os.path.normpath(p)
    return WORKSPACE


def strip_workspace_fields(body):
    """Tira workspace/cwd/workdir do corpo antes de repassar a provedor HTTP."""
    if isinstance(body, dict):
        for k in ("workspace", "cwd", "workdir"):
            body.pop(k, None)
    return body

# Estatisticas em memoria p/ a bandeja (contador por hora das ultimas 24h).
import threading
_stats_lock = threading.Lock()
_stats = []  # cada item: (ts, sucesso, tokens_estimado, modelo, tokens_economizados, duracao_ms, backend)
_request_log = []  # log das ultimas 50 requisicoes: (ts, modelo, backend, sucesso, duracao_ms, tokens, erro, economizados)
_request_log_lock = threading.Lock()
# Versao monotonica das estatisticas + condicao p/ assinantes SSE (/v1/events).
_stats_changed = threading.Condition(threading.Lock())
_stats_version = 0

_HISTORY = []  # eventos persistentes (ultimos HISTORY_MAX): mesmo formato do snapshot
_HISTORY_LOCK = threading.Lock()
_HISTORY_WARNED = {"on": False}
_ROUTE_CTX = threading.local()  # decisao Jev da requisicao (thread do handler)


def _history_persistence_active():
    if not HISTORY_FILE:
        return False
    if _HISTORY_FORCE:
        return True
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    return True


def _load_history():
    with _HISTORY_LOCK:
        _HISTORY.clear()
        if not _history_persistence_active():
            return
        try:
            with open(HISTORY_FILE, encoding="utf-8") as fh:
                lines = fh.read().splitlines()
        except OSError:
            return
        for ln in lines[-HISTORY_MAX:]:
            try:
                ev = json.loads(ln)
            except ValueError:
                continue
            if isinstance(ev, dict) and "ts" in ev and "model" in ev:
                _HISTORY.append(ev)


# --- SQLite: historico observado e decisoes do Jev (fail-open) -------------
# Config continua em JSON (legivel/backup); o DB guarda apenas telemetria:
# custo real por modelo, latencia e decisoes do roteador p/ auditoria.
DB_FILE = os.path.expanduser(os.environ.get("PROXY_DB_FILE", "")
                             or "~/.config/cli-proxy/cli-proxy.db")
if "pytest" in sys.modules and not os.environ.get("PROXY_DB_FILE", "").strip():
    DB_FILE = os.path.join(tempfile.gettempdir(), "cli-proxy-test.db")
_DB_LOCK = threading.Lock()
_DB_OK = False


def _db_connect():
    import sqlite3
    # check_same_thread=False: handlers HTTP rodam em threads do servidor;
    # acesso serializado por _DB_LOCK.
    conn = sqlite3.connect(DB_FILE, timeout=5, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def _db_init():
    global _DB_OK, _DB_CONN
    if not DB_FILE:
        return
    try:
        parent = os.path.dirname(DB_FILE)
        if parent:
            os.makedirs(parent, mode=0o700, exist_ok=True)
        _DB_CONN = _db_connect()
        _DB_CONN.executescript("""
CREATE TABLE IF NOT EXISTS requests (
  id INTEGER PRIMARY KEY, ts REAL NOT NULL,
  model_requested TEXT, model_used TEXT, backend TEXT, tier TEXT,
  input_tokens INTEGER, output_tokens INTEGER, cost_usd REAL,
  latency_ms REAL, status TEXT
);
CREATE INDEX IF NOT EXISTS idx_requests_ts ON requests(ts);
CREATE INDEX IF NOT EXISTS idx_requests_model ON requests(model_used);
CREATE TABLE IF NOT EXISTS jev_decisions (
  id INTEGER PRIMARY KEY, ts REAL NOT NULL, mode TEXT, tier TEXT,
  suggested TEXT, applied INTEGER, ok INTEGER, latency_ms REAL, error TEXT
);
CREATE INDEX IF NOT EXISTS idx_jev_ts ON jev_decisions(ts);
CREATE TABLE IF NOT EXISTS quota_samples (
  id INTEGER PRIMARY KEY, ts REAL NOT NULL, grp TEXT NOT NULL,
  bucket TEXT NOT NULL, used_percent REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_quota_samples ON quota_samples(grp, bucket, ts);
CREATE TABLE IF NOT EXISTS probes (
  id INTEGER PRIMARY KEY, ts REAL NOT NULL, model TEXT NOT NULL,
  verdict TEXT, detail TEXT, cost_usd REAL
);
CREATE INDEX IF NOT EXISTS idx_probes_model ON probes(model, ts);
""")
        _DB_CONN.commit()
        _DB_OK = True
        _db_migrate_history()
    except Exception as exc:
        # DB e enhancement: proxy segue funcionando sem ele.
        try:
            print(f"llm-proxy: sqlite indisponivel ({exc}); seguindo sem DB")
        except Exception:
            pass
        _DB_OK = False


def _db_migrate_history():
    # Migracao unica: importa o history.jsonl existente (uma vez, so se vazio).
    try:
        n = _DB_CONN.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
        if n or not os.path.isfile(HISTORY_FILE):
            return
        rows = []
        with open(HISTORY_FILE, encoding="utf-8") as fh:
            for line in fh:
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                rows.append(_db_row_from_event(ev))
        if rows:
            _DB_CONN.executemany(
                "INSERT INTO requests (ts, model_requested, model_used, backend, tier,"
                " input_tokens, output_tokens, cost_usd, latency_ms, status)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
            _DB_CONN.commit()
            print(f"llm-proxy: sqlite: {len(rows)} evento(s) migrados de history.jsonl")
    except Exception:
        pass


def _db_row_from_event(ev):
    usage = ev.get("usage") or {}
    itok = usage.get("prompt_tokens", usage.get("input_tokens"))
    otok = usage.get("completion_tokens", usage.get("output_tokens"))
    cost = ev.get("cost_usd", ev.get("cost"))
    if cost is None and (itok or otok):
        pr = model_pricing(str(ev.get("model") or ev.get("model_used") or ""))
        if pr is not None:
            try:
                cost = ((itok or 0) * float(pr.get("input") or 0)
                        + (otok or 0) * float(pr.get("output") or 0)) / 1_000_000
            except Exception:
                cost = None
    return (float(ev.get("ts") or ev.get("time") or time.time()),
            str(ev.get("model") or ev.get("model_requested") or "") or None,
            str(ev.get("model_used") or ev.get("model") or "") or None,
            str(ev.get("backend") or "") or None,
            str(ev.get("tier") or "") or None,
            _db_int(itok), _db_int(otok), _db_float(cost),
            _db_float(ev.get("latency_ms")), str(ev.get("status") or "") or None)


def _db_int(v):
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _db_float(v):
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def db_record_event(event):
    if not _DB_OK:
        return
    try:
        row = _db_row_from_event(event)
        with _DB_LOCK:
            _DB_CONN.execute(
                "INSERT INTO requests (ts, model_requested, model_used, backend, tier,"
                " input_tokens, output_tokens, cost_usd, latency_ms, status)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)", row)
            _DB_CONN.commit()
    except Exception:
        pass  # fail-open: telemetria nunca derruba o proxy


def db_record_jev(decision):
    if not _DB_OK:
        return
    try:
        with _DB_LOCK:
            _DB_CONN.execute(
                "INSERT INTO jev_decisions (ts, mode, tier, suggested, applied, ok,"
                " latency_ms, error) VALUES (?,?,?,?,?,?,?,?)",
                (time.time(), str(decision.get("mode") or ""),
                 str(decision.get("tier") or decision.get("actual_tier") or ""),
                 str(decision.get("suggested_model") or ""), 1 if decision.get("applied") else 0,
                 1 if decision.get("ok") else 0, _db_float(decision.get("latency_ms")),
                 str(decision.get("error") or "") or None))
            _DB_CONN.commit()
    except Exception:
        pass


def db_observed_costs(days=7):
    """Custo medio observado por modelo (USD/pedido) nos ultimos N dias."""
    if not _DB_OK:
        return {}
    since = time.time() - days * 86400
    try:
        with _DB_LOCK:
            cur = _DB_CONN.execute(
                "SELECT model_used, COUNT(*), SUM(cost_usd), AVG(latency_ms)"
                " FROM requests WHERE ts > ? AND model_used != ''"
                " GROUP BY model_used", (since,))
            return {r[0]: {"n": r[1], "cost_usd": round(r[2] or 0.0, 6),
                           "avg_latency_ms": round(r[3] or 0.0, 1)} for r in cur}
    except Exception:
        return {}


def db_requests_count(prefix, since_ts):
    """Numero de pedidos a modelos com o prefixo desde since_ts."""
    if not _DB_OK:
        return 0
    try:
        with _DB_LOCK:
            row = _DB_CONN.execute(
                "SELECT COUNT(*) FROM requests WHERE ts > ? AND model_used LIKE ?",
                (since_ts, prefix + "%")).fetchone()
        return int(row[0] or 0)
    except Exception:
        return 0


def _month_elapsed_fraction():
    """Fracao [0..1] do mes corrente (fuso local) decorrida."""
    from datetime import datetime
    now = datetime.now()
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if now.month == 12:
        nxt = now.replace(year=now.year + 1, month=1, day=1)
    else:
        nxt = now.replace(month=now.month + 1, day=1)
    total = (nxt - start).total_seconds()
    return max(0.0, min(1.0, (now - start).total_seconds() / max(total, 1.0)))


def _codex_monthly_budget():
    return _env_int("PROXY_CODEX_MONTHLY_BUDGET",
                    _plan_cfg("codex", "orcamento_chamadas", 60), 1)


def _forecast_overshoot(rate_fn, budget, reset_ts, reserve_pct=10.0, min_hist_s=3600.0):
    """Projecao generica: taxa real (SQLite) x tempo restante vs orcamento.
    rate_fn(since_ts) -> consumo cumulado na janela. Overflow projetado acima
    da reserva -> True. Sem historico ou taxa nao-positiva -> False."""
    left = reset_ts - time.time()
    if left <= 0:
        return False
    try:
        u_now = float(rate_fn(time.time()))
        u_prev = float(rate_fn(time.time() - min_hist_s))
    except Exception:
        return False
    slope = (u_now - u_prev) / max(min_hist_s, 1.0)
    if slope <= 0:
        return False
    return u_now + slope * left > float(budget) * (1.0 - reserve_pct / 100.0)


def _codex_monthly_pace_block(public_id):
    """Pacing mensal do Codex: o provedor so publica janelas de 5h e 7d,
    entao a economia de 1 mes e feita por orcamento de chamadas no SQLite.
    Consumo > decorrido*orcamento + 10% -> fora dos candidatos do Jev."""
    if "codex" not in str(public_id or "").lower():
        return False
    frac = _month_elapsed_fraction()
    import calendar as _cal
    from datetime import datetime
    now = datetime.now()
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()
    used = db_requests_count("codex", month_start)
    budget = _codex_monthly_budget()
    if used > frac * budget + 0.10 * budget:
        return True
    from datetime import datetime
    now = datetime.now()
    if now.month == 12:
        nxt = now.replace(year=now.year + 1, month=1, day=1)
    else:
        nxt = now.replace(month=now.month + 1, day=1)
    return _forecast_overshoot(
        lambda since: db_requests_count("codex", since),
        budget, nxt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp(),
        _plan_cfg("codex", "reserva_percent", 10))


def db_tokens_used(prefix, since_ts):
    """Tokens (in+out) consumidos em modelos com o prefixo desde since_ts."""
    if not _DB_OK:
        return 0
    try:
        with _DB_LOCK:
            row = _DB_CONN.execute(
                "SELECT SUM(COALESCE(input_tokens,0) + COALESCE(output_tokens,0))"
                " FROM requests WHERE ts > ? AND model_used LIKE ?",
                (since_ts, prefix + "%")).fetchone()
        return int(row[0] or 0)
    except Exception:
        return 0


def _xiami_plan_window():
    """(inicio, reset) da janela mensal do plano Xiaomi (UTC). A janela e
    mensal terminando em PROXY_XIAOMI_PLAN_RESET; baseline = tokens ja
    usados no inicio da janela atual (PROXY_XIAOMI_BASELINE_TOKENS)."""
    import calendar as _cal
    from datetime import datetime, timezone
    cfg = _plans().get("xiaomi-mimo") or {}
    reset_raw = str(cfg.get("reset") or os.environ.get("PROXY_XIAOMI_PLAN_RESET", "")).strip()
    try:
        reset = datetime.fromisoformat(reset_raw.replace("Z", "+00:00")).timestamp()
    except Exception:
        # sem reset configurado: janela = mes corrente
        now = datetime.now(timezone.utc)
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        nxt = (now.replace(year=now.year + 1, month=1) if now.month == 12
               else now.replace(month=now.month + 1)).replace(day=1, hour=0, minute=0,
                                                              second=0, microsecond=0)
        return start.timestamp(), nxt.timestamp()
    now = time.time()
    if now >= reset:
        # ja renovou: empurra janelas de 30d ate cobrir o presente
        start = reset
        while start + 30 * 86400 <= now:
            start += 30 * 86400
        return start, start + 30 * 86400
    return reset - 30 * 86400, reset


def _xiaomi_monthly_pace_block(public_id):
    """Pacing mensal por TOKENS do plano Xiaomi mimo (Lite Monthly Plan).
    Consumo (baseline local + SQLite) > decorrido*orcamento + margem 10%
    -> fora dos candidatos do Jev. Pedidos explicitos nao sao afetados."""
    pub = str(public_id or "").lower()
    if not (pub.startswith("xiamo-mimo/") or "mimo" in pub.split("/")[-1]):
        return False
    try:
        cfg = _plans().get("xiaomi-mimo") or {}
        budget = float(cfg.get("orcamento_tokens",
                               os.environ.get("PROXY_XIAOMI_MONTHLY_TOKENS", "4100000000")))
    except (TypeError, ValueError):
        budget = 4_100_000_000.0
    try:
        baseline = float(cfg.get("baseline_tokens",
                                 os.environ.get("PROXY_XIAOMI_BASELINE_TOKENS", "0")))
    except (TypeError, ValueError):
        baseline = 0.0
    start, reset = _xiami_plan_window()
    now = time.time()
    frac = max(0.0, min(1.0, (now - start) / max(reset - start, 1.0)))
    used = baseline + db_tokens_used("xiamo-mimo", start)
    if used > frac * budget + 0.10 * budget:
        return True
    return _forecast_overshoot(
        lambda since: baseline + db_tokens_used("xiamo-mimo", max(since, start)),
        budget, reset, _plan_cfg("xiaomi-mimo", "reserva_percent", 10))


def db_cost_used(prefix, since_ts):
    """USD faturado (soma de cost_usd) em modelos com o prefixo desde since_ts."""
    if not _DB_OK:
        return 0.0
    try:
        with _DB_LOCK:
            row = _DB_CONN.execute(
                "SELECT SUM(COALESCE(cost_usd,0)) FROM requests"
                " WHERE ts > ? AND model_used LIKE ?", (since_ts, prefix + "%")).fetchone()
        return float(row[0] or 0.0)
    except Exception:
        return 0.0


def _deepseek_usd_pace_block(public_id):
    """Pacing por USD do plano DeepSeek: cada recarga (PROXY_DEEPSEEK_BUDGET_USD,
    padrao 1.99) deve durar no minimo PROXY_DEEPSEEK_MIN_DAYS (padrao 15).
    Gasto (SQLite) > decorrido*orcamento + margem 5% -> fora do Jev."""
    pub = str(public_id or "").lower()
    if "deepseek" not in pub:
        return False
    cfg = _plans().get("deepseek") or {}
    try:
        budget = float(cfg.get("orcamento_usd",
                               os.environ.get("PROXY_DEEPSEEK_BUDGET_USD", "1.99")))
    except (TypeError, ValueError):
        budget = 1.99
    try:
        days = max(1.0, float(cfg.get("janela_dias",
                                      os.environ.get("PROXY_DEEPSEEK_MIN_DAYS", "15"))))
    except (TypeError, ValueError):
        days = 15.0
    topup_raw = str(cfg.get("ultima_recarga")
                    or os.environ.get("PROXY_DEEPSEEK_TOPUP_DATE", "")).strip()
    from datetime import datetime, timezone
    try:
        anchor = datetime.fromisoformat(topup_raw.replace("Z", "+00:00")).timestamp()
    except Exception:
        anchor = time.time()  # sem data: janela comeca agora
    now = time.time()
    window_s = days * 86400
    # janelas deslizantes de 15d ancoradas na recarga
    while anchor + window_s <= now:
        anchor += window_s
    frac = max(0.0, min(1.0, (now - anchor) / window_s))
    spent = db_cost_used("deepseek", anchor)
    if spent > frac * budget + 0.05 * budget:
        return True
    return _forecast_overshoot(
        lambda since: db_cost_used("deepseek", max(since, anchor)),
        budget, anchor + window_s, _plan_cfg("deepseek", "reserva_percent", 10))


_ZAI_LITE_START = "2027-02-01"  # V2: planos Lite com creditos (antes: 120 prompts/5h)


def _zai_pace_block(public_id):
    """Pacing do z-ai (GLM).

    Fase V1 (hoje): 120 prompts por janela rolante de 5h — trava com 90% para
    nao estourar. Fase V2 (>= 2027-02-01, planos Lite): 2.000 creditos/5h +
    10.000 creditos/semana; o pacing semanal (90%) entra em vigor na data.
    Contagem pelo SQLite (pedidos reais), com folha para pedidos explicitos.
    """
    pub = str(public_id or "").lower()
    if "z-ai/" not in pub:
        return False
    from datetime import datetime, timezone
    cfg_v2 = (_plans().get("z-ai") or {}).get("fase_v2_lite") or {}
    lite_start = datetime.fromisoformat(
        str(cfg_v2.get("inicio") or _ZAI_LITE_START) + "T00:00:00+00:00").timestamp()
    v2 = time.time() >= lite_start
    cfg_v1 = (_plans().get("z-ai") or {}).get("fase_v1") or {}
    h5_limit = float(cfg_v2.get("creditos_5h", 2000.0)) if v2 else float(cfg_v1.get("limite_prompts_5h", 120.0))
    margin = 0.90  # trava em 90% do limite (folha p/ pedidos explicitos)
    h5 = db_requests_count("z-ai/", time.time() - 5 * 3600)
    if h5 >= h5_limit * margin:
        return True
    # preditivo: ritmo sustentado atual projetado numa janela de 5h inteira
    if _forecast_overshoot(
        lambda since: db_requests_count("z-ai/", since),
        h5_limit * margin, time.time() + 5 * 3600,
        _plan_cfg("z-ai", "reserva_percent", 10), min_hist_s=1800.0):
        return True
    if v2:
        # janela semanal rolante de 7d + projecao de ritmo sustentado
        week = db_requests_count("z-ai/", time.time() - 7 * 86400)
        weekly_limit = float(cfg_v2.get("creditos_semanais", 10000.0))
        if week >= weekly_limit * margin:
            return True
        if _forecast_overshoot(
            lambda since: db_requests_count("z-ai/", since),
            weekly_limit * margin, time.time() + 7 * 86400,
            _plan_cfg("z-ai", "reserva_percent", 10), min_hist_s=3600.0):
            return True
    return False


def db_probe_last(model, max_age_s=7 * 86400):
    """Ultimo veredito de sonda do modelo, se recente (dedupe semanal)."""
    if not _DB_OK:
        return None
    try:
        with _DB_LOCK:
            row = _DB_CONN.execute(
                "SELECT ts, verdict, detail FROM probes WHERE model = ? AND ts > ?"
                " ORDER BY ts DESC LIMIT 1", (model, time.time() - max_age_s)).fetchone()
        return {"ts": row[0], "verdict": row[1], "detail": row[2]} if row else None
    except Exception:
        return None


def db_probe_record(model, verdict, detail, cost_usd=None):
    if not _DB_OK:
        return
    try:
        with _DB_LOCK:
            _DB_CONN.execute(
                "INSERT INTO probes (ts, model, verdict, detail, cost_usd)"
                " VALUES (?,?,?,?,?)",
                (time.time(), model, verdict, str(detail or ""), _db_float(cost_usd)))
            _DB_CONN.commit()
    except Exception:
        pass


_DB_CONN = None
_db_init()


def _append_history(event):
    with _HISTORY_LOCK:
        _HISTORY.append(event)
        if len(_HISTORY) > HISTORY_MAX:
            del _HISTORY[:len(_HISTORY) - HISTORY_MAX]
    db_record_event(event)
    if not _history_persistence_active():
        return
    try:
        parent = os.path.dirname(HISTORY_FILE)
        if parent:
            os.makedirs(parent, mode=0o700, exist_ok=True)
        try:
            if os.path.getsize(HISTORY_FILE) > 5_000_000:
                os.replace(HISTORY_FILE, HISTORY_FILE + ".old")
        except OSError:
            pass
        with open(HISTORY_FILE, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, ensure_ascii=False) + "\n")
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
    except Exception as exc:
        if not _HISTORY_WARNED.get("on"):
            _HISTORY_WARNED["on"] = True
            print(f"llm-proxy: historico nao gravado ({type(exc).__name__})", file=sys.stderr)


def _peek_last_usage(backend):
    ent = getattr(_USAGE_CTX, "last", None)
    if ent and ent[0] == (backend or ""):
        return ent[1], ent[2], ent[3]
    return None, None, None


def _history_summary():
    with _HISTORY_LOCK:
        items = list(_HISTORY)
    by = {}
    for e in items:
        key = (str(e.get("model") or ""), str(e.get("backend") or ""))
        agg = by.setdefault(key, {"model": key[0], "backend": key[1], "requests": 0,
                                  "failures": 0, "ms_total": 0, "last_ts": 0, "last_ok": None})
        agg["requests"] += 1
        if not e.get("ok"):
            agg["failures"] += 1
        agg["ms_total"] += int(e.get("ms") or 0)
        if float(e.get("ts") or 0) >= agg["last_ts"]:
            agg["last_ts"] = float(e.get("ts") or 0)
            agg["last_ok"] = bool(e.get("ok"))
    out = []
    for agg in by.values():
        n = agg["requests"] or 1
        out.append({"model": agg["model"], "backend": agg["backend"], "requests": agg["requests"],
                    "failures": agg["failures"], "avg_ms": round(agg["ms_total"] / n, 1),
                    "last_ts": agg["last_ts"], "last_ok": agg["last_ok"]})
    out.sort(key=lambda a: (-a["requests"], a["model"]))
    return {"events": len(items), "persisted": _history_persistence_active(),
            "file": HISTORY_FILE if _history_persistence_active() else "",
            "by_model": out[:50]}


def history_snapshot(limit=50):
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 50
    if limit <= 0:
        return []
    with _HISTORY_LOCK:
        items = list(_HISTORY)
    return [dict(e) for e in reversed(items[-limit:])]


_load_history()



def record_stat(success, model, prompt, response, backend="", duration_ms=0, error="", saved=0):
    global _stats_version
    tokens = int((len(prompt or "") + len(response or "")) / 4)
    if success and backend and model:
        close_cooldown(backend, model)
    now = time.time()
    _ctx = getattr(_ROUTE_CTX, "decision", None)
    _req_model = getattr(_ROUTE_CTX, "requested_model", None)
    try:
        _ROUTE_CTX.decision = None
        _ROUTE_CTX.requested_model = None
    except Exception:
        pass
    _tin, _tout, _rcost = _peek_last_usage(backend) if backend else (None, None, None)
    _pr = None
    try:
        _pr = model_pricing(model) if model else None
    except Exception:
        _pr = None
    _cost = None
    if _rcost is not None:
        _cost = _rcost
    elif _tin is not None or _tout is not None:
        _cost = estimate_cost_usd(model, _tin or 0, _tout or 0, pricing=_pr)
    elif _pr:
        _cost = estimate_cost_usd(model, tokens, 0, pricing=_pr)
    _jev = None
    if isinstance(_ctx, dict):
        _jev = {k: _ctx.get(k) for k in ("mode", "tier", "actual_tier", "suggested_model",
                                         "fallback_model", "fallback_used", "applied",
                                         "pick_reason", "cheap_fits", "response_model",
                                         "latency_ms", "error", "retry_slim")}
        _jev["candidate_fits"] = _ctx.get("candidate_fits") or {}
        _jev["shortlist"] = _ctx.get("shortlist") or []
        _jev["free_count"] = len(_ctx.get("free_models") or [])
    event = {"ts": now, "model": model or "", "backend": backend or "", "ok": bool(success),
             "ms": int(duration_ms or 0), "tokens": tokens, "error": (error or "")[:200],
             "saved": int(saved),
             "requested_model": _req_model or (_ctx.get("requested_model") if isinstance(_ctx, dict) else None),
             "jev": _jev, "input_tokens": _tin, "output_tokens": _tout, "cost_usd": _cost}
    _append_history(event)
    with _stats_lock:
        _stats.append((now, bool(success), tokens, model or "", int(saved), int(duration_ms or 0), backend or ""))
        _stats[:] = [s for s in _stats if now - s[0] < 24 * 3600]
    with _stats_changed:
        _stats_version += 1
        _stats_changed.notify_all()

# --- Precos, cota viva e cooldown por backend (Fase 1) -----------------------
# Preco: catalogo vivo models.dev (cache 1h, stale-on-error) + overrides
# curados em prices.json (vencem o catalogo; entrada so com "note" = sem
# preco por token, ex.: assinatura). Cota: leitores best-effort (agy usage
# --json, OpenCode Go /usage); falha = omitido/"unknown", nunca numero
# inventado. Cooldown: apos 429/quota, o backend fica em espera e pedidos
# SEM modelo explicito (ou com PROXY_COOLDOWN_FALLBACK=1) caem para o
# proximo destino. Qualquer falha volta ao comportamento anterior.
PRICES_URL = os.environ.get("PROXY_PRICES_URL", "https://models.dev/api.json")
PRICES_FILE = os.path.expanduser(os.environ.get("PROXY_PRICES_FILE", "~/.config/cli-proxy/prices.json"))


def _env_int(name, default, minimum=0):
    try:
        return max(minimum, int(float(os.environ.get(name, "") or default)))
    except (TypeError, ValueError):
        return default


PRICES_TTL = _env_int("PROXY_PRICES_TTL", 3600, 60)
JEV_TIMEOUT = _env_int("PROXY_JEV_TIMEOUT", 10, 1)
JEV_STICKY_TTL = _env_int("PROXY_JEV_STICKY_TTL", 1800, 0)
_JEV_ENV_MODE = _normalize_jev_mode(os.environ.get("PROXY_JEV", ""))
# Sem PROXY_JEV explicito, havendo chave (env ou arquivo) o roteador
# ja sobe ativo; adicionar a primeira chave pelo painel tambem ativa
# (ver do_POST_settings). PROXY_JEV=off continua desligando tudo.
JEV_MODE = _JEV_ENV_MODE or ("on" if jev_api_key() else "off")
JEV_MAX_CANDIDATES = _env_int("PROXY_JEV_MAX_CANDIDATES", 1000, 10)
JEV_DETAIL_PER_TIER = _env_int("PROXY_JEV_DETAIL_PER_TIER", 12, 1)
QUOTA_TTL = _env_int("PROXY_QUOTA_TTL", 300, 15)
BACKEND_COOLDOWN_S = _env_int("PROXY_COOLDOWN_S", 600, 0)
# Provedor que tambem oferece modelo gratuito confirmado (preco zero no
# catalogo/models.dev, preco zero declarado no /models ou sufixo -free):
# SO os gratuitos confirmados dele ficam — pagos confirmados e nao
# confirmados sao removidos ja no fetch, para nao entrarem no catalogo
# nem nas candidaturas do roteador. Modelo fixo do cadastro fica sempre;
# provedor SEM gratuito confirmado nao e filtrado (continua pago normal).
FREE_ONLY_PROVIDERS = _env_bool("PROXY_PROVIDER_FREE_ONLY", True)
_PRICES_CACHE = {"ts": 0.0, "data": None, "source": ""}
_PRICES_FAIL = {"ts": 0.0}
_PRICES_REFRESHING = {"on": False}
_PRICES_LOCK = threading.Lock()
_OVERRIDES_CACHE = {"sig": None, "data": {}}
QUOTA_CACHE = {"ts": 0.0, "data": {}, "attempt": 0.0, "refreshing": False}
QUOTA_LOCK = threading.Lock()
_COOLDOWNS = {}  # (backend, rotulo) -> {"until", "reason", "count"}
_COOLDOWNS_LOCK = threading.Lock()
_USAGE_EXTRA = []  # (ts, modelo_publico, backend, in, out, real, custo_usd)
_USAGE_EXTRA_LOCK = threading.Lock()
_USAGE_CTX = threading.local()  # ultimo uso real da requisicao (thread do handler)
_MODELSDEV_ALIASES = {
    "openai": ("openai",), "anthropic": ("anthropic",), "claude": ("anthropic",),
    "google": ("google",), "gemini": ("google",), "xai": ("xai",), "grok": ("xai",),
    "groq": ("groq",), "deepseek": ("deepseek",), "openrouter": ("openrouter",),
    "codex": ("openai",),
    "opencode": ("opencode",), "together": ("togetherai",), "togetherai": ("togetherai",),
    "fireworks": ("fireworks-ai",), "fireworks-ai": ("fireworks-ai",),
    "mistral": ("mistral",), "muse": (), "antigravity": (), "jev": (), "auto": (),
    "agnes-ai": ("agnes",), "agnes": ("agnes",), "muse-ai": ("meta",), "meta": ("meta",),
}
_QUOTA_HINTS = ("429", "rate limit", "rate_limit", "quota", "cota", "limite",
               "too many requests", "usage limit", "resource exhausted",
               "try again later", "overloaded", "exceeded your current",
               "insufficient_quota", "insufficient quota")
_AUTH_HINTS = ("invalid api key", "invalid_key", "invalid api-key",
               "provider.auth", "unauthorized", "authentication failed",
               "authentication error", "invalid authentication",
               "not logged in", "login required", "auth failed",
               "please provide valid api key", "incorrect api key",
               "invalid credential", "invalid credentials",
               "api key is invalid", "api-key invalid")


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and f not in (float("inf"), float("-inf")) else None


def _price_overrides():
    try:
        st = os.stat(PRICES_FILE)
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        sig = None
    if sig == _OVERRIDES_CACHE["sig"]:
        return _OVERRIDES_CACHE["data"]
    data = {}
    try:
        with open(PRICES_FILE, encoding="utf-8") as fh:
            payload = json.load(fh)
        items = payload.get("overrides") if isinstance(payload, dict) else payload
        if isinstance(items, dict):
            for k, v in items.items():
                if isinstance(v, dict):
                    data[str(k).strip().lower()] = v
    except Exception:
        data = {}
    _OVERRIDES_CACHE.update(sig=sig, data=data)
    return data


def _price_refresh_async():
    with _PRICES_LOCK:
        if _PRICES_REFRESHING["on"]:
            return
        _PRICES_REFRESHING["on"] = True

    def _run():
        try:
            fetch_price_catalog(refresh=True)
        finally:
            with _PRICES_LOCK:
                _PRICES_REFRESHING["on"] = False

    threading.Thread(target=_run, daemon=True).start()


def fetch_price_catalog(refresh=False):
    """Catalogo models.dev em memoria (TTL 1h, stale-on-error, negativo 60s).
    Sem cache: dispara busca em background e devolve None na hora (nunca
    trava /v1/models); com cache vencido, devolve o stale e revalida."""
    now = time.time()
    if not refresh and _PRICES_CACHE["data"] is not None:
        if now - _PRICES_CACHE["ts"] < PRICES_TTL:
            return _PRICES_CACHE["data"]
        if os.environ.get("PROXY_PRICES_URL", "").strip().lower() not in ("off", "none", "0"):
            _price_refresh_async()
        return _PRICES_CACHE["data"]
    if os.environ.get("PROXY_PRICES_URL", "").strip().lower() in ("off", "none", "0"):
        return _PRICES_CACHE["data"]
    if not refresh:
        if now - _PRICES_FAIL["ts"] < 60:
            return None
        _price_refresh_async()
        return None
    try:
        req = urllib.request.Request(PRICES_URL, headers={"Accept": "application/json", "User-Agent": "cli-proxy/prices"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace") or "{}")
        if isinstance(data, dict) and data:
            with _PRICES_LOCK:
                _PRICES_CACHE.update(ts=now, data=data, source=PRICES_URL)
            return data
    except Exception as exc:
        _PRICES_FAIL["ts"] = time.time()
        print(f"llm-proxy: catalogo de precos indisponivel ({type(exc).__name__}); usando cache/overrides", file=sys.stderr)
    return _PRICES_CACHE["data"]


def _catalog_entry(provider, model):
    data = fetch_price_catalog()
    if not data or not model:
        return None
    name = (provider or "").strip().lower()
    cands = list(_MODELSDEV_ALIASES.get(name, ()))
    if name not in _MODELSDEV_ALIASES and name:
        cands = [name]
    m = str(model).strip()
    variants = [m, m[7:] if m.startswith("models/") else m]
    for cand in cands:
        prov = data.get(cand)
        if not isinstance(prov, dict):
            continue
        models = prov.get("models") or {}
        for v in variants:
            hit = models.get(v)
            if isinstance(hit, dict):
                return hit
        for v in variants:  # id aninhado "vendor/model": tenta a folha
            if "/" in v:
                hit = models.get(v.rsplit("/", 1)[-1])
                if isinstance(hit, dict):
                    return hit
    return None


def model_pricing(public_id):
    # Preco USD por 1M tokens {input, output, cached, cache_write, source}
    # ou None (assinatura/gratis/sem catalogo). Ordem automatica, sem lista
    # manual de modelos: override curado (prices.json) -> preco declarado
    # pelo provedor no /models -> catalogo vivo models.dev resolvido pelo
    # prefixo do id (provedor/modelo) com aliases e busca exata de reserva.
    mid = (public_id or "").strip()
    if not mid:
        return None
    ov = _price_overrides().get(mid.lower())
    if ov is not None:
        if ov.get("note") and ov.get("input") is None and ov.get("output") is None:
            return None
        out = {"input": _num(ov.get("input")), "output": _num(ov.get("output")),
               "cached": _num(ov.get("cached", ov.get("cache_read"))),
               "cache_write": _num(ov.get("cache_write", ov.get("cacheWrite"))),
               "source": "prices.json"}
        if ov.get("verified"):
            out["verified_at"] = str(ov["verified"])
        return out if (out["input"] is not None or out["output"] is not None) else None
    reported = _provider_reported_pricing(mid)
    if reported is not None and (reported.get("input") is not None or reported.get("output") is not None):
        return reported
    group = model_provider_group(mid)
    pairs = []
    if "/" in mid:
        _prov, _rest = mid.split("/", 1)
        pairs.append((_prov, _rest))
        pairs.append((_prov, _rest.rsplit("/", 1)[-1]))
    upstream = mid
    if group == "opencode" and mid.startswith("opencode/"):
        upstream = mid[len("opencode/"):]
    elif "/" in mid and group not in ("muse", "antigravity", "opencode", "codex", "claude"):
        upstream = mid.split("/", 1)[1]
    elif group == "claude" and mid.startswith("claude/"):
        upstream = mid[len("claude/"):]
    elif group == "codex" and mid.startswith("codex/"):
        upstream = mid[len("codex/"):]
    pairs.append((group, upstream))
    pairs.append((group, upstream.rsplit("/", 1)[-1]))
    pairs.append((group, mid))
    entry = None
    seen_pairs = set()
    for prov_name, model_id in pairs:
        if (prov_name, model_id) in seen_pairs:
            continue
        seen_pairs.add((prov_name, model_id))
        entry = _catalog_entry(prov_name, model_id)
        if entry:
            break
    if entry is None:
        # Reserva automatica: busca o id exato em qualquer provedor do
        # catalogo (cobre provedor nao cadastrado no registro local).
        data = fetch_price_catalog()
        if isinstance(data, dict):
            wanted = []
            for _pn, _mi in pairs:
                if _mi and _mi not in wanted:
                    wanted.append(_mi)
            for _pn, _mi in pairs:
                _leaf = str(_pn).rsplit("/", 1)[-1]
                if _leaf and _leaf not in wanted:
                    wanted.append(_leaf)
            for _prov in data.values():
                if not isinstance(_prov, dict):
                    continue
                _models = _prov.get("models") or {}
                for _w in wanted:
                    _hit = _models.get(_w)
                    if isinstance(_hit, dict):
                        entry = _hit
                        break
                if entry:
                    break
    if not entry:
        return None
    cost = entry.get("cost")
    if not isinstance(cost, dict):
        return None
    out = {"input": _num(cost.get("input")), "output": _num(cost.get("output")),
           "cached": _num(cost.get("cache_read")), "cache_write": _num(cost.get("cache_write")),
           "source": "models.dev"}
    if entry.get("release_date"):
        out["verified_at"] = str(entry["release_date"])
    return out if (out["input"] is not None or out["output"] is not None) else None

def estimate_cost_usd(public_id, tokens_in, tokens_out, pricing=None):
    p = pricing if pricing is not None else model_pricing(public_id)
    if not p:
        return None
    total, known = 0.0, False
    if tokens_in and p.get("input") is not None:
        total += float(tokens_in) / 1_000_000 * p["input"]; known = True
    if tokens_out and p.get("output") is not None:
        total += float(tokens_out) / 1_000_000 * p["output"]; known = True
    return total if known else None


def quota_hint(text):
    t = str(text or "").lower()
    return any(h in t for h in _QUOTA_HINTS)


def auth_hint(text):
    t = str(text or "").lower()
    return any(h in t for h in _AUTH_HINTS)


def _classify_backend_status(text):
    # Status HTTP provavel de uma falha de CLI a partir do texto/saida:
    # 429 p/ quota, 401 p/ autenticacao; None = generico (502).
    t = str(text or "").lower()
    if "429" in t or quota_hint(t):
        return 429
    if auth_hint(t) or '"status": 401' in t or '"status":401' in t or " 401 " in t:
        return 401
    if "403" in t and auth_hint(t):
        return 403
    return None


def is_retriable_model_failure(exc):
    # Falha do MODELO escolhido (nao do pedido): auth invalida ou cota.
    # Nesses casos o proximo candidato tende a funcionar, entao vale
    # cooldown + uma tentativa transparente de fallback.
    status = getattr(exc, "status", None) or getattr(exc, "code", None)
    if status in (401, 429):
        return True
    msg = str(exc or "")
    return quota_hint(msg) or auth_hint(msg)


def _cooldown_scope_key(backend, model):
    # Provedores HTTP compartilham a conta/chave: um 429 de cota (ou 401
    # de autenticacao) vale p/ o provedor inteiro, nao so p/ aquele
    # modelo. No OpenCode, cada sub-provedor (xiaomi-token-plan-ams,
    # deepseek, ...) tem credencial propria: o escopo e o sub-provedor.
    model = str(model or "")
    if backend == "openai_compat" and "/" in model:
        return (backend, "provider:" + model.split("/", 1)[0])
    if backend == "opencode" and model.startswith("opencode/"):
        rest = model[len("opencode/"):]
        if "/" in rest and rest.split("/", 1)[0]:
            return (backend, "provider:" + rest.split("/", 1)[0])
    return (backend, model)


def open_cooldown(backend, model, reason="", retry_after=None):
    if BACKEND_COOLDOWN_S <= 0 and not retry_after:
        return
    backend = backend or ""
    model = str(model or "")
    key = _cooldown_scope_key(backend, model)
    now = time.time()
    with _COOLDOWNS_LOCK:
        cur = _COOLDOWNS.get(key, {"count": 0})
        count = int(cur.get("count") or 0) + 1
        if retry_after and float(retry_after) > 0:
            duration = min(max(float(BACKEND_COOLDOWN_S), float(retry_after)), 86400.0)
        elif BACKEND_COOLDOWN_S > 0:
            duration = float(BACKEND_COOLDOWN_S) * (2 ** min(count - 1, 3))
        # OpenCode free: janela de recuperacao conhecida do provedor = 5h.
        # Fixa o cooldown exato (backoff cego reiniciaria antes da hora).
        if "-free" in model.lower() and "opencode" in (backend or "").lower():
            duration = max(duration, 5 * 3600)
        _COOLDOWNS[key] = {"until": now + duration,
                           "reason": str(reason or "")[:160], "count": count,
                           "trigger_model": model, "scope": key[1],
                           "retry_after": retry_after, "duration_s": duration}


def close_cooldown(backend, model):
    with _COOLDOWNS_LOCK:
        _COOLDOWNS.pop(_cooldown_scope_key(backend, model), None)


def cooldown_active(backend, model):
    key = _cooldown_scope_key(backend, model)
    with _COOLDOWNS_LOCK:
        ent = _COOLDOWNS.get(key)
        if not ent:
            return False
        if ent.get("until", 0) <= time.time():
            _COOLDOWNS.pop(key, None)
            return False
        return True


def cooldown_snapshot():
    now = time.time()
    out = []
    with _COOLDOWNS_LOCK:
        for (b, m), ent in list(_COOLDOWNS.items()):
            if ent.get("until", 0) <= now:
                continue
            scope = str(m or "")
            out.append({"backend": b, "model": ent.get("trigger_model") or m,
                        "scope": scope,
                        "provider": scope.split(":", 1)[1] if scope.startswith("provider:") else None,
                        "trigger_model": ent.get("trigger_model") or m,
                        "until": ent.get("until"),
                        "reason": ent.get("reason", ""), "count": ent.get("count", 0),
                        "retry_after": ent.get("retry_after"),
                        "duration_s": ent.get("duration_s")})
    return out


def maybe_open_cooldown(backend, label, exc):
    if is_retriable_model_failure(exc):
        msg = str(exc) if exc is not None else ""
        status = getattr(exc, "status", None) or getattr(exc, "code", None)
        open_cooldown(backend, label, msg[:160] or f"HTTP {status}",
                      retry_after=getattr(exc, "retry_after", None))

def cooldown_key_for_public(public_id):
    mid = (public_id or "").strip()
    group = model_provider_group(mid)
    _refresh_provider_registry()
    if group in OPENAI_COMPAT_PROVIDERS:
        return ("openai_compat", mid)
    return (group, mid)


def _quota_window(used_percent, resets_at, duration_mins=None):
    if used_percent is None:
        return None
    w = {"used_percent": max(0.0, min(100.0, float(used_percent)))}
    if resets_at is not None:
        w["resets_at"] = resets_at
    if duration_mins:
        w["window_mins"] = duration_mins
    return w


def read_agy_quota():
    """Cota viva do Antigravity via `agy usage --json` (mesmo caminho do
    OpenBot). None se o CLI nao existe, e velho demais ou falhou."""
    if not AGY_BIN or not os.path.isfile(AGY_BIN):
        return None
    try:
        parts = [int(x) for x in re.findall(r"\d+", cli_version("antigravity", AGY_BIN) or "")[:3]]
        if parts and parts < [1, 5, 16]:
            return None
    except Exception:
        pass
    try:
        proc = subprocess.run([AGY_BIN, "usage", "--json"], capture_output=True, text=True,
                              timeout=25, stdin=subprocess.DEVNULL)
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout or "{}")
    except ValueError:
        m = re.search(r"\{.*\}", proc.stdout or "", re.S)
        if not m:
            return None
        try:
            data = json.loads(m.group(0))
        except ValueError:
            return None
    groups = ((data.get("command") or {}).get("data") or {}).get("groups") or data.get("groups") or []
    out = []
    if isinstance(groups, list):
        for g in groups:
            if not isinstance(g, dict):
                continue
            buckets = []
            for b in g.get("buckets") or []:
                if not isinstance(b, dict):
                    continue
                rem = _num(b.get("remaining_fraction"))
                used = None if rem is None else max(0.0, min(100.0, (1.0 - rem) * 100.0))
                w = _quota_window(used, b.get("reset_time"),
                                  300 if "5h" in str(b.get("window") or "") else None)
                if w:
                    w["id"] = str(b.get("id") or "")
                    buckets.append(w)
            if buckets:
                out.append({"name": str(g.get("name") or ""), "buckets": buckets})
    return out or None


def read_opencode_go_quota():
    """Cota do OpenCode Go: GET opencode.ai/zen/go/v1/usage com a chave de
    ~/.local/share/opencode/auth.json. None sem chave ou em qualquer falha."""
    key = org = ""
    try:
        with open(os.path.expanduser("~/.local/share/opencode/auth.json"), encoding="utf-8") as fh:
            auth = json.load(fh)
        if isinstance(auth, dict):
            for name in ("opencode-go", "opencode"):
                ent = auth.get(name)
                if isinstance(ent, dict) and ent.get("key"):
                    key = str(ent["key"]).strip()
                    org = str((ent.get("metadata") or {}).get("orgID") or "")
                    break
    except Exception:
        return None
    if not key:
        return None
    headers = {"Authorization": "Bearer " + key}
    if org:
        headers["x-opencode-org-id"] = org
    req = urllib.request.Request("https://opencode.ai/zen/go/v1/usage", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace") or "{}")
    except Exception:
        return None
    usage = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(usage, dict):
        return None

    def win(name, mins):
        w = usage.get(name)
        if not isinstance(w, dict):
            return None
        return _quota_window(_num(w.get("percent")), w.get("resetsAt"), mins)

    primary = win("rolling", 300)
    cands = [w for w in (win("weekly", 10080), win("monthly", 43200)) if w]
    secondary = max(cands, key=lambda w: w.get("used_percent", 0)) if cands else None
    out = {}
    if primary:
        out["primary"] = primary
    if secondary:
        out["secondary"] = secondary
    return out or None


def _tail_lines(path, max_lines=600, max_bytes=8 * 1024 * 1024):
    try:
        size = os.path.getsize(path)
        start = max(0, size - max_bytes)
        with open(path, "rb") as fh:
            fh.seek(start)
            raw = fh.read().decode("utf-8", "replace")
        lines = raw.splitlines()
        if start > 0 and lines:
            lines = lines[1:]  # a primeira linha pode estar cortada no meio
        return lines[-max_lines:]
    except Exception:
        return []


def read_muse_quota():
    """Cota viva do Muse via `muse usage --json` (allowance Mint: janela
    curta `window` + `weekly`). Sem custo de modelo; best-effort."""
    if not MUSE_BIN or not os.path.isfile(MUSE_BIN):
        return None
    if PROVIDER == "echo":
        return None
    try:
        proc = subprocess.run([MUSE_BIN, "usage", "--json"], capture_output=True, text=True,
                              timeout=10, stdin=subprocess.DEVNULL)
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout or "{}")
    except ValueError:
        m = re.search(r"\{.*\}", proc.stdout or "", re.S)
        if not m:
            return None
        try:
            data = json.loads(m.group(0))
        except ValueError:
            return None
    allow = data.get("allowance") if isinstance(data, dict) else None
    if not isinstance(allow, dict):
        return None

    def win(name, mins):
        w = allow.get(name)
        if not isinstance(w, dict):
            return None
        ms = _num(w.get("resetsAtMs"))
        resets_at = int(ms // 1000) if ms is not None else w.get("resetsAt")
        return _quota_window(_num(w.get("usedPercent")), resets_at, mins)

    primary = win("window", 300)
    secondary = win("weekly", 10080)
    out = {}
    if primary:
        out["primary"] = primary
    if secondary:
        out["secondary"] = secondary
    if allow.get("tier"):
        out["tier"] = str(allow["tier"])
    return out or None


def read_opencode_stats():
    """Consumo agregado de hoje do OpenCode via `opencode stats --json`
    (tokens reais somados por modelo pelo proprio CLI). Best-effort."""
    if not OPENCODE_BIN or not os.path.isfile(OPENCODE_BIN):
        return None
    try:
        proc = subprocess.run([OPENCODE_BIN, "stats", "--json", "--cost", "--models", "--days", "1"],
                              capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL,
                              cwd=WORKSPACE)
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout or "{}")
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    total = data.get("tokens") if isinstance(data.get("tokens"), dict) else {}
    models = []
    for m in data.get("models") or []:
        if not isinstance(m, dict):
            continue
        t = m.get("tokens") if isinstance(m.get("tokens"), dict) else {}
        mid = ((m.get("model") or {}).get("id") or "") if isinstance(m.get("model"), dict) else ""
        models.append({"model": str(mid), "input": _num(t.get("input")), "output": _num(t.get("output")),
                       "cost": _num(m.get("cost"))})
    out = {"input": _num(total.get("input")), "output": _num(total.get("output")),
           "reasoning": _num(total.get("reasoning")), "cost": _num(data.get("cost")),
           "sessions": _num(data.get("sessions")), "steps": _num(data.get("steps")),
           "models": models}
    return out if (out["input"] is not None or out["output"] is not None) else None


def read_codex_quota():
    """Cota do Codex pela ultima linha token_count/rate_limits do rollout
    local (~/.codex/sessions). Leitura pura de arquivo; best-effort."""
    if not CODEX_BIN or not os.path.isfile(CODEX_BIN):
        return None
    root = os.path.expanduser(os.environ.get("CODEX_HOME") or "~/.codex")
    files = glob.glob(os.path.join(root, "sessions", "**", "*.jsonl"), recursive=True)
    if not files:
        return None
    try:
        files.sort(key=os.path.getmtime)
    except Exception:
        pass
    for path in reversed(files[-25:]):
        for ln in reversed(_tail_lines(path, max_lines=1200)):
            try:
                obj = json.loads(ln)
            except Exception:
                continue
            payload = obj.get("payload") if isinstance(obj, dict) else None
            if not isinstance(payload, dict) or payload.get("type") != "token_count":
                continue
            info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
            rl = info.get("rate_limits") or payload.get("rate_limits")
            if not isinstance(rl, dict):
                continue

            def win(name, mins):
                w = rl.get(name)
                if not isinstance(w, dict):
                    return None
                used = _num(w.get("used_percent"))
                if used is None:
                    used = _num(w.get("usedPercent"))
                resets = w.get("resets_at") or w.get("resetsAt")
                return _quota_window(used, resets, mins)

            primary = win("primary", 300)
            secondary = win("secondary", 10080)
            if primary or secondary:
                out = {}
                if primary:
                    out["primary"] = primary
                if secondary:
                    out["secondary"] = secondary
                return out
            return None
    return None


def _quota_refresh_async():
    with QUOTA_LOCK:
        now = time.time()
        if QUOTA_CACHE.get("refreshing") or now - QUOTA_CACHE.get("attempt", 0) < 15:
            return
        QUOTA_CACHE["refreshing"] = True
        QUOTA_CACHE["attempt"] = now

    def _run():
        try:
            quota_snapshot(refresh=True)
        finally:
            with QUOTA_LOCK:
                QUOTA_CACHE["refreshing"] = False

    threading.Thread(target=_run, daemon=True).start()


def quota_snapshot(refresh=False):
    """Cota por backend (cache QUOTA_TTL): provedores sem leitura viva sao
    omitidos (unknown), nunca reportados como 0% usado. Cache frio/vencido
    revalida em background (stale na hora) para nao travar /v1/models."""
    if not refresh and os.environ.get("PROXY_QUOTA", "").strip().lower() in ("off", "none", "0"):
        return {"cooldowns": cooldown_snapshot()}
    now = time.time()
    with QUOTA_LOCK:
        cached, ts = dict(QUOTA_CACHE["data"]), QUOTA_CACHE["ts"]
    if cached and not refresh and now - ts < QUOTA_TTL:
        result = cached
    elif not refresh:
        _quota_refresh_async()
        result = cached
    else:
        result = {}
        try:
            agy = read_agy_quota()
            if agy:
                result["antigravity"] = {"groups": agy}
        except Exception:
            pass
        try:
            oc = read_opencode_go_quota()
            if oc:
                result["opencode-go"] = oc
        except Exception:
            pass
        try:
            mu = read_muse_quota()
            if mu:
                result["muse"] = mu
        except Exception:
            pass
        try:
            cx = read_codex_quota()
            if cx:
                result["codex"] = cx
        except Exception:
            pass
        try:
            st = read_opencode_stats()
            if st:
                result["opencode-stats"] = st
        except Exception:
            pass
        with QUOTA_LOCK:
            QUOTA_CACHE.update(ts=now, data=result, attempt=now)
    result = dict(result)
    result["cooldowns"] = cooldown_snapshot()
    return result


def _quota_sample_record(grp, detail):
    """Amostra used_percent dos buckets (futuro do pacing preditivo)."""
    if not _DB_OK or not isinstance(detail, dict):
        return
    try:
        now = time.time()
        rows = []
        for g in detail.get("groups") or []:
            if not isinstance(g, dict):
                continue
            gname = str(g.get("name") or "").lower()
            for bk in g.get("buckets") or []:
                if isinstance(bk, dict) and bk.get("used_percent") is not None:
                    rows.append((now, gname, str(bk.get("id") or ""), float(bk["used_percent"])))
        if rows:
            with _DB_LOCK:
                _DB_CONN.executemany(
                    "INSERT INTO quota_samples (ts, grp, bucket, used_percent)"
                    " VALUES (?,?,?,?)", rows)
                _DB_CONN.execute(
                    "DELETE FROM quota_samples WHERE ts < ?", (now - 30 * 86400,))
                _DB_CONN.commit()
    except Exception:
        pass


def model_quota_state(public_id, quota=None):
    """Estado de cota p/ um id: limited (cooldown) | ok (leitura viva) |
    unknown (sem fonte viva; comum nos logins por assinatura)."""
    b, l = cooldown_key_for_public(public_id)
    if cooldown_active(b, l):
        return {"state": "limited", "source": "cooldown"}
    if quota is None:
        quota = quota_snapshot()
    group = model_provider_group(public_id or "")
    if group == "antigravity" and quota.get("antigravity"):
        _quota_sample_record("antigravity", quota["antigravity"])
        return {"state": "ok", "source": "agy-usage", "detail": quota["antigravity"]}
    if group == "opencode" and quota.get("opencode-go"):
        return {"state": "ok", "source": "opencode-go", "detail": quota["opencode-go"]}
    if group == "muse" and quota.get("muse"):
        return {"state": "ok", "source": "muse-usage", "detail": quota["muse"]}
    if group == "codex" and quota.get("codex"):
        return {"state": "ok", "source": "codex-rollout", "detail": quota["codex"]}
    if group == "opencode" and quota.get("opencode-stats"):
        return {"state": "ok", "source": "opencode-stats", "detail": quota["opencode-stats"]}
    return {"state": "unknown", "source": "no-live-quota"}


def record_usage_model(public_id, backend, tokens_in, tokens_out, real=False, reported_cost_usd=None):
    """Uso por modelo: tokens reais quando a CLI/provedor devolveu `usage`
    (senao None aqui; a estimativa chars/4 continua em _stats).
    reported_cost_usd (Claude total_cost_usd) vence a estimativa quando vem."""
    if tokens_in is None and tokens_out is None and reported_cost_usd is None:
        return
    try:
        tin = int(tokens_in) if tokens_in is not None else None
    except (TypeError, ValueError):
        tin = None
    try:
        tout = int(tokens_out) if tokens_out is not None else None
    except (TypeError, ValueError):
        tout = None
    rcost = _num(reported_cost_usd)
    cost = rcost if rcost is not None else estimate_cost_usd(public_id, tin or 0, tout or 0)
    if backend and real:
        try:
            _USAGE_CTX.last = (backend or "", tin, tout, rcost)
        except Exception:
            pass
    now = time.time()
    with _USAGE_EXTRA_LOCK:
        _USAGE_EXTRA.append((now, public_id or "", backend or "", tin, tout, bool(real), cost, rcost))
        _USAGE_EXTRA[:] = [r for r in _USAGE_EXTRA if now - r[0] < 24 * 3600]


def take_last_usage(backend):
    """Consome o ultimo uso real registrado NESTA thread/requisicao p/ o
    backend dado. (None, None, None) se nada foi registrado."""
    ent = getattr(_USAGE_CTX, "last", None)
    if ent and ent[0] == (backend or ""):
        try:
            _USAGE_CTX.last = None
        except Exception:
            pass
        return ent[1], ent[2], ent[3]
    return None, None, None


def usage_snapshot():
    """Gasto de hoje por modelo/backend: tokens (reais quando houve usage
    do provedor; estimados chars/4 nos backends CLI) + USD estimado pelo
    catalogo de precos (null sem preco: assinaturas/gratis)."""
    today = time.strftime("%Y-%m-%d")

    def is_today(ts):
        return time.strftime("%Y-%m-%d", time.localtime(ts)) == today

    with _stats_lock:
        items = [s for s in _stats if is_today(s[0])]
    with _USAGE_EXTRA_LOCK:
        extra = [r for r in _USAGE_EXTRA if is_today(r[0])]
    real = {}
    for _ts, model, backend, tin, tout, is_real, _c, _rc in extra:
        if not is_real:
            continue
        e = real.setdefault((model, backend), {"input": 0, "output": 0, "n": 0, "reported_cost": None})
        e["input"] += int(tin or 0); e["output"] += int(tout or 0); e["n"] += 1
        if _rc is not None:
            e["reported_cost"] = float(_rc) if e["reported_cost"] is None else e["reported_cost"] + float(_rc)
    by_model = {}
    for _ts, ok, tok, model, saved, _ms, backend in items:
        e = by_model.setdefault((model, backend), {
            "model": model, "backend": backend, "requests": 0, "failures": 0,
            "tokens_estimated": 0, "input_tokens": None, "output_tokens": None,
            "tokens_real_requests": 0, "cost_usd": None, "cost_basis": None, "pricing": None,
            "reported_cost_usd": None})
        e["requests"] += 1
        if not ok:
            e["failures"] += 1
        r = real.get((model, backend))
        if r:
            e["input_tokens"] = r["input"]; e["output_tokens"] = r["output"]
            e["tokens_real_requests"] = r["n"]
            e["reported_cost_usd"] = r.get("reported_cost")
        else:
            e["tokens_estimated"] += tok
    for (model, backend), e in by_model.items():
        p = model_pricing(model) if model else None
        e["pricing"] = p
        if e["input_tokens"] is not None:
            if e.get("reported_cost_usd") is not None:
                e["cost_usd"] = e["reported_cost_usd"]; e["cost_basis"] = "reported"
            else:
                e["cost_usd"] = estimate_cost_usd(model, e["input_tokens"], e["output_tokens"] or 0, pricing=p)
                e["cost_basis"] = "real"
        elif p and e["tokens_estimated"]:
            e["cost_usd"] = estimate_cost_usd(model, e["tokens_estimated"], 0, pricing=p)
            e["cost_basis"] = "estimated"
    models = sorted(by_model.values(), key=lambda e: (-(e["cost_usd"] or 0), e["model"], e["backend"]))
    priced = [e["cost_usd"] for e in models if e["cost_usd"] is not None]
    real_today = [r for r in extra if r[5]]
    return {"date": today, "generated_at": time.time(),
            "totals": {"requests": len(items), "failures": sum(1 for s in items if not s[1]),
                       "tokens_estimated": sum(s[2] for s in items),
                       "tokens_saved": sum(s[4] for s in items),
                       "input_tokens_real": sum(int(r[3] or 0) for r in real_today) if real_today else None,
                       "output_tokens_real": sum(int(r[4] or 0) for r in real_today) if real_today else None,
                       "tokens_real_requests": len(real_today),
                       "cost_usd_estimated": sum(priced) if priced else None,
                       "cost_note": "USD estimado pelo catalogo de precos; null onde nao ha preco (assinaturas/gratis). Sem usage real do provedor, tokens sao estimativa chars/4."},
            "models": models, "quota": quota_snapshot(), "cooldowns": cooldown_snapshot(),
            "history": _history_summary(),
            "pricing_source": PRICES_URL, "pricing_cached_at": _PRICES_CACHE.get("ts") or None}


def compress_timeout(body_len):
    # O upstream leva ~3s/MB em logs grandes; timeout fixo de 4s anulava
    # justamente os payloads com maior ganho. Escala com o tamanho, com teto.
    mb = max(len(body_len or b""), 1) / (1024 * 1024)
    return min(COMPRESS_TIMEOUT_MAX, COMPRESS_TIMEOUT_MIN + COMPRESS_TIMEOUT_PER_MB * mb)


def compress_request(raw):
    """Manda o body bruto ao Headroom embutido no proxy-tray.
    Devolve (request_dict, tokens_economizados_estimados); em qualquer falha,
    o body original. Os tokens sao ESTIMATIVA do upstream (ver campo
    "estimator" da resposta do tray), nao contagem exata do modelo final."""
    try:
        headers = {"Content-Type": "application/json"}
        if COMPRESS_LOSSY:
            headers["X-Headroom-Lossy"] = "1"
        req = urllib.request.Request(COMPRESS_URL, data=raw, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=compress_timeout(raw)) as resp:
            out = json.loads(resp.read().decode("utf-8") or "{}")
        for b in out.get("blocks") or []:
            if isinstance(b, dict) and b.get("action") in ("compressed", "rejected", "error"):
                print(
                    f"llm-proxy: headroom {b.get('block_type')} msg={b.get('message_index')} "
                    f"{b.get('action')} strategy={b.get('strategy') or '-'} "
                    f"reason={b.get('reason') or '-'} tok={b.get('original_tokens')}->{b.get('compressed_tokens')} "
                    f"estimator={out.get('estimator')}",
                    file=sys.stderr,
                )
        if out.get("modified") and out.get("body"):
            return out["body"], int(out.get("tokens_saved") or int(out.get("tokens_before", 0)) - int(out.get("tokens_after", 0)))
        return json.loads(raw.decode("utf-8") or "{}"), 0
    except Exception as exc:
        print(f"llm-proxy: compressao indisponivel ({exc}); seguindo sem", file=sys.stderr)
        return json.loads(raw.decode("utf-8") or "{}"), 0


def stats_snapshot():
    now = time.time()
    with _stats_lock:
        items = [s for s in _stats if now - s[0] < 24 * 3600]
    with _stats_changed:
        version = _stats_version
    hourly = [0] * 24
    hourly_failures = [0] * 24
    hourly_detail = [{"requests": 0, "failures": 0, "tokens": 0, "saved": 0} for _ in range(24)]
    hourly_labels = []
    for idx in range(24):
        bucket_start = now - (23 - idx + 1) * 3600
        hourly_labels.append(time.strftime("%H:00", time.localtime(bucket_start)))
    minutely = [0] * 60
    minutely_failures = [0] * 60
    minutely_detail = [{"requests": 0, "failures": 0, "tokens": 0, "saved": 0} for _ in range(60)]
    minutely_labels = [
        time.strftime("%H:%M", time.localtime(now - (59 - idx + 1) * 60))
        for idx in range(60)
    ]
    for ts, ok_, tok, _model, saved, _ms, _backend in items:
        ago = int((now - ts) // 3600)
        if 0 <= ago < 24:
            i = 23 - ago
            hourly[i] += 1
            d = hourly_detail[i]
            d["requests"] += 1
            d["tokens"] += tok
            d["saved"] += saved
            if not ok_:
                hourly_failures[i] += 1
                d["failures"] += 1
        mago = int((now - ts) // 60)
        if 0 <= mago < 60:
            i = 59 - mago
            minutely[i] += 1
            d = minutely_detail[i]
            d["requests"] += 1
            d["tokens"] += tok
            d["saved"] += saved
            if not ok_:
                minutely_failures[i] += 1
                d["failures"] += 1
    today_str = time.strftime("%Y-%m-%d")
    today = [s for s in items if time.strftime("%Y-%m-%d", time.localtime(s[0])) == today_str]
    ok = sum(1 for s in today if s[1])
    last_model = ""
    for s in reversed(items):
        if s[3]:
            last_model = s[3]
            break
    durations = sorted(s[5] for s in today if s[5] > 0)
    avg_ms = int(sum(durations) / len(durations)) if durations else 0
    # p95: menor indice que cobre 95% das amostras (ceil), nao o maximo.
    p95_ms = int(durations[max(0, -(-len(durations) * 95 // 100) - 1)]) if durations else 0
    by_backend = {}
    for s in today:
        key = s[6] or "—"
        entry = by_backend.setdefault(key, {"requests": 0, "failures": 0, "tokens": 0})
        entry["requests"] += 1
        entry["tokens"] += s[2]
        if not s[1]:
            entry["failures"] += 1
    last_hour = [s for s in items if now - s[0] < 3600]
    return {
        "version": version,
        "now": now,
        "requests_today": len(today),
        "failures_today": len(today) - ok,
        "success_pct": int(ok * 100 / len(today)) if today else 0,
        "tokens_today": sum(s[2] for s in today),
        "tokens_saved_today": sum(s[4] for s in today),
        "last_model": last_model,
        "last_request_ts": items[-1][0] if items else 0,
        "requests_last_hour": len(last_hour),
        "failures_last_hour": sum(1 for s in last_hour if not s[1]),
        "avg_ms_today": avg_ms,
        "p95_ms_today": p95_ms,
        "by_backend": by_backend,
        "hourly": hourly,
        "hourly_failures": hourly_failures,
        "hourly_detail": hourly_detail,
        "hourly_labels": hourly_labels,
        "peak_hour": max(hourly) if hourly else 0,
        "minutely": minutely,
        "minutely_failures": minutely_failures,
        "minutely_detail": minutely_detail,
        "minutely_labels": minutely_labels,
        "peak_minute": max(minutely) if minutely else 0,
    }
def settings_snapshot():
    return {"economy_level": ECONOMY_LEVEL, "compress": COMPRESS, "compress_lossy": COMPRESS_LOSSY, "compact_history": COMPACT_HISTORY,
            "anthropic": ANTHROPIC_API, "write_mode": WRITE_MODE, "allow_write": WRITE_MODE != "readonly",
            "workspace": WORKSPACE,
            "compress_url": COMPRESS_URL, "key_required": bool(API_KEY), "api_key_file": API_KEY_FILE if API_KEY else "",
            "compress_timeout_max_s": COMPRESS_TIMEOUT_MAX,
            "prices_url": PRICES_URL, "prices_ttl_s": PRICES_TTL, "cooldown_s": BACKEND_COOLDOWN_S,
            "free_only_providers": FREE_ONLY_PROVIDERS,
            "jev": jev_status()}


def do_POST_settings(self, length):
    """POST /v1/settings {"economy_level": "original|essencial|equilibrada|maxima",
    "anthropic": bool} -> alterna em tempo real. "compress": bool legado
    continua aceito (false -> original; true -> equilibrada se estava em original)."""
    global ANTHROPIC_API, WRITE_MODE, JEV_MODE
    try:
        data = json.loads(self.rfile.read(length) or b"{}")
    except ValueError:
        return self.send_error_json(400, "json invalido", "invalid_request_error")
    if "economy_level" in data:
        lvl = _normalize_economy(data["economy_level"])
        if lvl is None:
            return self.send_error_json(400, "economy_level invalido: use original, essencial, equilibrada ou maxima", "invalid_request_error")
        _apply_economy_level(lvl)
    elif "compress" in data:
        if not data["compress"]:
            _apply_economy_level("original")
        elif ECONOMY_LEVEL == "original":
            _apply_economy_level("equilibrada")
    if "write_mode" in data or "allow_write" in data:
        wm = _normalize_write_mode(data.get("write_mode", data.get("allow_write")))
        if wm is None:
            return self.send_error_json(400, "write_mode invalido: use workspace ou readonly", "invalid_request_error")
        WRITE_MODE = wm
    if "anthropic" in data:
        ANTHROPIC_API = bool(data["anthropic"])
    jev_in = data.get("jev") if isinstance(data.get("jev"), dict) else {}
    _jev_mode_present = "jev_mode" in data or "mode" in jev_in
    _jev_key_present = "jev_key" in data or "jev_api_key" in data or "key" in jev_in
    _had_jev_key = bool(jev_api_key())
    if _jev_mode_present:
        _jm = _normalize_jev_mode(data.get("jev_mode", jev_in.get("mode")))
        if _jm is None:
            return self.send_error_json(400, "jev_mode invalido: use off, shadow ou on", "invalid_request_error")
        JEV_MODE = _jm
    if _jev_key_present:
        _jk = data.get("jev_key", data.get("jev_api_key", jev_in.get("key")))
        if _jk is not None and not isinstance(_jk, str):
            return self.send_error_json(400, "jev_key invalida", "invalid_request_error")
        try:
            set_jev_api_key(_jk or "")
        except ValueError:
            return self.send_error_json(400, "jev_key invalida", "invalid_request_error")
        if not _jev_mode_present:
            if (_jk or "").strip() and not _had_jev_key:
                JEV_MODE = "on"  # primeira chave valida -> ativa sozinho
            elif not (_jk or "").strip():
                JEV_MODE = "off"  # sem chave, roteador nao tem o que fazer
    return self.send_json(200, settings_snapshot())



def _read_providers_entries():
    entries = {}
    for name_raw, entry in _load_providers_file():
        parsed = _provider_entry(name_raw, entry)
        if parsed:
            entries[parsed[0]] = parsed[1]
    return entries


def _write_providers_entries(entries):
    if os.environ.get("PROXY_PROVIDERS_FILE", "").strip().lower() in ("off", "none", "0"):
        raise ValueError("providers.json esta desligado (PROXY_PROVIDERS_FILE=off)")
    payload = {"providers": [{"name": name, **cfg} for name, cfg in entries.items()]}
    parent = os.path.dirname(PROVIDERS_FILE)
    if parent:
        os.makedirs(parent, mode=0o700, exist_ok=True)
    tmp_path = os.path.join(parent or ".", f".providers.json.{os.getpid()}.tmp")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    os.replace(tmp_path, PROVIDERS_FILE)
    try:
        os.chmod(PROVIDERS_FILE, 0o600)
    except OSError:
        pass


def upsert_provider(entry_raw):
    if not isinstance(entry_raw, dict):
        raise ValueError("provider invalido")
    raw_name = str(entry_raw.get("name") or entry_raw.get("id") or entry_raw.get("provider") or "").strip().lower()
    # upsert parcial (ex.: UI envia so nome+api_key p/ editar key no card):
    # mescla com o cadastro existente antes de validar.
    if entry_raw.get("base_url") is None and raw_name:
        entries = _read_providers_entries()
        if raw_name in entries:
            merged = dict(entries[raw_name])
            merged["name"] = raw_name
            for key in ("base_url", "key_env", "api_key", "label", "timeout"):
                v = entry_raw.get(key)
                if v not in (None, ""):
                    merged[key] = v
            entry_raw = merged
    parsed = _provider_entry(entry_raw.get("name") or entry_raw.get("id") or entry_raw.get("provider"), entry_raw)
    if not parsed:
        raise ValueError("provedor invalido (confira nome e base_url; o motivo esta no log do proxy)")
    name, cfg = parsed
    entries = _read_providers_entries()
    # MERGE, nao substituicao: preserva campos especiais do cadastro
    # (only_models, anonymous_free_only, sync_free_live, nota, etc.) que o
    # formulario da UI nao envia. Campos enviados prevalecem; key vazia
    # mantem a existente (editar o card sem digitar key nao apaga a chave).
    prev = entries.get(name) or {}
    merged = dict(prev)
    for key in ("base_url", "label", "timeout", "models"):
        if key in cfg and cfg[key] not in (None, "", []):
            merged[key] = cfg[key]
    if cfg.get("key_env"):
        merged["key_env"] = cfg["key_env"]
    if cfg.get("api_key"):
        merged["api_key"] = cfg["api_key"]
    merged["label"] = cfg.get("label") or prev.get("label") or name
    entries[name] = merged
    _write_providers_entries(entries)
    _refresh_provider_registry(force=True)
    return {"name": name, "label": cfg["label"], "base_url": cfg["base_url"],
            "configured": provider_configured(name), "models": cfg["models"]}


def remove_provider(name_raw):
    name = str(name_raw or "").strip().lower()
    if not _PROVIDER_NAME_RE.match(name) or name in _RESERVED_PROVIDER_NAMES:
        raise ValueError("nome de provedor invalido")
    entries = _read_providers_entries()
    if name not in entries:
        raise KeyError(name)
    del entries[name]
    _write_providers_entries(entries)
    _refresh_provider_registry(force=True)
    return {"name": name}


def fetch_provider(name_raw):
    """Busca ao vivo os modelos de UM provedor cadastrado (ignora o cache
    de 60s). Devolve resumo sem segredo: ok = provedor respondeu."""
    _refresh_provider_registry()
    name = str(name_raw or "").strip().lower()
    if not _PROVIDER_NAME_RE.match(name) or name in _RESERVED_PROVIDER_NAMES:
        raise ValueError("nome de provedor invalido")
    if name not in OPENAI_COMPAT_PROVIDERS:
        raise KeyError(name)
    configured = provider_configured(name)
    ids, responded = _fetch_provider_models(name, refresh=True)
    prefixed = [f"{name}/{mid}" for mid in ids]
    return {"name": name, "ok": bool(configured and responded),
            "configured": configured, "models": prefixed, "count": len(prefixed)}


def do_POST_providers(self, length):
    """POST /v1/providers {"action":"upsert","provider":{...}},
    {"action":"delete","name":"..."} ou {"action":"fetch","name":"..."}
    (fetch = busca ao vivo dos modelos daquele provedor, sem cache)."""
    try:
        data = json.loads(self.rfile.read(length) or b"{}")
    except ValueError:
        return self.send_error_json(400, "json invalido", "invalid_request_error")
    if not isinstance(data, dict):
        return self.send_error_json(400, "pedido invalido", "invalid_request_error")
    action = str(data.get("action") or "upsert").strip().lower()
    try:
        if action == "delete":
            raw_name = data.get("name")
            if not raw_name and isinstance(data.get("provider"), dict):
                raw_name = data["provider"].get("name")
            summary = remove_provider(raw_name)
        elif action == "fetch":
            raw_name = data.get("name")
            if not raw_name and isinstance(data.get("provider"), dict):
                raw_name = data["provider"].get("name")
            summary = fetch_provider(raw_name)
        elif action == "upsert":
            entry = data.get("provider") if isinstance(data.get("provider"), dict) else data
            summary = upsert_provider(entry)
        else:
            return self.send_error_json(400, "action invalida: use upsert ou delete", "invalid_request_error")
    except KeyError:
        return self.send_error_json(404, "provedor nao esta no providers.json (se veio de PROXY_PROVIDER_*, remova a variavel de ambiente)", "invalid_request_error")
    except ValueError as exc:
        return self.send_error_json(400, str(exc), "invalid_request_error")
    return self.send_json(200, {"ok": True, "provider": summary})

def request_log_snapshot(limit=50):
    return history_snapshot(limit=limit)

def _has_json_key(path, key):
    try:
        with open(os.path.expanduser(path)) as fh:
            data = json.load(fh)
        return isinstance(data, dict) and bool(data.get(key))
    except Exception:
        return False


def login_state(name):
    """Heuristica de "logado" por ferramenta, olhando onde cada CLI guarda a credencial."""
    home = os.path.expanduser("~")
    try:
        if name == "muse":
            with open(f"{home}/.config/muse/auth.json") as fh:
                data = json.load(fh)
            providers = data.get("providers") or {}
            return any(isinstance(v, dict) and v.get("user_email") for v in providers.values())
        if name == "antigravity":
            if AGY_BIN:  # CLI oficial: login proprio (`agy login`)
                # v2.30+: credenciais ficam no keyring; o JSON legado nem
                # existe mais. Detecao oficial: `agy login --status` (cache 5min).
                if _agy_login_status_cache()["until"] > time.time():
                    return _agy_login_status_cache()["ok"]
                try:
                    ok = os.system(f"'{AGY_BIN}' login --status >/dev/null 2>&1") == 0
                except Exception:
                    ok = False
                _agy_login_status_cache().update(ok=ok, until=time.time() + 300)
                return ok or _has_json_key("~/.gemini/antigravity/cli_auth.json", "token") or os.path.isdir(
                    os.path.expanduser("~/.config/agy"))
            # sem CLI: logado = o app esta aberto com o hub ativo (o login fica dentro do app)
            return agy_hub() is not None
        if name == "opencode":
            with open(f"{home}/.local/share/opencode/auth.json") as fh:
                return any(bool(v) for v in json.load(fh).values())
        if name == "codex":
            return _has_json_key(f"{home}/.codex/auth.json", "tokens") or _has_json_key(f"{home}/.codex/auth.json", "OPENAI_API_KEY")
        if name == "claude":
            # macOS guarda no Keychain; a presenca do item generico basta como sinal
            proc = subprocess.run(["/usr/bin/security", "find-generic-password", "-s", "Claude Code-credentials"],
                                  capture_output=True, text=True, stdin=subprocess.DEVNULL)
            if proc.returncode == 0:
                return True
            return _has_json_key(f"{home}/.claude/.credentials.json", "claudeAiOauth")
    except Exception:
        return False
    return False


# --- Antigravity (IDE agentic da Google) -------------------------------------
# Nao ha CLI de prompt: usamos o language_server que o app sobe (hub) pela API
# interna `agentapi new-conversation` e lemos a resposta com
# ConvertTrajectoryToMarkdown. Exige o Antigravity aberto e logado.
AGY_BIN = (os.environ.get("AGY_BIN") or shutil.which("agy")
           or (os.path.expanduser("~/.gemini/bin/agy") if os.path.isfile(os.path.expanduser("~/.gemini/bin/agy")) else ""))
ANTIGRAVITY_APP = os.environ.get("ANTIGRAVITY_APP", "/Applications/Antigravity.app")
ANTIGRAVITY_LS = os.path.join(ANTIGRAVITY_APP, "Contents", "Resources", "bin", "language_server")
ANTIGRAVITY_DAEMON = os.path.expanduser("~/.gemini/antigravity/daemon")
ANTIGRAVITY_FALLBACK_MODELS = ["flash", "flash-lite", "pro"]
# apelidos curtos aceitos pelo agentapi; qualquer outro id e repassado como model_id
ANTIGRAVITY_ALIASES = {"flash-lite": "flash_lite", "flash_lite": "flash_lite", "flash": "flash", "pro": "pro"}
_agy_models_cache = {"ts": 0.0, "models": []}


def agy_hub():
    """(host:port, csrf) do hub do Antigravity, ou None se o app nao esta aberto."""
    if not os.path.isdir(ANTIGRAVITY_DAEMON):
        return None
    hubs = []
    for name in os.listdir(ANTIGRAVITY_DAEMON):
        if name.startswith("hub_") and name.endswith(".json"):
            path = os.path.join(ANTIGRAVITY_DAEMON, name)
            try:
                with open(path) as fh:
                    data = json.load(fh)
                port = int(data.get("httpPort") or 0)
                if port:
                    hubs.append((os.path.getmtime(path), port, data.get("csrfToken") or ""))
            except Exception:
                continue
    if not hubs:
        return None
    _, port, csrf = max(hubs)
    return f"127.0.0.1:{port}", csrf


def agy_rpc(method, body, timeout=10):
    """Chamada Connect (JSON) ao language server. Devolve {} se o hub nao responde."""
    hub = agy_hub()
    if not hub:
        return {}
    addr, csrf = hub
    req = urllib.request.Request(
        f"http://{addr}/exa.language_server_pb.LanguageServerService/{method}",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "cli-proxy/1.0", "x-codeium-csrf-token": csrf},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8") or "{}")
    except Exception:
        return {}


def agy_models():
    """Ids reais do catalogo do Antigravity (cache de 10 min); lista curta se o app esta fechado."""
    if time.time() - _agy_models_cache["ts"] < 600 and _agy_models_cache["models"]:
        return list(_agy_models_cache["models"])
    found = []

    def walk(node):
        if isinstance(node, dict):
            mid = node.get("modelId")
            if isinstance(mid, str) and mid and mid not in found:
                found.append(mid)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(agy_rpc("GetCascadeModelConfigData", {}))
    if found:
        _agy_models_cache.update(ts=time.time(), models=found)
        return list(found)
    # SEM FALLBACK: listar modelos inexistentes gerava falha garantida.
    # Hub fechado = Antigravity sai do catalogo ate o hub trazer a lista real.
    _agy_models_cache.update(ts=time.time(), models=[])
    return []


def agy_wait_hub(seconds=40):
    """Abre o Antigravity se preciso e espera o hub aparecer."""
    if agy_hub():
        return True
    if os.path.isdir(ANTIGRAVITY_APP):
        subprocess.run(["/usr/bin/open", "-a", ANTIGRAVITY_APP], capture_output=True, stdin=subprocess.DEVNULL)
        deadline = time.time() + seconds
        while time.time() < deadline:
            time.sleep(2)
            if agy_hub():
                time.sleep(3)  # deixa o hub terminar de inicializar
                return True
    return False


def _first_text(data):
    """Primeiro texto util de uma resposta JSON do agy (formato pode variar por versao)."""
    if isinstance(data, str):
        return data.strip()
    if isinstance(data, dict):
        for key in ("response", "output", "text", "result", "content", "answer", "message"):
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        for value in data.values():
            found = _first_text(value)
            if found:
                return found
    if isinstance(data, list):
        for item in data:
            found = _first_text(item)
            if found:
                return found
    return ""


def _agy_usage_from_obj(obj):
    """Tokens reais do JSON do `agy -p --output-format json` (chaves variam).

    Retorna (input, output) ou (None, None). Aceita usage aninhado ou
    campos soltos; sem input, soma cache_read + cache_creation."""
    if not isinstance(obj, dict):
        return None, None

    def pick(d, keys):
        for k in keys:
            v = _num(d.get(k))
            if v is not None:
                return int(v)
        return None

    in_keys = ("input_tokens", "inputTokens", "prompt_tokens", "promptTokens")
    out_keys = ("output_tokens", "outputTokens", "completion_tokens", "completionTokens")
    cands = [obj]
    for k in ("usage", "result"):
        if isinstance(obj.get(k), dict):
            cands.append(obj[k])
    for src in cands:
        tin = pick(src, in_keys)
        tout = pick(src, out_keys)
        if tin is None:
            c = pick(src, ("cache_read_input_tokens", "cacheReadInputTokens", "cached_read_tokens", "cachedReadTokens"))
            cw = pick(src, ("cache_creation_input_tokens", "cacheCreationInputTokens", "cache_write_tokens",
                            "cacheWriteTokens", "cached_write_tokens", "cachedWriteTokens"))
            if c is not None or cw is not None:
                tin = int(c or 0) + int(cw or 0)
        if tin is not None or tout is not None:
            return tin, tout
    return None, None


def _agy_usage_label(model_arg):
    mid = str(model_arg or "").strip()
    if mid:
        return mid if mid.startswith("antigravity/") else f"antigravity/{mid}"
    return "antigravity/flash"


def _agy_model_value(model_arg):
    # Alias curto (flash/flash-lite/pro) nao e id do catalogo do agy:
    # omitir --model (padrao da conta). Id real do `agy models` passa direto.
    if not model_arg:
        return None
    mapped = ANTIGRAVITY_ALIASES.get(model_arg, model_arg)
    if mapped in ("flash", "flash_lite", "pro"):
        return None
    return mapped


def _agy_args(model_arg, prompt, write_mode=None, model_flag="--model"):
    args = [AGY_BIN, "-p", prompt, "--output-format", "json",
            "--mode", "auto" if _mode_or_global(write_mode) == "workspace" else "plan"]
    if _mode_or_global(write_mode) == "workspace":
        args += ["--dangerously-skip-permissions"]  # headless nao tem quem aprove
    value = _agy_model_value(model_arg)
    if value:
        args += [model_flag, value]
    return args


def run_agy_cli(model_arg, prompt, write_mode=None, workspace=None, usage_label=None):
    """Caminho oficial: CLI `agy` (headless). Exige `agy login` feito uma vez.

    O agy atual so aceita --model (nao -m); versoes antigas aceitavam -m,
    entao se a flag for rejeitada tentamos a outra uma unica vez."""
    args = _agy_args(model_arg, prompt, write_mode=write_mode)
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=TIMEOUT,
                              stdin=subprocess.DEVNULL, cwd=workspace or WORKSPACE)
    except FileNotFoundError:
        raise MuseError("agy CLI nao encontrado (defina AGY_BIN)")
    except subprocess.TimeoutExpired:
        raise MuseError(f"agy demorou mais de {TIMEOUT}s e foi interrompido")
    if proc.returncode != 0:
        err_txt = ((proc.stderr or "") + (proc.stdout or "")).lower()
        if "--model" in args and ("flags provided but not defined: --model" in err_txt
                                  or "unknown flag" in err_txt):
            try:
                proc = subprocess.run(_agy_args(model_arg, prompt, write_mode=write_mode, model_flag="-m"),
                                      capture_output=True, text=True, timeout=TIMEOUT,
                                      stdin=subprocess.DEVNULL, cwd=workspace or WORKSPACE)
            except subprocess.TimeoutExpired:
                raise MuseError(f"agy demorou mais de {TIMEOUT}s e foi interrompido")
    if proc.returncode != 0:
        raise backend_error("antigravity (agy)", proc)
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        return proc.stdout.strip()
    _tin, _tout = _agy_usage_from_obj(data)
    record_usage_model(usage_label or _agy_usage_label(model_arg), "antigravity", _tin, _tout, real=True)
    return _first_text(data) or proc.stdout.strip()


def run_antigravity(model_arg, prompt, write_mode=None, workspace=None, usage_label=None):
    """Antigravity: CLI oficial `agy` se instalado; senao o app aberto via agentapi.
    O fallback agentapi nao expoe flag de modo: vale o padrao do app aberto."""
    if AGY_BIN:
        return run_agy_cli(model_arg, prompt, write_mode=write_mode, workspace=workspace, usage_label=usage_label)
    if not os.path.isfile(ANTIGRAVITY_LS):
        raise MuseError("Antigravity nao encontrado em " + ANTIGRAVITY_APP)
    if not agy_wait_hub():
        raise MuseError("Antigravity nao abriu (hub do language server nao apareceu)")
    addr, csrf = agy_hub()
    env = dict(os.environ, ANTIGRAVITY_LS_ADDRESS=addr, ANTIGRAVITY_CSRF_TOKEN=csrf)
    model = ANTIGRAVITY_ALIASES.get(model_arg or "flash", model_arg or "flash")
    try:
        proc = subprocess.run([ANTIGRAVITY_LS, "agentapi", "new-conversation", f"--model={model}",
                               "--title=CLI Proxy", prompt],
                              capture_output=True, text=True, timeout=60, env=env, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise MuseError("Antigravity demorou para aceitar a conversa")
    try:
        data = json.loads(proc.stdout or "{}")
    except ValueError:
        data = {}
    if data.get("error"):
        raise MuseError(f"Antigravity falhou: {str(data['error'])[:300]}")
    cid = ((data.get("response") or {}).get("newConversation") or {}).get("conversationId")
    if not cid:
        raise MuseError("Antigravity nao devolveu o id da conversa")
    # A conversa roda no app; a resposta chega pelo markdown da trajectory.
    deadline = time.time() + TIMEOUT
    last, stable = "", 0
    while time.time() < deadline:
        time.sleep(1.0)
        md = agy_rpc("ConvertTrajectoryToMarkdown", {"conversationId": cid}).get("markdown", "")
        answer = planner_answer(md)
        if answer and answer == last:
            stable += 1
            if stable >= 2:
                return answer.strip()
        else:
            stable = 0
        last = answer
    raise MuseError(f"Antigravity nao respondeu em {TIMEOUT}s")


def planner_answer(markdown):
    """Texto da ultima resposta do planner (depois do ultimo '### Planner Response')."""
    marker = "### Planner Response"
    idx = markdown.rfind(marker)
    if idx < 0:
        return ""
    answer = markdown[idx + len(marker):]
    # corta a proxima secao (### ...), se houver
    nxt = answer.find("\n### ")
    return (answer[:nxt] if nxt >= 0 else answer).strip()


# --- Provedores HTTP OpenAI-compatible genericos (cadastro do operador) -------
# NENHUM provedor vem embutido: voce cadastra qualquer endpoint compativel
# com OpenAI em ~/.config/cli-proxy/providers.json (ou PROXY_PROVIDERS_FILE)
# e/ou por variaveis PROXY_PROVIDER_<NOME>_BASE_URL (+ _KEY_ENV/_API_KEY).
# A base_url e SEMPRE a configurada (nunca a do pedido: SSRF/vazamento de
# chave). Provedor cuja chave configurada estiver ausente fica fora de
# /v1/models e do roteamento (cai para o fallback OpenCode existente).
# Recarrega sozinho quando o arquivo muda (mtime) — sem reiniciar o proxy.
PROVIDERS_FILE = os.path.expanduser(
    os.environ.get("PROXY_PROVIDERS_FILE", "~/.config/cli-proxy/providers.json"))
_RESERVED_PROVIDER_NAMES = {"muse", "antigravity", "opencode", "codex", "claude", "jev", "auto"}
_PROVIDER_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
OPENAI_COMPAT_PROVIDERS = {}  # nome -> cfg (mutado no reload; referencias vivem)
_PROVIDER_MODELS_CACHE = {}  # nome -> {"ts", "ids", "ok"}
_PROVIDER_MODELS_LOCK = threading.Lock()
_PROVIDER_REGISTRY_LOCK = threading.Lock()
# Provedores PADRAO embutidos para distribuicao: anonimos funcionam de
# cara; os com key_env ativam quando o usuario cadastrar a key. NUNCA
# incluem segredos — providers.json pessoal nunca e embutido.
DEFAULT_PROVIDERS = [
    {"name": "kilo", "base_url": "https://ai-gateway.kilo.ai/api/v1",
     "anonymous_free_only": True,
     "models": ["kilo-auto/free", "upstage/solar-mini-4-5-free",
                "scaledown/toolcall:free", "recursive/flint-v1.1:free",
                "nvidia/nemotron-3.5-lightning:free", "openrouter/free"],
     "nota": "Anonimo: 100 req/h por IP. Catalogo sincronizado ao vivo (so free disponiveis)."},
    {"name": "pollinations", "base_url": "https://text.pollinations.ai/openai",
     "anonymous_free_only": True, "only_models": True, "models": ["openai"],
     "nota": "Anonimo: 1 resposta/45s. Uso manual/emergencia (fora do Jev)."},
    {"name": "openrouter", "base_url": "https://openrouter.ai/api/v1",
     "key_env": "OPENROUTER_API_KEY", "sync_free_live": True, "timeout": 120,
     "nota": "Key gratis em openrouter.ai/keys."},
    {"name": "groq", "base_url": "https://api.groq.com/openai/v1",
     "key_env": "GROQ_API_KEY", "free_tier": True, "timeout": 60,
     "nota": "Key gratis em console.groq.com. Free tier por rate limit."},
    {"name": "vercel", "base_url": "https://ai-gateway.vercel.sh/v1",
     "key_env": "VERCEL_AI_GATEWAY_KEY", "sync_free_live": True, "timeout": 120,
     "nota": "Key em vercel.com -> AI Gateway. sync_free_live: so os $0 entram."},
    {"name": "deepseek", "base_url": "https://api.deepseek.com",
     "key_env": "DEEPSEEK_API_KEY",
     "nota": "Pre-pago; pacing mensal por USD no plans.json."},
    {"name": "mistral", "base_url": "https://api.mistral.ai/v1",
     "key_env": "MISTRAL_API_KEY",
     "nota": "Free tier com rate limits; prompts podem treinar modelos."},
]

_PROVIDER_REGISTRY_SIG = None
PROVIDER_MODELS_TTL = 60


def _norm_base_url(raw):
    text = str(raw or "").strip()
    if not text or any(ch.isspace() or ord(ch) < 32 for ch in text):
        return None
    trimmed = text.rstrip("/")
    for suffix in ("/chat/completions", "/models"):
        if trimmed.endswith(suffix):
            trimmed = trimmed[: -len(suffix)].rstrip("/")
            break
    parsed = urllib.parse.urlparse(trimmed)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.username or parsed.password:
        return None
    return trimmed


def _norm_timeout(raw, default=10):
    try:
        value = int(float(raw))
    except (TypeError, ValueError):
        return default
    return max(1, min(120, value))


def _provider_entry(name_raw, entry):
    """Normaliza uma entrada de cadastro; None se invalida (log sem segredo)."""
    name = str(name_raw or "").strip().lower()
    if not _PROVIDER_NAME_RE.match(name):
        print(f"llm-proxy: provedor ignorado (nome invalido): {name!r}", file=sys.stderr)
        return None
    if name in _RESERVED_PROVIDER_NAMES:
        print(f"llm-proxy: provedor {name} ignorado (nome reservado aos backends CLI)", file=sys.stderr)
        return None
    if not isinstance(entry, dict):
        print(f"llm-proxy: provedor {name} ignorado (entrada nao e objeto)", file=sys.stderr)
        return None
    base_url = _norm_base_url(entry.get("base_url") or entry.get("baseUrl") or entry.get("api_base") or entry.get("url"))
    if not base_url:
        print(f"llm-proxy: provedor {name} ignorado (base_url invalida)", file=sys.stderr)
        return None
    static_models = []
    for mid in entry.get("models") or []:
        if isinstance(mid, str) and mid.strip() and mid.strip() not in static_models:
            static_models.append(mid.strip())
    return name, {
        "base_url": base_url,
        "key_env": str(entry.get("key_env") or entry.get("keyEnv") or entry.get("api_key_env") or "").strip() or None,
        "api_key": str(entry.get("api_key") or "").strip(),
        "timeout": _norm_timeout(entry.get("timeout"), 10),
        "label": str(entry.get("label") or name).strip() or name,
        "models": static_models,
        "only_models": bool(entry.get("only_models")),
        "anonymous_free_only": bool(entry.get("anonymous_free_only")),
        "sync_free_live": bool(entry.get("sync_free_live")),
        "free_tier": bool(entry.get("free_tier")),
    }


def _load_providers_file():
    if os.environ.get("PROXY_PROVIDERS_FILE", "").strip().lower() in ("off", "none", "0"):
        return []
    try:
        with open(PROVIDERS_FILE, encoding="utf-8") as fh:
            payload = json.load(fh)
    except FileNotFoundError:
        return []
    except Exception as exc:
        print(f"llm-proxy: providers.json invalido ({type(exc).__name__}); ignorando arquivo", file=sys.stderr)
        return []
    if isinstance(payload, dict):
        items = payload.get("providers") or []
    elif isinstance(payload, list):
        items = payload
    else:
        return []
    if isinstance(items, dict):
        return [(k, v) for k, v in items.items()]
    out = []
    for entry in items:
        if isinstance(entry, dict):
            out.append((entry.get("name") or entry.get("id") or entry.get("provider"), entry))
    return out


def _env_provider_entries():
    out = {}
    prefix = "PROXY_PROVIDER_"
    for env_name in list(os.environ):
        m = re.match(r"^PROXY_PROVIDER_([A-Z0-9_]+)_BASE_URL$", env_name)
        if not m:
            continue
        token = m.group(1)
        name = token.lower()
        entry = {"base_url": os.environ.get(env_name, "")}
        key_env = os.environ.get(f"{prefix}{token}_KEY_ENV", "").strip()
        if key_env:
            entry["key_env"] = key_env
        direct_key = os.environ.get(f"{prefix}{token}_API_KEY", "").strip()
        if direct_key:
            entry["api_key"] = direct_key
        timeout = os.environ.get(f"{prefix}{token}_TIMEOUT", "").strip()
        if timeout:
            entry["timeout"] = timeout
        label = os.environ.get(f"{prefix}{token}_LABEL", "").strip()
        if label:
            entry["label"] = label
        out[name] = entry
    return out


def _registry_signature():
    try:
        st = os.stat(PROVIDERS_FILE)
        file_sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        file_sig = None
    relevant = sorted((k, v) for k, v in os.environ.items() if k.startswith("PROXY_PROVIDER_"))
    env_fp = hashlib.sha256(repr(relevant).encode()).hexdigest()[:16] if relevant else ""
    return (file_sig, env_fp)


def _refresh_provider_registry(force=False):
    """Recarrega providers.json + PROXY_PROVIDER_* se mudaram. Devolve o dict."""
    global _PROVIDER_REGISTRY_SIG
    sig = _registry_signature()
    if not force and sig == _PROVIDER_REGISTRY_SIG:
        return OPENAI_COMPAT_PROVIDERS
    with _PROVIDER_REGISTRY_LOCK:
        sig = _registry_signature()
        if not force and sig == _PROVIDER_REGISTRY_SIG:
            return OPENAI_COMPAT_PROVIDERS
        merged = {}
        try:
            if not os.path.isfile(PROVIDERS_FILE):
                parent = os.path.dirname(PROVIDERS_FILE)
                if parent:
                    os.makedirs(parent, mode=0o700, exist_ok=True)
                with open(PROVIDERS_FILE, "w", encoding="utf-8") as fh:
                    json.dump({"providers": DEFAULT_PROVIDERS}, fh, indent=2, ensure_ascii=False)
                try:
                    os.chmod(PROVIDERS_FILE, 0o600)
                except OSError:
                    pass
                print("llm-proxy: providers.json padrao materializado (1a execucao)", file=sys.stderr)
        except Exception:
            pass
        for name_raw, entry in _load_providers_file():
            parsed = _provider_entry(name_raw, entry)
            if parsed:
                merged[parsed[0]] = parsed[1]
        for name, entry in _env_provider_entries().items():
            parsed = _provider_entry(name, entry)
            if parsed:
                pname, pcfg = parsed
                base = dict(merged.get(pname, {}))
                base["base_url"] = pcfg["base_url"]
                if pcfg.get("key_env"):
                    base["key_env"] = pcfg["key_env"]
                if pcfg.get("api_key"):
                    base["api_key"] = pcfg["api_key"]
                if pcfg.get("models"):
                    base["models"] = pcfg["models"]
                if "timeout" in entry:
                    base["timeout"] = pcfg["timeout"]
                if entry.get("label"):
                    base["label"] = pcfg["label"]
                base.setdefault("label", pcfg.get("label") or pname)
                base.setdefault("models", [])
                merged[pname] = base
        changed = merged != OPENAI_COMPAT_PROVIDERS
        OPENAI_COMPAT_PROVIDERS.clear()
        OPENAI_COMPAT_PROVIDERS.update(merged)
        _PROVIDER_REGISTRY_SIG = sig
        if changed:
            with _PROVIDER_MODELS_LOCK:
                _PROVIDER_MODELS_CACHE.clear()
            print(f"llm-proxy: provedores OpenAI-compatible cadastrados: {sorted(merged) or '(nenhum)'}", file=sys.stderr)
        return OPENAI_COMPAT_PROVIDERS


def provider_api_key(name):
    cfg = OPENAI_COMPAT_PROVIDERS.get(name) or {}
    direct = str(cfg.get("api_key") or "").strip()
    if direct:
        return direct
    env_name = cfg.get("key_env")
    return os.environ.get(env_name, "").strip() if env_name else ""


_AGY_LOGIN_CACHE = {"ok": False, "until": 0}


def _agy_login_status_cache():
    return _AGY_LOGIN_CACHE


def provider_configured(name):
    _refresh_provider_registry()
    cfg = OPENAI_COMPAT_PROVIDERS.get(name)
    if not cfg:
        return False
    return cfg.get("key_env") is None and not cfg.get("api_key") or bool(provider_api_key(name))



def _normalize_pricing_fields(raw):
    # Normaliza precos vindos de /models de provedores (formatos variam):
    # aceita dict aninhado (pricing/cost) ou campos soltos, por milhao de
    # tokens; chave com per_token e convertida. None se nao der p/ ler.
    if not isinstance(raw, dict):
        return None
    if raw.get("free") is True or str(raw.get("pricing_tier") or raw.get("tier") or "").lower() == "free":
        return {"input": 0.0, "output": 0.0, "cached": 0.0, "cache_write": 0.0, "source": "provider"}

    def pick(keys):
        for k in keys:
            if k in raw:
                v = _num(raw.get(k))
                if v is not None:
                    if "per_token" in k or "pertoken" in k.replace("_", ""):
                        v = v * 1_000_000
                    return v
        return None

    inp = pick(("input", "input_price", "input_per_million", "inputPerMillion", "input_price_per_million",
                "prompt_price", "prompt_per_token", "price_input"))
    outp = pick(("output", "output_price", "output_per_million", "outputPerMillion", "output_price_per_million",
                 "completion_price", "completion_per_token", "price_output"))
    if inp is None and outp is None:
        return None
    return {"input": inp, "output": outp,
            "cached": pick(("cache_read", "cached", "cache_read_price", "cacheRead")),
            "cache_write": pick(("cache_write", "cache_write_price", "cacheWrite")),
            "source": "provider"}


def _provider_item_pricing(item):
    if not isinstance(item, dict):
        return None
    if item.get("free") is True:
        return {"input": 0.0, "output": 0.0, "cached": 0.0, "cache_write": 0.0, "source": "provider"}
    for key in ("pricing", "cost", "price", "rates"):
        v = item.get(key)
        if isinstance(v, dict):
            got = _normalize_pricing_fields(v)
            if got is not None:
                return got
    flat = {k: v for k, v in item.items()
            if any(t in k.lower() for t in ("price", "cost"))}
    if flat:
        got = _normalize_pricing_fields(flat)
        if got is not None:
            return got
    return None


def _provider_reported_pricing(public_id):
    # Preco que o proprio provedor declarou em GET /models (cacheado na
    # busca de modelos). None se o provedor nao declarou nada.
    mid = str(public_id or "").strip()
    if "/" not in mid:
        return None
    prefix, rest = mid.split("/", 1)
    with _PROVIDER_MODELS_LOCK:
        hit = _PROVIDER_MODELS_CACHE.get(prefix)
    if not hit:
        return None
    reported = hit.get("pricing") or {}
    got = reported.get(rest) or reported.get(rest.rsplit("/", 1)[-1])
    return dict(got) if isinstance(got, dict) else None



def _pricing_is_free(pricing):
    return (pricing is not None and pricing.get("input") is not None
            and float(pricing.get("input") or 0) == 0
            and (pricing.get("output") is None or float(pricing.get("output") or 0) == 0))


def _pricing_is_paid(pricing):
    if pricing is None:
        return False
    return any((_num(pricing.get(k)) or 0) > 0 for k in ("input", "output"))


def _filter_paid_models(name, ids, reported, static_ids):
    # Filtro de provedor gratuito (automatico, sem lista manual de nomes):
    # se o provedor tem AO MENOS UM modelo gratuito confirmado — preco
    # zero no catalogo vivo ou declarado no /models, ou sufixo -free —
    # ficam SOMENTE os gratuitos confirmados (+ modelos fixos do
    # cadastro). Pagos confirmados e nao confirmados saem no fetch, para
    # nao entrarem no catalogo nem nas candidaturas do roteador. Sem
    # gratuito confirmado, nao filtra nada (provedor pago continua
    # oferecendo tudo). Preco resolvido: declarado no /models primeiro,
    # depois catalogo vivo. Retorna (ids_mantidos, removidos).
    if not FREE_ONLY_PROVIDERS:
        return list(ids), []
    static_set = set(static_ids or [])
    if fetch_price_catalog() is None:
        fetch_price_catalog(refresh=True)  # catalogo frio: busca sincrona 1x
    resolved = {}
    free_set = set()
    for mid in ids:
        pr = reported.get(mid) if reported else None
        if pr is None:
            try:
                pr = model_pricing(f"{name}/{mid}")
            except Exception:
                pr = None
        resolved[mid] = pr
        if _pricing_is_free(pr) or "-free" in str(mid).lower():
            free_set.add(mid)
    if not free_set:
        return list(ids), []
    kept, removed = [], []
    for mid in ids:
        if mid in static_set or mid in free_set:
            kept.append(mid)
        else:
            removed.append(mid)
    return kept, removed

def _fetch_provider_models(name, refresh=False):
    """(ids upstream, respondeu?) com cache 60s e stale-on-error por provedor."""
    _refresh_provider_registry()
    cfg = OPENAI_COMPAT_PROVIDERS.get(name)
    if not cfg or not provider_configured(name):
        return [], False
    static_ids = list(cfg.get("models") or [])
    now = time.time()
    with _PROVIDER_MODELS_LOCK:
        hit = _PROVIDER_MODELS_CACHE.get(name)
        if hit and not refresh and now - hit["ts"] < PROVIDER_MODELS_TTL:
            return list(hit["ids"]), bool(hit.get("ok", True))
    headers = {"Accept": "application/json", "User-Agent": "cli-proxy/1.0"}
    key = provider_api_key(name)
    if key:
        headers["Authorization"] = "Bearer " + key
    try:
        req = urllib.request.Request(cfg["base_url"] + "/models", headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=cfg.get("timeout", 10)) as resp:
            payload = json.loads(resp.read().decode("utf-8") or "{}")
        ids = list(static_ids)
        reported = {}
        tiers = {}
        only = bool(cfg.get("only_models"))
        # tolerante a formatos: {"data":[...]} ou lista pura; id pode vir
        # como "id", "model" ou "name" (ex.: Pollinations).
        items = payload.get("data") if isinstance(payload, dict) else payload
        if items is None and isinstance(payload, dict):
            items = []
        for item in items or []:
            if not isinstance(item, dict):
                continue
            mid = item.get("id") or item.get("model") or item.get("name")
            if not isinstance(mid, str) or not mid:
                continue
            if mid not in ids and not only:
                ids.append(mid)
            pr = _provider_item_pricing(item)
            if pr is not None:
                reported[mid] = pr
            if isinstance(item.get("tier"), str):
                tiers[mid] = item["tier"]
        # anonimo: so oferece o que o gateway confirma disponivel AGORA e
        # que e free de facto (:free/-free no id ou preco 0 declarado).
        if cfg.get("anonymous_free_only") and items:
            # so filtra quando o gateway respondeu com catalogo; se caiu/404,
            # mantem o pin estatico como fallback de emergencia. IDs fixados
            # no pin (only_models) nunca sao descartados.
            static_set = set(static_ids)
            def _anon_free(mid):
                if mid in static_set:
                    return True
                low = mid.lower()
                if tiers.get(mid) == "anonymous":  # ex.: Pollinations
                    return True
                return (":free" in low or low.endswith("-free") or low.endswith("/free")
                        or "auto/free" in low
                        or (reported.get(mid) or {}).get("input") == 0)
            before = len(ids)
            ids = [i for i in ids if _anon_free(i)]
            if before != len(ids):
                print(f"llm-proxy: {name}: {before - len(ids)} modelo(s) fora do free anonimo de agora",
                      file=sys.stderr)
        # sync_free_live: so ofertas gratuitas confirmadas AGORA (:free ou
        # preco de entrada/saida 0 declarado pelo provedor no /models).
        if cfg.get("sync_free_live"):
            def _is_live_free(mid):
                low = mid.lower()
                if low.endswith(":free") or "-free" in low:
                    return True
                pr = reported.get(mid) or {}
                try:
                    return (pr.get("prompt") is not None and float(pr["prompt"]) == 0
                            and (pr.get("output") is None or float(pr["output"]) == 0))
                except (TypeError, ValueError):
                    return False
            before = len(ids)
            ids = [i for i in ids if _is_live_free(i)]
            if before != len(ids):
                print(f"llm-proxy: {name}: {before - len(ids)} modelo(s) nao-free removido(s) no sync ao vivo",
                      file=sys.stderr)
        if cfg.get("free_tier"):
            # plano do provedor cobre TODOS os modelos (free tier por rate
            # limit, ex.: Groq) — o filtro de pagos nao se aplica.
            removed_paid = []
        else:
            ids, removed_paid = _filter_paid_models(name, ids, reported, static_ids)
        if removed_paid:
            print(f"llm-proxy: provedor {name}: {len(removed_paid)} modelo(s) nao gratuito(s) removido(s) no fetch "
                  f"(provedor tambem oferece gratuito(s); so gratuitos confirmados ficam): {', '.join(removed_paid[:6])}", file=sys.stderr)
        with _PROVIDER_MODELS_LOCK:
            _PROVIDER_MODELS_CACHE[name] = {"ts": now, "ids": list(ids), "ok": True, "pricing": reported,
                                            "paid_removed": len(removed_paid)}
        return ids, True
    except Exception as exc:
        # Nunca logar chave/headers; so provedor + tipo/status.
        print(f"llm-proxy: modelos do provedor {name} indisponiveis ({type(exc).__name__}); usando cache se houver", file=sys.stderr)
        with _PROVIDER_MODELS_LOCK:
            hit = _PROVIDER_MODELS_CACHE.get(name)
            # Cache negativo: nao remarcar o provedor a cada polling do tray.
            stale = (list(hit["ids"]) if hit else []) or list(static_ids)
            _PROVIDER_MODELS_CACHE[name] = {"ts": now, "ids": list(stale), "ok": False,
                                            "pricing": (hit.get("pricing") or {}) if hit else {},
                                            "paid_removed": (hit.get("paid_removed") or 0) if hit else 0}
            return (list(stale), False)


def fetch_provider_models(name, refresh=False):
    """Ids upstream do provedor (sem prefixo), ao vivo com cache de 60s."""
    ids, _ok = _fetch_provider_models(name, refresh=refresh)
    return ids


def compat_public_ids(refresh=False):
    _refresh_provider_registry()
    out = []
    for name in OPENAI_COMPAT_PROVIDERS:
        if provider_configured(name):
            out.extend(f"{name}/{mid}" for mid in fetch_provider_models(name, refresh=refresh))
    return out


_PROVIDER_GROUP_ORDER = ("auto", "muse", "antigravity", "opencode", "codex", "claude")


def model_provider_group(mid):
    """Provedor responsavel por um id publico (vira owned_by em /v1/models,
    que e como clientes como o Freehand agrupam separarando por provedor)."""
    name = (mid or "").strip()
    if name == "antigravity" or name.startswith("antigravity/"):
        return "antigravity"
    if name == "opencode" or name.startswith("opencode/"):
        return "opencode"
    if name == "codex" or name.startswith("codex/"):
        return "codex"
    if name == "claude" or name.startswith("claude/") or name.startswith("claude-"):
        return "claude"
    if name == "muse" or name.startswith("muse/") or name.startswith("muse-"):
        return "muse"
    if is_jev_pseudo(name):
        return "auto"
    if "/" in name:
        prov = name.partition("/")[0]
        _refresh_provider_registry()
        if prov in OPENAI_COMPAT_PROVIDERS:
            return prov
        return "opencode"  # mesmo fallback do route()
    return "muse"  # id nu cai no Muse padrao no route()


def grouped_model_ids(ids):
    """Agrupa os ids em blocos contiguos por provedor (ordem estavel):
    auto (pseudo-modelo, sempre primeiro), muse, antigravity, opencode, codex, claude, depois os provedores
    HTTP cadastrados na ordem do registro. Sem misturar provedor dentro
    do bloco de outro."""
    _refresh_provider_registry()
    order = list(_PROVIDER_GROUP_ORDER) + [n for n in OPENAI_COMPAT_PROVIDERS
                                            if n not in _PROVIDER_GROUP_ORDER]
    buckets = {g: [] for g in order}
    for mid in ids:
        g = model_provider_group(mid)
        if g not in buckets:
            buckets[g] = []
            order.append(g)
        buckets[g].append(mid)
    out = []
    for g in order:
        out.extend(buckets[g])
    return out


def all_public_model_ids(refresh=False):
    ids = list(PUBLIC_MODELS)
    fresh = agy_models()
    ids = [m for m in ids if not m.startswith("antigravity/") and m != "antigravity"]
    if fresh:
        ids = ids + [f"antigravity/{m}" for m in fresh]
    seen, out = set(), []
    extra_ids = ([JEV_ROUTER_ID] if jev_enabled() else []) + compat_public_ids(refresh=refresh)
    for mid in ids + extra_ids:
        if mid not in seen:
            seen.add(mid)
            out.append(mid)
    return grouped_model_ids(out)


_CLI_VERSION_CACHE = {}


def _clean_cli_version(text):
    text = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", text or "")
    text = re.sub(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)", "", text)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return lines[0][:80] if lines else ""


def cli_version(name, bin_path):
    """Versao instalada da CLI (cache por mtime/tamanho do binario)."""
    if not bin_path or not os.path.isfile(bin_path):
        return ""
    try:
        st = os.stat(bin_path)
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        return ""
    extra_sig = None
    plist_path = None
    if name == "muse":
        state = os.path.join(os.path.dirname(os.path.abspath(bin_path)), ".muse-version")
        try:
            st2 = os.stat(state)
            extra_sig = (st2.st_mtime_ns, st2.st_size)
        except OSError:
            extra_sig = None
    elif name == "antigravity":
        app_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(bin_path)))))
        candidate = os.path.join(app_dir, "Contents", "Info.plist")
        if os.path.isfile(candidate):
            plist_path = candidate
            try:
                st2 = os.stat(plist_path)
                extra_sig = (st2.st_mtime_ns, st2.st_size)
            except OSError:
                extra_sig = None
    cache_key = (name, os.path.abspath(bin_path), sig, extra_sig)
    if cache_key in _CLI_VERSION_CACHE:
        return _CLI_VERSION_CACHE[cache_key]
    version = ""
    try:
        if name == "muse":
            state = os.path.join(os.path.dirname(os.path.abspath(bin_path)), ".muse-version")
            if os.path.isfile(state):
                with open(state, encoding="utf-8") as fh:
                    version = fh.read().strip()
        if not version and plist_path:
            with open(plist_path, "rb") as fh:
                version = str(plistlib.load(fh).get("CFBundleShortVersionString") or "")
        if not version:
            proc = subprocess.run([bin_path, "--version"], capture_output=True, text=True,
                                  timeout=5, stdin=subprocess.DEVNULL)
            if proc.returncode == 0:
                version = _clean_cli_version(proc.stdout or proc.stderr or "")
    except Exception:
        version = ""
    if len(_CLI_VERSION_CACHE) > 128:
        _CLI_VERSION_CACHE.clear()
    _CLI_VERSION_CACHE[cache_key] = version
    return version


def _status_quota_for_cli(name, quota):
    if name == "antigravity":
        return quota.get("antigravity")
    if name == "opencode":
        out = {}
        if quota.get("opencode-go"):
            out["plan"] = quota["opencode-go"]
        if quota.get("opencode-stats"):
            out["today"] = quota["opencode-stats"]
        return out or None
    return quota.get(name)


def provider_status():
    """Status de cada provedor: binario existe, login valido, modelos disponiveis."""
    quota = quota_snapshot()
    providers = {}
    for name, bin_path, models in [
        ("muse", MUSE_BIN, MODELS),
        ("antigravity", ANTIGRAVITY_LS, [f"antigravity/{m}" for m in agy_models()]),
        ("opencode", OPENCODE_BIN, OPENCODE_MODELS),
        ("codex", find_codex_bin(), ["codex"]),
        ("claude", CLAUDE_BIN, ["claude"]),
    ]:
        if name == "antigravity" and AGY_BIN:
            bin_path = AGY_BIN
        exists = bool(bin_path and os.path.isfile(bin_path))
        providers[name] = {
            "kind": "cli",
            "version": cli_version(name, bin_path) if exists else "",
            "update_supported": bool(exists),
            "installed": exists,
            "logged_in": login_state(name) if exists else False,
            "bin": bin_path if exists else "",
            "models": len(models),
            "model_list": models[:10],
            "quota": _status_quota_for_cli(name, quota),
            "cooldowns": [c for c in cooldown_snapshot() if c["backend"] == name],
        }
    _jev_key_ok = bool(jev_api_key())
    providers["auto"] = {
        "kind": "auto",
        "version": "",
        "update_supported": False,
        "installed": _jev_key_ok,
        "logged_in": bool(_jev_key_ok and JEV_MODE != "off"),
        "bin": JEV_ROUTER_ID,
        "label": "Auto Router",
        "models": 1 if jev_enabled() else 0,
        "model_list": [JEV_ROUTER_ID] if jev_enabled() else [],
        "quota": None,
        "cooldowns": [],
        "jev": jev_status(),
    }
    _refresh_provider_registry()
    for name, cfg in OPENAI_COMPAT_PROVIDERS.items():
        configured = provider_configured(name)
        upstream, responded = _fetch_provider_models(name) if configured else ([], False)
        prefixed = [f"{name}/{mid}" for mid in upstream]
        providers[name] = {
            "kind": "http",
            "version": "",
            "update_supported": False,
            "installed": configured,
            "logged_in": bool(configured and responded),
            "bin": cfg.get("base_url", ""),
            "label": cfg.get("label") or name,
            "models": len(prefixed),
            "model_list": prefixed[:10],
            "quota": None,
            "cooldowns": [c for c in cooldown_snapshot() if str(c["model"]).startswith(name + "/")],
        }
    return providers


# shortcut: lista conhecida do muse 1.5.0; atualizada via --list-models na subida
FALLBACK_MODELS = ["muse-wonder-1.0", "muse-ember-1.1", "muse-ember-1.0", "muse-spark-1.3", "muse-spark-1.2"]


def list_models():
    try:
        out = subprocess.run([MUSE_BIN, "exec", "--list-models"], capture_output=True, text=True, timeout=20,
                             stdin=subprocess.DEVNULL)
        models = [ln.strip() for ln in out.stdout.splitlines() if ln.strip().startswith("muse-")]
        if models:
            return models
    except Exception as exc:  # sem modelo, o proxy ainda sobe com a lista conhecida
        print(f"llm-proxy: muse --list-models falhou ({exc}); usando lista conhecida", file=sys.stderr)
    return list(FALLBACK_MODELS)


def _opencode_free_models(ids):
    # O catalogo do proxy lista do OpenCode SOMENTE modelos -free.
    # Pagos/experimentais saem da lista (e, por consequencia, das
    # candidaturas do roteador); digitar o nome completo continua
    # funcionando, pois o roteamento opencode/<modelo> nao consulta
    # esta lista. Sem lista manual: filtro pelo sufixo -free do id.
    return [str(mid) for mid in (ids or []) if "-free" in str(mid).lower()]


def list_opencode_models():
    try:
        out = subprocess.run([OPENCODE_BIN, "models"], capture_output=True, text=True, timeout=30,
                             stdin=subprocess.DEVNULL)
        ids = [ln.strip() for ln in (out.stdout or "").splitlines() if "/" in ln.strip() and " " not in ln.strip()]
        if ids:
            return _opencode_free_models(ids)
    except Exception as exc:
        print(f"llm-proxy: opencode models falhou ({exc})", file=sys.stderr)
    return []


MODELS = list_models()
OPENCODE_MODELS = list_opencode_models()
# ids publicos do /v1/models: muse puro (compat), resto com prefixo da ferramenta
PUBLIC_MODELS = (list(MODELS)
                 + ["antigravity"] + [f"antigravity/{m}" for m in agy_models()]
                 + [f"opencode/{m}" for m in OPENCODE_MODELS]
                 + ["codex", "claude"])  # codex/<modelo> e claude/<modelo> passam direto p/ a CLI



# --- Roteador Jev (Fase 0 shadow / Fase 1 on p/ auto/router) ------------------
# O Jev so julga: 1 Choice de tier + 1 Noul companheiro ("cheap basta?").
# Quem filtra candidatos (cooldown/cota 100%) e escolhe o modelo concreto
# e codigo. mode=shadow: so registra (stats + headers X-Proxy-Jev-*).
# mode=on: aplica SOMENTE quando o cliente pede auto/router|auto.
# Qualquer falha = fail-open p/ a rota deterministica atual.
JEV_CHEAP_FITS_YES = 0.7
JEV_CHEAP_FITS_NO = 0.3
JEV_TIERS = ("nano", "cheap", "balanced", "premium")


def _weekly_pace_margin():
    return _env_int("PROXY_WEEKLY_PACE_MARGIN",
                    _plan_cfg("gemini-antigravity", "margem_percent", 10), 0)


# Planos/cotas PADRAO embutidos: o app distribuido funciona sem nenhum
# arquivo externo. Na primeira execucao materializa em ~/.config/cli-proxy/
# plans.json para o usuario editar (override tem precedencia sobre o padrao).
DEFAULT_PLANS = {
    "gemini-antigravity": {"janela": "semanal",
                           "fonte": "resets_at do provedor (ao vivo)",
                           "margem_percent": 10},
    "codex": {"janela": "mensal", "orcamento_chamadas": 60,
              "nota": "provedor so publica janelas 5h/7d; mes contado via SQLite"},
    "xiaomi-mimo": {"plano": "Lite Monthly Plan", "janela": "mensal",
                    "orcamento_tokens": 4100000000, "baseline_tokens": 0,
                    "nota": "ajuste orcamento_tokens/baseline/reset ao seu plano"},
    "deepseek": {"plano": "pre-pago", "janela_dias": 15, "orcamento_usd": 1.99,
                 "nota": "a cada recarga, atualize ultima_recarga e orcamento_usd"},
    "z-ai": {"fase_v1": {"limite_prompts_5h": 120},
             "fase_v2_lite": {"inicio": "2027-02-01", "creditos_5h": 2000,
                              "creditos_semanais": 10000},
             "margem_percent": 10},
}

_PLANS_CACHE = {"sig": None, "data": {}}
PLANS_FILE = os.path.expanduser(os.environ.get("PROXY_PLANS_FILE", "")
                                or "~/.config/cli-proxy/plans.json")


def _plans():
    """Cotas/planos: padroes embutidos + override do usuario (hot-reload).
    O override (~/.config/cli-proxy/plans.json) e materializado na primeira
    execucao e tem precedencia chave a chave sobre DEFAULT_PLANS."""
    user = {}
    sig = None
    try:
        st = os.stat(PLANS_FILE)
        sig = (st.st_mtime_ns, st.st_size)
        if sig != _PLANS_CACHE["sig"]:
            with open(PLANS_FILE, encoding="utf-8") as fh:
                user = json.load(fh) or {}
            _PLANS_CACHE["sig"] = sig
    except FileNotFoundError:
        _PLANS_CACHE["sig"] = None
        # distribuicao: primeira execucao materializa os padroes p/ edicao
        try:
            parent = os.path.dirname(PLANS_FILE)
            if parent:
                os.makedirs(parent, mode=0o700, exist_ok=True)
            with open(PLANS_FILE, "w", encoding="utf-8") as fh:
                json.dump(DEFAULT_PLANS, fh, indent=2, ensure_ascii=False)
            try:
                os.chmod(PLANS_FILE, 0o600)
            except OSError:
                pass
        except Exception:
            pass
    except Exception:
        user = {}
    if sig != _PLANS_CACHE.get("sig_loaded"):
        merged = {**DEFAULT_PLANS, **user}
        _PLANS_CACHE["data"] = merged
        _PLANS_CACHE["sig_loaded"] = sig
    return _PLANS_CACHE["data"]


def _plan_cfg(name, key, default):
    v = (_plans().get(name) or {}).get(key)
    return default if v is None else v


def _weekly_pace_enabled():
    v = os.environ.get("PROXY_WEEKLY_PACE", "").strip().lower()
    return v not in ("0", "false", "off", "no")


def _weekly_window_elapsed_fraction(bucket):
    """Fracao [0..1] da janela semanal decorrida, via resets_at do bucket.
    Sem reset confiavel -> None (nao faz pacing)."""
    reset_raw = bucket.get("resets_at") or bucket.get("reset_time") or bucket.get("resetsAt")
    if not reset_raw:
        return None
    try:
        reset = time.time()
        s = str(reset_raw).replace("Z", "+00:00")
        from datetime import datetime, timezone
        reset = datetime.fromisoformat(s).timestamp()
    except Exception:
        return None
    window_s = float(bucket.get("window_mins") or 0) * 60.0
    if window_s < 2 * 86400:  # so janelas longas (semanais); curtas nao sofrem pace
        window_s = 7 * 86400
    start = reset - window_s
    now = time.time()
    if now >= reset:
        return 1.0
    if now <= start:
        return 0.0
    return (now - start) / max(window_s, 1.0)


def _weekly_pace_overshoot_forecast(bucket, used_pct):
    """Projecao: taxa de queima real (amostras do SQLite) x tempo restante.
    Estoura a reserva (plans.json: reserva_percent, padrao 5%)? -> True.
    Sem amostras suficientes -> False (cai no pacing reativo)."""
    reset_raw = bucket.get("resets_at") or bucket.get("reset_time") or bucket.get("resetsAt")
    if not reset_raw:
        return False
    try:
        from datetime import datetime
        reset = datetime.fromisoformat(str(reset_raw).replace("Z", "+00:00")).timestamp()
    except Exception:
        return False
    left = reset - time.time()
    if left <= 0 or left > 8 * 86400:
        return False
    bid = str(bucket.get("id") or "")
    grp = str(bucket.get("_grp") or "gemini models")
    try:
        with _DB_LOCK:
            rows = _DB_CONN.execute(
                "SELECT ts, used_percent FROM quota_samples"
                " WHERE grp = ? AND bucket = ? AND ts > ? ORDER BY ts",
                (grp, bid, time.time() - 3 * 86400)).fetchall()
    except Exception:
        return False
    if len(rows) < 2:
        return False
    dt = rows[-1][0] - rows[0][0]
    if dt < 3600:  # precisa de historico com alguma duração
        return False
    slope = (rows[-1][1] - rows[0][1]) / dt  # pct por segundo
    if slope <= 0:
        return False
    reserve = _plan_cfg("gemini-antigravity", "reserva_percent", 5)
    projected = used_pct + slope * left
    return projected > (100.0 - reserve)


def _jev_quota_blocked(public_id, quota):
    # Cooldown ja barra na hora; aqui so cota viva saturada (100%).
    b, l = cooldown_key_for_public(public_id)
    if cooldown_active(b, l):
        return True
    qs = model_quota_state(public_id, quota)
    if qs.get("state") == "limited":
        return True
    detail = qs.get("detail")
    if not isinstance(detail, dict):
        return False
    mid = str(public_id or "").lower()
    groups = detail.get("groups")
    if isinstance(groups, list) and groups:
        # Antigravity: so bloqueia se o grupo do modelo estiver todo a 100%.
        relevant = []
        for g in groups:
            if not isinstance(g, dict):
                continue
            gname = str(g.get("name") or "").lower()
            buckets = g.get("buckets") if isinstance(g.get("buckets"), list) else []
            hit = False
            for bk in buckets:
                if not isinstance(bk, dict):
                    continue
                bid = str(bk.get("id") or "").lower()
                if "flash" in mid and ("flash" in bid or "gemini" in gname):
                    hit = True
                elif "claude" in mid and "claude" in gname:
                    hit = True
                elif "gpt" in mid and "gpt" in gname:
                    hit = True
                elif "gemini" in mid and "gemini" in gname:
                    hit = True
            if hit:
                relevant.extend(bk for bk in buckets if isinstance(bk, dict))
        if relevant:
            # 1) saturado (100%) sempre bloqueia;
            if all(float(bk.get("used_percent") or 0) >= 100 for bk in relevant):
                return True
            # 2) PACING SEMANAL: cota de janela longa (ex.: gemini-weekly) que
            # corre na frente do relogio e travada p/ roteamento automatico,
            # para durar a semana inteira. Consumo > decorrido + margem -> pace.
            if _weekly_pace_enabled():
                for bk in relevant:
                    pct = float(bk.get("used_percent") or 0)
                    frac = _weekly_window_elapsed_fraction(bk)
                    if frac is None:
                        continue
                    if pct > frac * 100.0 + _weekly_pace_margin():
                        return True
                    # PREDITIVO: com >= 2 amostras na janela, projeta a taxa
                    # de queima real ate o reset; se estourar a reserva, trava.
                    if _weekly_pace_overshoot_forecast(bk, pct):
                        return True
            return False
        return False
    for key in ("primary", "secondary"):
        w = detail.get(key)
        if isinstance(w, dict) and float(w.get("used_percent") or 0) >= 100:
            return True
    # pacing mensal do Codex (orcamento propio; a janela do provedor e de 7d)
    if _codex_monthly_pace_block(public_id):
        return True
    # pacing mensal por TOKENS do plano Xiaomi mimo (Lite Monthly Plan)
    if _xiaomi_monthly_pace_block(public_id):
        return True
    # pacing por USD do plano DeepSeek (recarga deve durar >= 15 dias)
    if _deepseek_usd_pace_block(public_id):
        return True
    # pacing do z-ai (GLM): 120 prompts/5h hoje; creditos 5h+semanais na V2
    if _zai_pace_block(public_id):
        return True
    return False


def _jev_override_note(pub):
    ovs = _price_overrides()
    mid = str(pub or "").strip().lower()
    if not mid:
        return False
    cand = [mid]
    group = model_provider_group(mid)
    if group in ("muse", "antigravity"):
        cand.append(mid.rsplit("/", 1)[-1])
    for key in cand:
        ov = ovs.get(key)
        if isinstance(ov, dict) and ov.get("note"):
            return True
    return False


def _observed_zero_cost(pub, quota=None):
    # Gratuito OBSERVADO (sem lista manual): custo reportado zero com
    # tokens reais na chamada (Claude total_cost_usd=0) ou no stats do
    # OpenCode para aquele modelo hoje.
    mid = str(pub or "").strip()
    if not mid:
        return False
    try:
        with _USAGE_EXTRA_LOCK:
            entries = list(_USAGE_EXTRA)
    except Exception:
        entries = []
    for _ts, model, _b, tin, tout, _real, _c, _rc in entries:
        if model == mid and _rc is not None and float(_rc) == 0 and ((tin or 0) + (tout or 0)) > 0:
            return True
    if quota and model_provider_group(mid) == "opencode":
        stats = quota.get("opencode-stats") if isinstance(quota, dict) else None
        if isinstance(stats, dict):
            leaf = mid.rsplit("/", 1)[-1].lower()
            for m in stats.get("models") or []:
                if not isinstance(m, dict):
                    continue
                if str(m.get("model") or "").lower() == leaf and _num(m.get("cost")) == 0 \
                        and ((_num(m.get("input")) or 0) > 0 or (_num(m.get("output")) or 0) > 0):
                    return True
    return False


def model_cost_class(pub, pricing=None, quota=None):
    # Custo marginal de UM modelo, 100% automatico (nada de lista manual
    # de nomes gratuitos no codigo):
    # 1. preco zero declarado (models.dev, /models do provedor, override,
    #    ou uso observado com custo reportado 0) -> free/zero_price;
    # 2. sufixo -free no id descoberto -> free/name_free;
    # 3. sem preco por token E login por assinatura (grupos CLI muse/
    #    antigravity nao-web, ou override com note) -> included;
    # 4. qualquer outra coisa: desconhecido (nunca marcado gratis).
    pr = pricing if pricing is not None else model_pricing(pub)
    low = str(pub or "").strip().lower()
    if pr is not None and pr.get("input") is not None and float(pr.get("input") or 0) == 0 \
            and (pr.get("output") is None or float(pr.get("output") or 0) == 0):
        return {"free": True, "included": False, "reason": "zero_price", "pricing": pr}
    if "-free" in low or low.rsplit("/", 1)[-1].endswith("-free"):
        return {"free": True, "included": False, "reason": "name_free", "pricing": pr}
    if _observed_zero_cost(pub, quota):
        return {"free": True, "included": False, "reason": "observed_zero_cost", "pricing": pr}
    group = model_provider_group(pub)
    prefix = low.split("/", 1)[0] if "/" in low else ""
    _refresh_provider_registry()
    is_http_provider = prefix in OPENAI_COMPAT_PROVIDERS
    if pr is None and not is_http_provider and (_jev_override_note(pub) or group in ("muse", "antigravity")):
        return {"free": False, "included": True, "reason": "subscription_included", "pricing": pr}
    return {"free": False, "included": False, "reason": None, "pricing": pr}


def is_free_model(pub, pricing=None, quota=None):
    cc = model_cost_class(pub, pricing, quota=quota)
    return bool(cc["free"] or cc["included"])


def _jev_free_entries(tiers, quota=None):
    # Todos os modelos sem custo por token entre os candidatos, gratuitos
    # primeiro, incluidos por assinatura depois. Automatico (ver
    # model_cost_class): preco zero, -free, observado ou assinatura.
    if quota is None:
        try:
            quota = quota_snapshot()
        except Exception:
            quota = {}
    entries = []
    for tier in JEV_TIERS:
        for pub in tiers.get(tier) or []:
            cc = model_cost_class(pub, quota=quota)
            if cc["free"] or cc["included"]:
                entries.append({"id": pub, "tier": tier, "kind": cc["reason"],
                                "pricing": cc["pricing"]})
    entries.sort(key=lambda e: 1 if e["kind"] == "subscription_included" else 0)
    return entries


def _jev_family(pub):
    # Familia do modelo p/ politica de preferencia do roteador. Anthropic
    # (Claude direto ou via Antigravity) e ultimo caso; Gemini do
    # Antigravity/Google e preferido ao Anthropic pelo mesmo custo.
    mid = str(pub or "").strip().lower()
    if not mid:
        return "other"
    group = model_provider_group(mid)
    core = mid.rsplit("/", 1)[-1]
    tokens = [t for t in re.split(r"[^a-z0-9]+", core) if t]
    if group == "claude" or "anthropic" in mid or "claude" in tokens \
            or any(t in tokens for t in ("opus", "sonnet", "haiku", "fable")):
        return "anthropic"
    if group == "google" or group == "antigravity" or "gemini" in tokens \
            or "gemini" in mid or "hydrogen" in tokens:
        return "gemini"
    return "other"


def _jev_preference_rank(pub):
    # Menor = mais preferido. Hydrogen (Gemini) primeiro; Anthropic por
    # ultimo. E politica deterministica do proxy (o Jev so julga fit).
    mid = str(pub or "").strip().lower()
    fam = _jev_family(pub)
    if fam == "anthropic":
        return 90
    if fam == "gemini":
        if "hydrogen" in mid:
            return 0
        core = mid.rsplit("/", 1)[-1]
        tokens = [t for t in re.split(r"[^a-z0-9]+", core) if t]
        if any(t in tokens for t in ("flash", "mini", "nano", "lite", "instant", "small")):
            return 1
        return 2
    return 3


def _jev_classify_tier(pub, pricing):
    # Tier inicial de UM modelo descoberto. Preco do catalogo manda quando
    # existe; sem preco (assinatura/local), heuristica de nome + grupo.
    low = str(pub or "").strip().lower()
    core = low.rsplit("/", 1)[-1]
    # preco confirmado pago manda sobre o nome (ex.: muse-ai/spark e pago
    # apesar do nome "simples"); sem preco, nome simples -> nano.
    pr_early = pricing if pricing is not None else model_pricing(pub)
    if pr_early is not None and float(pr_early.get("input") or 0) > 0:
        pass  # cai na logica de preco abaixo
    else:
        simple = ("spark", "flash-lite", "flint", "iceman", "allam",
                  "nano", "mini-7b", "lightning", "snap")
        is_simple = any(t in core for t in simple) or (
            "-free" in low and any(t in core for t in ("flint", "iceman", "spark")))
        if is_simple:
            return "nano"
    if "-free" in low:
        return "cheap"
    # Politica de familia manda antes do preco: Anthropic (inclusive
    # barato tipo haiku/sonnet) e premium/ultimo caso. Hydrogen (Gemini)
    # e assinatura COM limite: nunca cheap (tarefa boba nao gasta cota);
    # sem preco declarado vai para balanced.
    fam = _jev_family(pub)
    if fam == "anthropic":
        return "premium"
    pr = pricing if pricing is not None else model_pricing(pub)
    inp = pr.get("input") if pr else None
    outp = pr.get("output") if pr else None
    if inp is not None and float(inp) == 0 and (outp is None or float(outp) == 0):
        return "cheap"
    if inp is not None:
        if float(inp) <= 1:
            return "cheap"
        if float(inp) <= 3:
            return "balanced"
        return "premium"
    core = low.rsplit("/", 1)[-1]
    tokens = [t for t in re.split(r"[^a-z0-9]+", core) if t]
    if any(t in tokens for t in ("opus", "ultra", "fable", "sonnet", "pro")):
        return "premium"
    if any(t in tokens for t in ("flash", "mini", "nano", "lite", "haiku", "instant", "small")):
        return "cheap"
    if "hydrogen" in low:
        return "balanced"  # assinatura com limite: economia garantida
    group = model_provider_group(pub)
    if group == "claude" and low in ("claude", "claude/"):
        return "premium"
    if group == "codex" and low in ("codex", "codex/"):
        return "premium"
    return "balanced"


# Modelos que nao conversam (imagem/video/voz/embedding) nunca entram na
# shortlist do Jev, mesmo que aparecam no catalogo ao vivo.
_JEV_NON_CHAT_RE = re.compile(
    r"(^|/|-)(image|video|tts|asr|voice|transcribe|realtime|embed|embedding|"
    r"rerank|whisper|voicedesign|voiceclone|lyria|imagen|music)(-|/|$|\.)",
    re.IGNORECASE)


_CURATED_TTL = _env_int("PROXY_CURATED_TTL", 600, 60)  # 10 min: segue o GitHub
_CURATED_REMOTE_CACHE = {"ts": 0, "data": None}
_CURATED_URL_DEFAULT = "https://raw.githubusercontent.com/flaviojussie-dev1/CLI-Proxy/main/curated/jev-models.json"
_env_curated = os.environ.get("PROXY_CURATED_URL")
# nao definida -> default (GitHub); definida vazia -> desligada (testes/off)
CURATED_URL = _CURATED_URL_DEFAULT if _env_curated is None else _env_curated.strip()


def _curated_remote_dataset():
    """Dataset curado versionado no GitHub (cache 1h, stale-on-error).
    Formato: {"tiers": {"nano": [...], ...}, "strengths": {...}}."""
    now = time.time()
    if not CURATED_URL:
        return None
    if now - _CURATED_REMOTE_CACHE["ts"] < _CURATED_TTL and _CURATED_REMOTE_CACHE["data"] is not None:
        return _CURATED_REMOTE_CACHE["data"]
    data = None
    source = "remote"
    try:
        req = urllib.request.Request(CURATED_URL, headers={"User-Agent": "cli-proxy/1.0", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        tiers = payload.get("tiers") or {}
        out = {}
        for tier in JEV_TIERS:
            items = tiers.get(tier)
            if isinstance(items, list):
                out[tier] = [str(m).strip() for m in items if str(m).strip()]
        if any(out.values()):
            data = out
    except Exception:
        pass
    _CURATED_REMOTE_CACHE.update(ts=now, data=data, source=source)
    return data


def _jev_model_strengths():
    """Forcas por modelo do dataset remoto (p/ boost no shortlist)."""
    data = _curated_remote_dataset()
    return data.get("strengths", {}) if isinstance(data, dict) else {}


def _jev_curated_order():
    # Lista curada opcional (~/.config/cli-proxy/jev-models.json ou
    # PROXY_JEV_MODELS_FILE): {"cheap": [...], "balanced": [...],
    # "premium": [...]}. A ordem dentro de cada tier e a preferencia do
    # roteador. Modelos aqui entram ANTES da enumeracao ao vivo (que continua
    # funcionando como rede de seguranca para nada-curado).
    path = os.environ.get("PROXY_JEV_MODELS_FILE", "").strip() \
        or os.path.expanduser("~/.config/cli-proxy/jev-models.json")
    remote = _curated_remote_dataset()
    if remote:
        return remote  # dataset versionado no GitHub manda quando disponivel
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    out = {}
    for tier in JEV_TIERS:
        items = data.get(tier)
        if isinstance(items, list):
            out[tier] = [str(m).strip() for m in items if str(m).strip()]
    return out


def _jev_excluded(pub):
    """Prefixos fora do roteamento automatico (plans.json: excluded_do_jev).
    Uso explicito do modelo continua funcionando normalmente."""
    for prefix in (_plans().get("excluded_do_jev") or []):
        if str(pub or "").lower().startswith(str(prefix).lower()):
            return True
    return False


def _jev_tier_candidates(quota):
    # Candidatos = TODOS os modelos que o proxy descobre ao vivo
    # (all_public_model_ids: Muse, Antigravity, OpenCode, Codex, Claude e
    # provedores HTTP cadastrados com seus /models + modelos fixos), ja
    # filtrados por cooldown/cota saturada. O Jev so enxerga o que entra
    # aqui: provedor/modelo adicionado depois aparece na proxima chamada
    # (roteado), sem reiniciar o proxy, exceto catalogos fixos lidos na
    # subida (lista do Muse/OpenCode via CLI).
    if quota is None:
        quota = quota_snapshot()
    buckets = {t: [] for t in JEV_TIERS}
    # Fantasmas do dataset REMOTO nunca entram (validados contra o catalogo
    # ao vivo). Sementes padrao e cadastro local sao confiaveis.
    validate_curated = _CURATED_REMOTE_CACHE.get("source") == "remote"
    live_ids = set(all_public_model_ids())
    seen = set()

    def add(tier, public_id):
        pub = str(public_id or "").strip()
        if not pub or is_jev_pseudo(pub) or pub in seen:
            return
        if validate_curated and pub not in live_ids:
            return
        if _jev_quota_blocked(pub, quota):
            return
        seen.add(pub)
        buckets[tier].append(pub)

    # Lista curada primeiro (ordem = preferencia), depois sementes padrao.
    for tier in JEV_TIERS:
        for pub in _jev_curated_order().get(tier, []):
            add(tier, pub)
    # Sementes preferidas padrao (quando nao cobertas pela lista curada).
    free = next((m for m in OPENCODE_MODELS if "-free" in m), None)
    add("cheap", f"opencode/{free}" if free else "opencode")
    # antigravity entra SOMENTE via curadoria/lista ao vivo do hub
    # (sementes fixas viravam modelos fantasmas com o app fechado)
    add("balanced", PUBLIC_MODEL)
    add("balanced", "opencode")
    add("premium", "claude")
    add("premium", "codex")
    # Enumeracao completa do catalogo vivo (so modelos de chat).
    accepted = len(seen)
    for pub in all_public_model_ids():
        if accepted >= JEV_MAX_CANDIDATES:
            break
        if not pub or is_jev_pseudo(pub) or pub in seen:
            continue
        if _JEV_NON_CHAT_RE.search(pub):
            continue
        if _jev_excluded(pub):
            continue
        tier = _jev_classify_tier(pub, model_pricing(pub))
        before = len(seen)
        add(tier, pub)
        accepted += len(seen) - before
    return buckets



def _jev_task_state(messages):
    items = []
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "user").lower()
        txt = text_of(m.get("content")).strip()
        if txt:
            items.append((role, txt))
    task = ""
    for role, txt in reversed(items):
        if role in ("user", "tool"):
            task = txt
            break
    if not task and items:
        task = items[-1][1]
    context = "\n\n".join(f"{role}: {txt[:4000]}" for role, txt in items[-8:])[-12000:]
    signals = {
        "messages": len(items),
        "chars": len(context),
        "has_code": ("```" in context or "def " in context or "class " in context or "function " in context),
        "has_tool_output": any(role == "tool" for role, _t in items),
    }
    return task[:4000], context, signals



# --- Seletor robusto (Fase 1+): requisitos -> shortlist -> Jev por candidato -
# O Jev nao e treinavel com dados do cliente. Quem melhora e a politica ao
# redor: filtros deterministicos (requisitos, cooldown, cota), no maximo
# JEV_SHORTLIST_N candidatos avaliados um a um pelo Jev (Noul por modelo) e
# utilidade calculada em codigo (adequacao - custo - risco/reliabilidade).
# Um catalogo externo opcional (PROXY_JEV_CATALOG_FILE, JSON estilo
# /v1/models) so ENRIQUECE metadados de candidatos ja descobertos — nunca
# cria provedor nem rota por si so, e nao e necessario p/ funcionar.
JEV_SHORTLIST_N = 8
_EXTERNAL_CATALOG_CACHE = {"sig": None, "by_norm": {}}
_EXTERNAL_META_KEYS = ("context_window", "context_length", "max_context_window",
                       "supported_parameters", "available", "execution_status")


def _load_external_catalog():
    path = os.environ.get("PROXY_JEV_CATALOG_FILE", "").strip() \
        or os.path.expanduser("~/.config/cli-proxy/model-catalog.json")
    try:
        st = os.stat(path)
        sig = (path, st.st_mtime_ns, st.st_size)
    except OSError:
        return {}, None
    if sig == _EXTERNAL_CATALOG_CACHE["sig"]:
        return _EXTERNAL_CATALOG_CACHE["by_norm"], path
    by_norm = {}
    try:
        with open(path, encoding="utf-8") as fh:
            payload = json.load(fh)
        items = payload.get("data") or payload.get("models") or []
        if isinstance(items, dict):
            items = list(items.values())
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                continue
            meta = {k: item.get(k) for k in _EXTERNAL_META_KEYS if item.get(k) is not None}
            if meta:
                by_norm[re.sub(r"[^a-z0-9]+", "", item["id"].lower())] = meta
    except Exception:
        by_norm = {}
    _EXTERNAL_CATALOG_CACHE.update(sig=sig, by_norm=by_norm)
    return by_norm, path


def _external_meta_for(pub):
    by_norm, _path = _load_external_catalog()
    if not by_norm:
        return {}
    cands = [str(pub or "")]
    if "/" in cands[0]:
        cands.append(cands[0].split("/", 1)[1])
        cands.append(cands[0].rsplit("/", 1)[-1])
    for cand in cands:
        hit = by_norm.get(re.sub(r"[^a-z0-9]+", "", cand.lower()))
        if hit:
            return dict(hit)
    return {}


def _catalog_entry_for(pub):
    mid = str(pub or "").strip()
    if not mid:
        return None
    group = model_provider_group(mid)
    pairs = []
    if "/" in mid:
        prov, rest = mid.split("/", 1)
        pairs.append((prov, rest))
        pairs.append((prov, rest.rsplit("/", 1)[-1]))
    upstream = mid
    if group == "opencode" and mid.startswith("opencode/"):
        upstream = mid[len("opencode/"):]
    elif "/" in mid and group not in ("muse", "antigravity", "opencode", "codex", "claude"):
        upstream = mid.split("/", 1)[1]
    elif group == "claude" and mid.startswith("claude/"):
        upstream = mid[len("claude/"):]
    elif group == "codex" and mid.startswith("codex/"):
        upstream = mid[len("codex/"):]
    pairs.append((group, upstream))
    pairs.append((group, upstream.rsplit("/", 1)[-1]))
    seen = set()
    for prov_name, model_id in pairs:
        if (prov_name, model_id) in seen:
            continue
        seen.add((prov_name, model_id))
        entry = _catalog_entry(prov_name, model_id)
        if isinstance(entry, dict):
            return entry
    return None


def model_capabilities(pub, quota=None):
    # Metadados p/ filtrar/ordenar candidatos. Desconhecido = None (nunca
    # inventa): catalogo vivo primeiro, catalogo externo como complemento.
    entry = _catalog_entry_for(pub) or {}
    limit = entry.get("limit") if isinstance(entry.get("limit"), dict) else {}
    mods = entry.get("modalities") if isinstance(entry.get("modalities"), dict) else {}
    inputs = mods.get("input") if isinstance(mods.get("input"), list) else []
    ext = _external_meta_for(pub)
    ctx = _num(limit.get("context")) or _num(ext.get("context_window")) or _num(ext.get("context_length")) \
        or _num(ext.get("max_context_window"))
    ext_params = [str(x).lower() for x in (ext.get("supported_parameters") or [])] \
        if isinstance(ext.get("supported_parameters"), list) else []
    tool_call = entry.get("tool_call")
    if tool_call is None and ext_params:
        tool_call = "tools" in ext_params
    available = ext.get("available")
    if ext.get("execution_status") in ("needsKey", "exhausted"):
        available = False
    return {
        "context": int(ctx) if ctx else None,
        "tool_call": bool(tool_call) if tool_call is not None else None,
        "inputs": [str(x).lower() for x in inputs] or None,
        "reasoning": bool(entry["reasoning"]) if "reasoning" in entry else None,
        "structured_output": bool(entry["structured_output"]) if "structured_output" in entry else None,
        "available": bool(available) if available is not None else None,
        "source": "models.dev+external" if ext else ("models.dev" if entry else "unknown"),
    }


def _jev_reliability(pub):
    # Confianca observada: historico persistente primeiro (sobrevive ao
    # restart); sem eventos nele, as stats em memoria (24h). Suavizado
    # com prior 9/10 — sem historico = prior (neutro, nao pune modelo novo).
    mid = str(pub or "")
    group = model_provider_group(mid)
    rows = []
    try:
        with _HISTORY_LOCK:
            hist = list(_HISTORY)
    except Exception:
        hist = []
    if hist:
        for e in hist:
            if isinstance(e, dict):
                rows.append((str(e.get("model") or ""), str(e.get("backend") or ""),
                             bool(e.get("ok")), int(e.get("ms") or 0)))
    else:
        try:
            with _stats_lock:
                items = list(_stats)
        except Exception:
            items = []
        for _ts, success, _tok, model, _saved, ms, backend in items:
            rows.append((str(model or ""), str(backend or ""), bool(success), int(ms or 0)))
    total = ok = ms_total = 0
    for model, backend, success, ms in rows:
        if model == mid or backend == group:
            total += 1
            ms_total += ms
            if success:
                ok += 1
    if total == 0:
        return {"requests": 0, "failures": 0, "reliability": 0.9, "avg_ms": None}
    return {"requests": total, "failures": total - ok,
            "reliability": round((ok + 9) / (total + 10), 4),
            "avg_ms": round(ms_total / total, 1)}

def _jev_requirements(messages, request_body=None):
    _task, context, signals = _jev_task_state(messages)
    has_image = False
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        content = m.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") in ("image_url", "input_image", "image"):
                    has_image = True
    body = request_body if isinstance(request_body, dict) else {}
    tools = body.get("tools") if isinstance(body.get("tools"), list) else []
    est_tokens = int(len(context or "") / 4)
    return {
        "estimated_input_tokens": est_tokens,
        "needs_tools": bool(tools),
        "needs_images": has_image,
        "needs_reasoning": bool(signals.get("has_code")),
        "min_context": est_tokens,
    }


def _jev_shortlist(tiers, free_entries, requirements, quota=None, limit=JEV_SHORTLIST_N):
    # Filtros deterministicos + ordenacao por custo/confianca. So exclui
    # quando o metadado diz explicitamente que nao suporta (ferramentas/
    # imagem/contexto/{}disponivel); desconhecido passa.
    if quota is None:
        quota = quota_snapshot()
    free_ids = {e["id"] for e in (free_entries or []) if isinstance(e, dict)}
    tier_rank = {"cheap": 0, "balanced": 1, "premium": 2}
    pool = []
    seen = set()
    for tier in JEV_TIERS:
        for pub in tiers.get(tier) or []:
            if pub in seen:
                continue
            seen.add(pub)
            if _jev_quota_blocked(pub, quota):
                continue
            caps = model_capabilities(pub, quota)
            if requirements.get("needs_tools") and caps.get("tool_call") is False:
                continue
            if requirements.get("needs_images") and caps.get("inputs") is not None \
                    and "image" not in caps["inputs"]:
                continue
            if requirements.get("min_context") and caps.get("context") \
                    and caps["context"] < requirements["min_context"]:
                continue
            if caps.get("available") is False:
                continue
            pricing = model_pricing(pub)
            cc = model_cost_class(pub, pricing, quota=quota)
            est_cost = estimate_cost_usd(pub, requirements.get("estimated_input_tokens") or 0, 512, pricing=pricing)
            rel = _jev_reliability(pub)
            pool.append({
                "id": pub, "tier": tier, "free": bool(cc["free"] or cc["included"]),
                "cost_kind": cc["reason"], "pricing": pricing,
                "est_cost_usd": est_cost, "capabilities": caps,
                "reliability": rel["reliability"], "requests_observed": rel["requests"],
                "avg_ms": rel.get("avg_ms"),
                "family": _jev_family(pub),
                "preference_rank": _jev_preference_rank(pub),
            })

    def sort_key(c):
        # Anthropic por ultimo; depois gratuito e preferencia de familia
        # (Hydrogen rank 0 primeiro), tier, custo e confianca.
        return (1 if c.get("family") == "anthropic" else 0,
                0 if c["free"] else 1,
                int(c.get("preference_rank") if c.get("preference_rank") is not None else 3),
                tier_rank.get(c["tier"], 1),
                c["est_cost_usd"] if c["est_cost_usd"] is not None else float("inf"),
                -c["reliability"], c["id"])

    pool.sort(key=sort_key)
    if len(pool) <= limit:
        return pool
    # Topo por utilidade esperada; reserva a ultima vaga p/ o melhor
    # premium nao-Anthropic quando a diversidade de tiers nao couber.
    chosen = pool[:limit]
    if not any(c.get("tier") == "premium" and c.get("family") != "anthropic" for c in chosen):
        for c in pool:
            if c.get("tier") == "premium" and c.get("family") != "anthropic" and c not in chosen:
                chosen[-1] = c
                break
    return chosen


def _jev_parse_fits(data, shortlist):
    answers = data.get("answers") if isinstance(data, dict) else None
    if not isinstance(answers, dict):
        return []
    fits = []
    for idx, cand in enumerate(shortlist):
        ans = answers.get(f"fit_{idx}")
        if not isinstance(ans, dict):
            continue
        val = None
        for key in ("noul", "probability", "value", "prob"):
            v = _num(ans.get(key))
            if v is not None:
                val = max(0.0, min(1.0, v)); break
        if val is not None:
            fits.append({"id": cand["id"], "tier": cand["tier"], "fit": val, "candidate": cand})
    return fits


def _jev_pick_best(fits, tiers, free_entries, requirements):
    # Utilidade em codigo: adequacao domina; custo/latencia/risco desempatam.
    cands = [f for f in fits if f.get("fit") is not None]
    if not cands:
        return None, None, None

    def utility(f):
        c = f["candidate"]
        est = c.get("est_cost_usd")
        cost_pen = 0.0 if c.get("free") else min(15.0, (est or 0) * 1000.0)
        tier_pen = {"cheap": 0.0, "balanced": 2.0, "premium": 5.0}.get(c["tier"], 2.0)
        rel_pen = (1.0 - float(c.get("reliability") or 0.9)) * 20.0
        _avg = _num(c.get("avg_ms"))
        lat_pen = min(10.0, _avg / 1000.0) if _avg else 0.0
        # Politica: Anthropic (Claude/Opus/Sonnet via Antigravity ou
        # direto) so vence como ultimo caso; Hydrogen/Gemini barato tem
        # bonus. O Jev julga fit; custo, tier e familia sao do codigo.
        _fam = c.get("family") or _jev_family(c.get("id") or f.get("id") or "")
        _rank = c.get("preference_rank")
        if _rank is None:
            _rank = _jev_preference_rank(c.get("id") or f.get("id") or "")
        fam_pen = 60.0 if _fam == "anthropic" else (-10.0 if int(_rank) == 0 else 0.0)
        return round(float(f["fit"]) * 100.0 - cost_pen - tier_pen - rel_pen - lat_pen - fam_pen, 4)

    scored = sorted(cands, key=lambda f: (-utility(f), f["id"]))
    best = scored[0]
    if float(best["fit"]) < 0.5:
        return None, None, utility(best)
    pub = best["id"]
    return best["tier"], pub, _route_direct(pub)


def _jev_build_request(messages, quota=None, request_body=None):
    if quota is None:
        quota = quota_snapshot()
    task, context, signals = _jev_task_state(messages)
    tiers = _jev_tier_candidates(quota)
    # Detalhes (preco/cota) so dos primeiros por tier: a lista completa de
    # ids vai inteira, o resto seria ruido e estouraria o contexto do Jev.
    # Excecao: TODOS os gratuitos/incluidos entram nos detalhes e numa
    # lista explicita (free_models), para o Jev identificar cada um.
    requirements = _jev_requirements(messages, request_body)
    free_entries = _jev_free_entries(tiers, quota=quota)
    shortlist = _jev_shortlist(tiers, free_entries, requirements, quota=quota)
    details = {}
    for tier in JEV_TIERS:
        for pub in (tiers.get(tier) or [])[:JEV_DETAIL_PER_TIER]:
            details[pub] = {"pricing": model_pricing(pub),
                            "quota": model_quota_state(pub, quota)}
    for entry in free_entries:
        pub = entry["id"]
        if pub not in details:
            details[pub] = {"pricing": entry["pricing"],
                            "quota": model_quota_state(pub, quota)}
    free_ids = [e["id"] for e in free_entries]
    _hist_top = [{"model": a["model"], "requests": a["requests"], "failures": a["failures"],
                  "avg_ms": a["avg_ms"], "last_ok": a["last_ok"]}
                 for a in _history_summary()["by_model"][:8]]
    state = {
        "task": task,
        "context": context,
        "signals": signals,
        "candidates": tiers,
        "free_models": free_ids,
        "free_model_details": free_entries,
        "candidate_details": details,
        "catalog": {"models": sum(len(v) for v in tiers.values()),
                    "detail_per_tier": JEV_DETAIL_PER_TIER},
        "requirements": requirements,
        "shortlist": shortlist,
        "past_performance": _hist_top,
    }
    questions = {
        "tier": {
            "type": "choice",
            "instructions": "Using `task` and `context`, classify the reasoning capability this task needs. Ignore cost and availability (code applies those).",
            "criteria": {
                "cheap": "Short, simple, factual or formatting work. One of the no-cost models in `free_models` (preferring `free_models[0]`) or another smallest model in `candidates.cheap` is enough.",
                "balanced": "Normal coding or analysis with some multi-step reasoning. Needs the `candidates.balanced` tier.",
                "premium": "Hard debugging, architecture, ambiguous multi-file work or high-risk reasoning. Needs the `candidates.premium` tier.",
            },
        },
        "cheap_fits": {
            "type": "noul",
            "instructions": "Is one of the no-cost models in `free_models` sufficient to complete `task` well, without needing a stronger model?",
        },
    }
    for _idx, _cand in enumerate(shortlist):
        questions[f"fit_{_idx}"] = {
            "type": "noul",
            "instructions": f"Can the model in `shortlist[{_idx}]` (id={_cand['id']}) complete `task` reliably and well? Judge only capability fit for this task; code applies cost and availability rules.",
        }
    payload = {"model": JEV_MODEL, "state": state, "questions": questions}
    return payload, tiers


def _jev_record_decision(decision):
    with _JEV_STATS_LOCK:
        _JEV_STATS["calls"] += 1
        if decision.get("ok"):
            _JEV_STATS["ok"] += 1
            tier = decision.get("tier")
            if tier:
                _JEV_STATS["by_tier"][tier] = _JEV_STATS["by_tier"].get(tier, 0) + 1
            if decision.get("mode") == "shadow":
                _JEV_STATS["shadow"] += 1
        else:
            _JEV_STATS["failed"] += 1
        last = {k: decision.get(k) for k in ("mode", "tier", "actual_tier", "suggested_model", "fallback_model",
                                             "cheap_fits", "applied", "ok", "error", "response_model", "latency_ms",
                                             "free_models", "shortlist", "candidate_fits", "pick_reason",
                                             "sticky_hit", "retry_slim", "suggested_free")}
        last["ts"] = time.time()
        _JEV_STATS["last"] = last
        db_record_jev(last)


def _jev_parse_answers(data):
    if not isinstance(data, dict):
        return None, None
    answers = data.get("answers")
    if not isinstance(answers, dict):
        return None, None
    tier = None
    tier_ans = answers.get("tier")
    if isinstance(tier_ans, dict):
        cand = str(tier_ans.get("choice") or "").strip().lower()
        if cand in JEV_TIERS:
            tier = cand
    cheap = None
    cheap_ans = answers.get("cheap_fits")
    if isinstance(cheap_ans, dict):
        for key in ("noul", "probability", "value", "prob"):
            v = _num(cheap_ans.get(key))
            if v is not None:
                cheap = max(0.0, min(1.0, v))
                break
    return tier, cheap


def _jev_desired_tier(tier, cheap_fits):
    # Companion Noul manda no teto: cheap_fits alto rebaixa p/ cheap mesmo
    # se o Choice disse premium (ele mede suficiencia, o Choice mede teto).
    if cheap_fits is not None and cheap_fits >= JEV_CHEAP_FITS_YES:
        return "cheap"
    if tier == "cheap" and cheap_fits is not None and cheap_fits <= JEV_CHEAP_FITS_NO:
        return "balanced"
    if tier in JEV_TIERS:
        return tier
    if cheap_fits is not None:
        return "cheap" if cheap_fits >= JEV_CHEAP_FITS_YES else "balanced"
    return "balanced"


def _jev_suggested_route(desired, tiers, free_entries=None):
    order = {
        "cheap": ("cheap", "balanced", "premium"),
        "balanced": ("balanced", "cheap", "premium"),
        "premium": ("premium", "balanced", "cheap"),
    }.get(desired, ("balanced", "cheap", "premium"))
    free_ids = [str(e.get("id") or "") for e in (free_entries or []) if isinstance(e, dict)]
    for tier in order:
        tier_pubs = list(tiers.get(tier) or [])
        if not tier_pubs:
            continue
        preferred = [pub for pub in free_ids if pub in tier_pubs]
        rest = [pub for pub in tier_pubs if pub not in preferred]
        ordered = sorted(preferred + rest,
                         key=lambda pub: (1 if _jev_family(pub) == "anthropic" else 0,
                                          _jev_preference_rank(pub), pub))
        pub = ordered[0]
        return tier, pub, _route_direct(pub)
    return None, None, None


def _jev_error_detail(exc):
    # Corpo de erro do Jev (sem chave) p/ diagnostico: error.message ou texto.
    try:
        raw = exc.read() if hasattr(exc, "read") else b""
        if raw:
            try:
                data = json.loads(raw.decode("utf-8", "replace") or "{}")
                err = data.get("error") if isinstance(data, dict) else None
                if isinstance(err, dict) and err.get("message"):
                    return str(err["message"])[:300]
                if isinstance(err, str) and err:
                    return err[:300]
            except Exception:
                pass
            txt = raw.decode("utf-8", "replace").strip()
            if txt:
                return txt[:300]
    except Exception:
        pass
    return ""


def _jev_slim_payload(payload):
    # Payload enxuto p/ retry apos HTTP 400: remove duplicacoes
    # (pricing/quota repetidos), mantem ids/tiers/fits intactos.
    import copy as _copy
    slim = _copy.deepcopy(payload)
    st = slim.get("state") if isinstance(slim, dict) else None
    if not isinstance(st, dict):
        return slim
    for k in ("candidate_pricing", "candidate_quota", "no_per_token_cost_models"):
        st.pop(k, None)
    details = st.get("candidate_details")
    if isinstance(details, dict):
        st["candidate_details"] = {pub: {"pricing": (d.get("pricing") if isinstance(d, dict) else None)}
                                   for pub, d in details.items()}
    fmd = st.get("free_model_details")
    if isinstance(fmd, list):
        slim_fmd = []
        for e in fmd:
            if not isinstance(e, dict):
                continue
            pr = e.get("pricing") if isinstance(e.get("pricing"), dict) else {}
            slim_fmd.append({"id": e.get("id"), "tier": e.get("tier"), "kind": e.get("kind"),
                             "pricing": {"input": pr.get("input"), "output": pr.get("output"),
                                         "source": pr.get("source")}})
        st["free_model_details"] = slim_fmd
    sl = st.get("shortlist")
    if isinstance(sl, list):
        st["shortlist"] = [{"id": c.get("id"), "tier": c.get("tier"), "free": c.get("free"),
                            "cost_kind": c.get("cost_kind"), "est_cost_usd": c.get("est_cost_usd"),
                            "reliability": c.get("reliability"), "family": c.get("family"),
                            "preference_rank": c.get("preference_rank")} for c in sl if isinstance(c, dict)]
    return slim


def _jev_sticky_key(messages):
    task, context, _sig = _jev_task_state(messages)
    raw = (str(task or "")[:1000] + "\n" + str(len(context or ""))).encode("utf-8", "replace")
    return hashlib.sha256(raw).hexdigest()[:24]


def _jev_sticky_get(key):
    if not key or JEV_STICKY_TTL <= 0:
        return None
    with _JEV_STICKY_LOCK:
        ent = _JEV_STICKY.get(key)
        if not ent:
            return None
        exp, tier, pub = ent
        if exp <= time.time():
            _JEV_STICKY.pop(key, None)
            return None
    b, l = cooldown_key_for_public(pub)
    if cooldown_active(b, l):
        return None
    return tier, pub


def _jev_sticky_put(key, tier, pub):
    if not key or not pub or JEV_STICKY_TTL <= 0:
        return
    with _JEV_STICKY_LOCK:
        if len(_JEV_STICKY) > 512:
            _JEV_STICKY.clear()
        _JEV_STICKY[key] = (time.time() + JEV_STICKY_TTL, tier, pub)


def run_jev_routing(messages, requested_model=None, request_body=None):
    # Chama o Jev 1x (fan-out: tier + cheap_fits + um Noul por candidato da
    # shortlist) e devolve a decisao. Nunca levanta: falha vira ok=False.
    decision = {"ok": False, "mode": JEV_MODE, "tier": None, "suggested_model": None,
                "suggested_route": None, "cheap_fits": None, "response_model": None,
                "usage": None, "latency_ms": None, "error": None,
                "requested_model": str(requested_model or ""), "applied": False,
                "retry_slim": False, "sticky_hit": False, "suggested_free": False}
    started = time.time()
    key = jev_api_key()
    if not key:
        decision["error"] = "missing_key"
        decision["latency_ms"] = int((time.time() - started) * 1000)
        _jev_record_decision(decision)
        return decision
    try:
        payload, tiers = _jev_build_request(messages, request_body=request_body)
    except Exception as exc:
        decision["error"] = f"build:{type(exc).__name__}"[:160]
        decision["latency_ms"] = int((time.time() - started) * 1000)
        _jev_record_decision(decision)
        return decision
    def _call(_payload):
        _body = json.dumps(_payload, ensure_ascii=False).encode("utf-8")
        _req = urllib.request.Request(JEV_URL, data=_body, method="POST",
                                      headers={"Authorization": "Bearer " + key,
                                               "Content-Type": "application/json",
                                               "Accept": "application/json"})
        with urllib.request.urlopen(_req, timeout=JEV_TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8", "replace") or "{}")

    data = None
    try:
        data = _call(payload)
    except Exception as exc:
        status = getattr(exc, "code", None) or getattr(exc, "status", None)
        detail = _jev_error_detail(exc)
        if status == 400:
            try:
                payload = _jev_slim_payload(payload)
                data = _call(payload)
                decision["retry_slim"] = True
            except Exception as exc2:
                decision["error"] = ((f"HTTP {status}: {detail}" if detail else f"HTTP {status}")
                                      if status else (detail or type(exc2).__name__))[:300]
                decision["latency_ms"] = int((time.time() - started) * 1000)
                _jev_record_decision(decision)
                return decision
        else:
            decision["error"] = ((f"HTTP {status}: {detail}" if detail else f"HTTP {status}")
                                  if status else (detail or type(exc).__name__))[:300]
            decision["latency_ms"] = int((time.time() - started) * 1000)
            _jev_record_decision(decision)
            return decision
    decision["latency_ms"] = int((time.time() - started) * 1000)
    tier_ans, cheap = _jev_parse_answers(data)
    if tier_ans is None and cheap is None:
        decision["error"] = "invalid_response"
        _jev_record_decision(decision)
        return decision
    desired = _jev_desired_tier(tier_ans, cheap)
    state_after = payload.get("state") if isinstance(payload, dict) else {}
    shortlist = (state_after or {}).get("shortlist") or []
    fits = _jev_parse_fits(data, shortlist)
    free_entries = (state_after or {}).get("free_model_details") or []
    actual_tier, pub, route_tuple = (None, None, None)
    pick_reason = "tier_fallback"
    if fits:
        ptier, ppub, proute = _jev_pick_best(fits, tiers, free_entries,
                                             (state_after or {}).get("requirements") or {})
        if ppub is not None:
            actual_tier, pub, route_tuple = ptier, ppub, proute
            pick_reason = "per_candidate_utility"
    if pub is None:
        actual_tier, pub, route_tuple = _jev_suggested_route(desired, tiers, free_entries)
    decision.update({
        "ok": pub is not None,
        "tier": desired,
        "actual_tier": actual_tier,
        "suggested_model": pub,
        "suggested_route": route_tuple,
        "cheap_fits": cheap,
        "response_model": str(data.get("model") or JEV_MODEL) if isinstance(data, dict) else JEV_MODEL,
        "usage": data.get("usage") if isinstance(data, dict) else None,
        "free_models": [e.get("id") for e in free_entries if isinstance(e, dict)],
        "shortlist": [c.get("id") for c in shortlist if isinstance(c, dict)],
        "candidate_fits": {f["id"]: round(float(f["fit"]), 4) for f in fits},
        "pick_reason": pick_reason if pub is not None else None,
        "suggested_free": bool(pub) and pub in {e.get("id") for e in free_entries if isinstance(e, dict)},
        "requirements": (state_after or {}).get("requirements"),
        "error": None if pub is not None else "no_candidate",
    })
    _jev_record_decision(decision)
    return decision

def resolve_route_with_jev(requested, messages, request_body=None):
    # (backend, rotulo, model_arg, decision|None). off/on-sem-pseudo nao
    # chama o Jev. shadow devolve a rota direta; on+auto/router aplica.
    pseudo = is_jev_pseudo(requested)
    direct = route("") if pseudo else _route_direct(requested)
    if JEV_MODE == "off":
        return direct[0], direct[1], direct[2], None
    if JEV_MODE == "on" and not pseudo:
        return direct[0], direct[1], direct[2], None
    sticky_key = _jev_sticky_key(messages) if pseudo else None
    if JEV_MODE == "on" and pseudo and JEV_STICKY_TTL > 0:
        _hit = _jev_sticky_get(sticky_key)
        if _hit:
            _tier_h, _pub_h = _hit
            _rt = _route_direct(_pub_h)
            with _JEV_STATS_LOCK:
                _JEV_STATS["sticky_hits"] = _JEV_STATS.get("sticky_hits", 0) + 1
            _dec = {"ok": True, "mode": JEV_MODE, "tier": _tier_h, "actual_tier": _tier_h,
                    "suggested_model": _pub_h, "suggested_route": _rt, "cheap_fits": None,
                    "response_model": None, "usage": None, "latency_ms": 0, "error": None,
                    "requested_model": str(requested or ""), "applied": True,
                    "pseudo": True, "fallback_model": direct[1], "sticky_hit": True,
                    "retry_slim": False, "pick_reason": "sticky_cache",
                    "suggested_free": False, "free_models": [], "shortlist": [_pub_h],
                    "candidate_fits": {}, "requirements": None}
            return _rt[0], _rt[1], _rt[2], _dec
    decision = run_jev_routing(messages, requested_model=requested, request_body=request_body)
    if decision is None:
        return direct[0], direct[1], direct[2], None
    decision["pseudo"] = pseudo
    decision["fallback_model"] = direct[1]
    decision["applied"] = False
    with _JEV_STATS_LOCK:
        if _JEV_STATS.get("last"):
            _JEV_STATS["last"]["fallback_model"] = direct[1]
            _JEV_STATS["last"]["pseudo"] = pseudo
    if JEV_MODE == "on" and pseudo and decision.get("ok") and decision.get("suggested_route"):
        with _JEV_STATS_LOCK:
            _JEV_STATS["applied"] += 1
            if _JEV_STATS.get("last"):
                _JEV_STATS["last"]["applied"] = True
        decision["applied"] = True
        _jev_sticky_put(sticky_key, decision.get("actual_tier") or decision.get("tier"),
                        decision.get("suggested_model"))
        sug = decision["suggested_route"]
        return sug[0], sug[1], sug[2], decision
    return direct[0], direct[1], direct[2], decision


def _jev_header_value(value):
    txt = re.sub(r"[^A-Za-z0-9_./:\-]", "_", str(value or ""))[:120]
    return txt or "-"


def jev_transparency_headers(decision):
    if not decision:
        return {}
    headers = {
        "X-Proxy-Jev-Mode": _jev_header_value(decision.get("mode") or JEV_MODE),
        "X-Proxy-Jev-Ok": "true" if decision.get("ok") else "false",
        "X-Proxy-Jev-Applied": "true" if decision.get("applied") else "false",
        "X-Proxy-Jev-Tier": _jev_header_value(decision.get("tier")),
    }
    if decision.get("suggested_model"):
        headers["X-Proxy-Jev-Suggested"] = _jev_header_value(decision.get("suggested_model"))
    if decision.get("fallback_model"):
        headers["X-Proxy-Jev-Fallback"] = _jev_header_value(decision.get("fallback_model"))
    if decision.get("fallback_used"):
        headers["X-Proxy-Jev-Fallback-Used"] = _jev_header_value(decision.get("fallback_used"))
    if decision.get("latency_ms") is not None:
        headers["X-Proxy-Jev-Latency-Ms"] = str(int(decision.get("latency_ms") or 0))
    return headers



def _jev_fallback_route(decision, cur_backend, cur_label, allow_http=True):
    # Um unico retry transparente quando o modelo escolhido pelo Jev leva
    # 429/cota: proximo candidato sem custo/cooldown (o provedor bloqueado
    # sai inteiro pelo escopo de cooldown). None = devolve o erro original.
    if not decision or not decision.get("applied"):
        return None
    seen = set()
    ordered = []
    for src in (decision.get("shortlist") or [], decision.get("free_models") or [],
                [decision.get("suggested_model")], [decision.get("fallback_model")]):
        if isinstance(src, str):
            src = [src]
        for pub in src or []:
            pub = str(pub or "")
            if pub and pub not in seen:
                seen.add(pub)
                ordered.append(pub)
    for pub in ordered:
        if pub == cur_label or is_jev_pseudo(pub):
            continue
        b, l = cooldown_key_for_public(pub)
        if cooldown_active(b, l):
            continue
        rt = _route_direct(pub)
        if not allow_http and rt[0] == "openai_compat":
            continue
        if rt[0] == cur_backend and rt[1] == cur_label:
            continue
        return rt
    alt = _cooldown_alternative(cur_backend, cur_label, None)
    if alt and (allow_http or alt[0] != "openai_compat"):
        return alt
    rt = route("")
    if rt[1] != cur_label and not cooldown_active(rt[0], rt[1]) \
            and (allow_http or rt[0] != "openai_compat"):
        return rt
    return None


def _route_direct(requested):
    """(backend, rotulo devolvido ao cliente, argumento de modelo p/ a CLI ou None)"""
    name = (requested or "").strip()
    if name == "antigravity":
        return "antigravity", "antigravity/flash", "flash"
    if name.startswith("antigravity/"):
        sub = name[len("antigravity/"):]
        return "antigravity", name, sub or "flash"
    if name == "opencode":
        return "opencode", "opencode", None
    if name.startswith("opencode/"):
        sub = name[len("opencode/"):]
        return "opencode", name, sub or None
    if name == "codex":
        return "codex", "codex", None
    if name.startswith("codex/"):
        sub = name[len("codex/"):]
        return "codex", name, sub or None
    if name == "claude":
        return "claude", "claude", None
    if name.startswith("claude/"):
        sub = name[len("claude/"):]
        return "claude", name, sub or None
    if name.startswith("claude-"):
        return "claude", name, name
    if name == "muse":
        return "muse", PUBLIC_MODEL, None
    if name.startswith("muse/"):
        sub = name[len("muse/"):]
        return "muse", sub if sub in MODELS else PUBLIC_MODEL, None
    if name.startswith("muse-"):
        return "muse", name, None
    if "/" in name:
        prov, _, upstream = name.partition("/")
        _refresh_provider_registry()
        if prov in OPENAI_COMPAT_PROVIDERS and provider_configured(prov) and upstream:
            return "openai_compat", name, (prov, upstream)
    if "/" in name:  # provider/model avulso segue o formato do proprio opencode
        return "opencode", name, name
    return "muse", PUBLIC_MODEL if PUBLIC_MODEL in MODELS else MODELS[0], None


def _cooldown_alternative(backend, label, model_arg):
    """Proximo destino quando o resolvido esta em cooldown. None = mantem."""
    if BACKEND_COOLDOWN_S <= 0 or not cooldown_active(backend, label):
        return None
    cands = []
    free = next((m for m in OPENCODE_MODELS if "-free" in m), None)
    cands.append(("opencode", f"opencode/{free}", free) if free else ("opencode", "opencode", None))
    cands.append(("antigravity", "antigravity/flash", "flash"))
    cands.append(("muse", PUBLIC_MODEL, None))
    cands.append(("claude", "claude", None))
    for b, l, a in cands:
        if (b, l) == (backend, label):
            continue
        if not cooldown_active(b, l):
            return (b, l, a)
    return None


def route(requested):
    """(backend, rotulo, argumento). Prefixo explicito sempre vence; o
    fallback de cooldown so age sem modelo no pedido ou com
    PROXY_COOLDOWN_FALLBACK=1."""
    backend, label, model_arg = _route_direct(requested)
    fallback_on = os.environ.get("PROXY_COOLDOWN_FALLBACK", "").strip().lower() in ("1", "true", "on", "yes")
    if fallback_on or not (requested or "").strip():
        alt = _cooldown_alternative(backend, label, model_arg)
        if alt:
            return alt
    return backend, label, model_arg


def text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                if item.get("type") == "text" and item.get("text"):
                    parts.append(item["text"])
                elif item.get("type") in ("image_url", "input_image", "image"):
                    parts.append("[imagem omitida: o proxy nao repassa imagens]")
                elif item.get("text"):
                    parts.append(item["text"])
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(parts)
    return "" if content is None else str(content)


# --- Compactacao local de historico (lossless, deterministica) -----------------
# O headroom so toca a ultima mensagem tool/user; o historico inteiro e
# reenviado a cada turno e seria o maior gasto em coding agents. Estas
# reescritas agem so sobre mensagens ANTIGAS (todas menos as duas ultimas
# nao-vazias) e nunca sobre a ultima mensagem nem sobre system. Sao
# reversiveis (minificacao e csv_schema) verificadas por round-trip antes
# de aceitar, rodam no processo do proxy (sem rede) e sao silenciosas:
# nenhum marcador e inserido, nada e resumido.
_LOCAL_COMPACT_STATS = {"json_minified": 0, "csv_schema": 0, "lines_folded": 0, "blocks": 0, "saved_chars": 0,
                      "system_deduped": 0, "history_digested": 0}


def local_compact_stats():
    return dict(_LOCAL_COMPACT_STATS)


def _fold_run_lines(lines):
    """Colapsa sequencias de >=8 linhas quase-identicas (<=2% diferem) em
    `<primeira>\n[... N linhas similares omitidas ...]`. Reversivel por
    construcao? Nao: e a unica perda local. So roda onde o conteudo e
    homogeneo (barra alta de similaridade); devolve None se nao aplicar."""
    import difflib as _dl
    n = len(lines)
    if n < 16:
        return None
    def _similar(a, b):
        # Logs reais (timestamp+id variando) ficam ~0.94; 0.92 separa
        # repeticao homogenea de texto prosaico distinto.
        return _dl.SequenceMatcher(None, a, b).ratio() >= 0.92
    out, changed, i = [], False, 0
    while i < n:
        j = i + 1
        while j < n and _similar(lines[i], lines[j]):
            j += 1
        run = j - i
        if run >= 8:
            out.append(lines[i])
            out.append(f"[... {run - 1} linhas similares omitidas ...]")
            changed = True
        else:
            out.extend(lines[i:j])
        i = j
    return "\n".join(out) if changed else None


def compact_history_text(text, allow_fold=True):
    """Reescritas LOSSLESS de um bloco antigo; devolve (novo_texto, metros).
    Testa minificacao e tabela csv-schema e fica com a menor; o fold de
    linhas repetitivas so entra quando nenhuma das duas se aplica."""
    stripped = text.strip()
    if len(stripped) < 512:
        return text, []
    candidates = []  # (len, texto, metros)
    _fail = object()
    try:
        value = json.loads(stripped)
    except (ValueError, RecursionError):
        value = _fail
    if isinstance(value, (dict, list)):
        mini = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        if len(mini) < len(stripped):
            candidates.append((len(mini), mini, [("json_minified", len(stripped) - len(mini))]))
        if isinstance(value, list) and value and all(isinstance(v, dict) for v in value):
            keys = list(value[0].keys())
            if (keys and len(set(keys)) == len(keys)
                    and not any(any(c in k for c in '",\n\r') for k in keys)
                    and all(list(v.keys()) == keys for v in value)):
                def _cell(v):
                    if v is None:
                        return ""
                    if isinstance(v, bool):
                        return "true" if v else "false"
                    if isinstance(v, (dict, list)):
                        return None  # aninhado: nao entra na tabela
                    s = str(v)
                    if "\n" in s or "\r" in s:
                        return None  # quebra de linha quebraria o formato
                    if any(c in s for c in '",'):
                        return '"' + s.replace('"', '""') + '"'
                    return s
                rows, ok = [], True
                for v in value:
                    cells = [_cell(v[k]) for k in keys]
                    if any(c is None for c in cells):
                        ok = False
                        break
                    rows.append(",".join(cells))
                if ok:
                    table = "[" + str(len(value)) + "]{" + ",".join(keys) + "}\n" + "\n".join(rows) + "\n"
                    if len(table) < len(stripped):
                        candidates.append((len(table), table, [("csv_schema", len(stripped) - len(table))]))
    if candidates:
        candidates.sort(key=lambda c: c[0])
        _len, best, meters = candidates[0]
        return best, meters
    if allow_fold and "\n" in text and len(text) <= 1_000_000:
        folded = _fold_run_lines(text.splitlines())
        if folded is not None and len(folded) < len(text):
            return folded, [("lines_folded", len(text) - len(folded))]
    return text, []


def compact_history(messages, allow_fold=True):
    """Aplica compact_history_text as mensagens antigas. Protege system,
    developer e as duas ultimas mensagens com texto. Devolve (mensagens,
    chars_economizados) — nao muta a entrada."""
    items = [(i, m) for i, m in enumerate(messages) if isinstance(m, dict)]
    texts = [(i, text_of(m.get("content"))) for i, m in items
             if str(m.get("role") or "user").lower() not in ("system", "developer")]
    texts = [(i, t) for i, t in texts if t.strip()]
    protected = {i for i, _t in texts[-2:]}
    out_messages = list(messages)
    saved = 0
    for idx, m in items:
        if idx in protected or str(m.get("role") or "user").lower() in ("system", "developer"):
            continue
        content = m.get("content")
        if isinstance(content, str):
            new_text, meters = compact_history_text(content, allow_fold)
            if meters and new_text != content:
                new_m = dict(m)
                new_m["content"] = new_text
                out_messages[idx] = new_m
                saved += meters[0][1]
                _LOCAL_COMPACT_STATS[meters[0][0]] += 1
                _LOCAL_COMPACT_STATS["blocks"] += 1
                _LOCAL_COMPACT_STATS["saved_chars"] += meters[0][1]
        elif isinstance(content, list):
            new_parts, changed = [], False
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                    new_text, meters = compact_history_text(part["text"], allow_fold)
                    if meters and new_text != part["text"]:
                        np_ = dict(part)
                        np_["text"] = new_text
                        new_parts.append(np_)
                        changed = True
                        saved += meters[0][1]
                        _LOCAL_COMPACT_STATS[meters[0][0]] += 1
                        _LOCAL_COMPACT_STATS["blocks"] += 1
                        _LOCAL_COMPACT_STATS["saved_chars"] += meters[0][1]
                        continue
                new_parts.append(part)
            if changed:
                new_m = dict(m)
                new_m["content"] = new_parts
                out_messages[idx] = new_m
    return out_messages, saved



# --- Economia maxima LOCAL (so nivel maxima; variantes seguras do teste) ------
# Validado em benchmark isolado (system repetitivo ~12k chars + historico
# longo): dedupe conservador do system cortou ~81% dos tokens preservando
# as instrucoes criticas; digest cortou ~45% preservando os fatos-chave.
# Adversariais reprovaram e foram corrigidos: fences ``` sao preservadas
# byte a byte, digest nunca expande, e fold de similares roda antes do
# extrativo (preserva fatos isolados). O modo agressivo (remover secoes
# de ferramentas/truncar) PERDEU instrucoes no teste e NAO foi usado.
_SLIM_KEYS = ("decis", "decid", "erro", "error", "falh", "timeout", "refused", "sk-", "token",
              "porta", "sqlite", "branch", "resp_id", "validate", "manter", "usar", "nunca", "sempre")


def slim_system(text):
    """Dedupe conservador de system/developer (nivel maxima): reduz
    whitespace excessivo e remove paragrafos/linhas exatos repetidos
    FORA de blocos ``` fence ``` (preservados byte a byte). Nao remove
    secoes nem trunca."""
    if not text or len(text) < 512:
        return text
    # blocos: ("fence", linhas) preservado | ("text", paragrafo de linhas)
    blocks = []
    para = []
    fence = None
    def flush_para():
        if para:
            blocks.append(("text", list(para)))
            para.clear()
    for line in text.splitlines():
        stripped = line.strip()
        if fence is not None:
            fence.append(line)
            if stripped.startswith("```"):
                blocks.append(("fence", fence))
                fence = None
            continue
        if stripped.startswith("```"):
            flush_para()
            fence = [line]
            continue
        if stripped == "":
            flush_para()
            continue
        para.append(line.rstrip())
    flush_para()
    if fence is not None:
        blocks.append(("fence", fence))
    seen_paras = set()
    out_blocks = []
    for kind, blines in blocks:
        if kind == "fence":
            out_blocks.append("\n".join(blines))
            continue
        key = re.sub(r"\s+", " ", "\n".join(blines).strip()).lower()
        if key and key in seen_paras:
            continue
        if key:
            seen_paras.add(key)
        kept, seen_lines = [], set()
        for line in blines:
            lk = re.sub(r"\s+", " ", line.strip()).lower()
            if lk and len(lk) > 12 and lk in seen_lines:
                continue
            if lk:
                seen_lines.add(lk)
            kept.append(line.rstrip())
        out_blocks.append("\n".join(kept))
    result = "\n\n".join(out_blocks)
    return result if len(result) < len(text) else text

def _segments_of(text):
    segs = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if len(line) <= 260:
            segs.append(line)
        else:
            for part in re.split(r"(?<=[.!?])\s+", line):
                part = part.strip()
                if part:
                    segs.append(part[:360])
    return segs


def _extractive_turn(text, cap=420):
    if len(text) <= cap:
        return text
    uniq, seen = [], set()
    for idx, seg in enumerate(_segments_of(text)):
        key = re.sub(r"\s+", " ", seg.lower())
        if key in seen:
            continue
        seen.add(key)
        uniq.append((idx, seg))
    if not uniq:
        return text[:cap]
    scored = []
    for idx, seg in uniq:
        score = sum(2 for k in _SLIM_KEYS if k in seg.lower()) + min(len(seg), 120) / 120
        if idx < 2:
            score += 2
        if idx >= uniq[-1][0] - 1:
            score += 2
        scored.append((score, idx, seg))
    picks = {idx for _sc, idx, _sg in sorted(scored, reverse=True)[:4]}
    stride = max(1, len(uniq) // 4)
    for pos in range(0, len(uniq), stride):
        picks.add(uniq[pos][0])
    picks.add(uniq[0][0]); picks.add(uniq[-1][0])
    chosen = [(idx, seg) for idx, seg in uniq if idx in picks]
    score_by_idx = {idx: sc for sc, idx, _sg in scored}
    def render(ch):
        return "\n".join(sg for _ix, sg in ch)
    while len(render(chosen)) > cap and len(chosen) > 2:
        drop = min(chosen[1:-1], key=lambda x: score_by_idx.get(x[0], 0))[0]
        chosen = [c for c in chosen if c[0] != drop]
    out = render(chosen)
    if len(out) > cap:
        out = out[:cap]
        return out + "\n[... resumo extrativo da conversa antiga ...]"
    return out


def _digest_turn(text, cap=420):
    """Digest de um turno antigo: lossless -> fold de linhas similares
    (preserva linhas distintas, ex.: um fato isolado) -> so em ultimo
    caso, extrativo com cobertura. Nunca expande."""
    if len(text) <= cap:
        return text
    minimized, _meters = compact_history_text(text, allow_fold=False)
    text = minimized
    if len(text) <= cap:
        return text
    folded = _fold_run_lines(text.splitlines())
    if folded and len(folded) < len(text):
        text = folded
    if len(text) <= cap * 3:
        return text
    return _extractive_turn(text, cap)

def digest_history(messages, keep_last=6, cap=420):
    """Digest extrativo das mensagens antigas (nivel maxima): resume cada
    mensagem antiga fora das ultimas `keep_last` nao-system. System/
    developer e as mensagens recentes passam intactos. So e aplicado se
    economizar de fato (nunca expande o prompt). Devolve (msgs, salvos)."""
    dicts = [m for m in messages if isinstance(m, dict)]
    if len(dicts) != len(messages):
        return list(messages), 0
    sys_msgs = [m for m in dicts
                if str(m.get("role") or "user").lower() in ("system", "developer")]
    rest = [m for m in dicts
            if str(m.get("role") or "user").lower() not in ("system", "developer")]
    if len(rest) <= keep_last:
        return list(messages), 0
    cut = len(rest) - keep_last
    old, recent = rest[:cut], rest[cut:]
    old_chars = sum(len(text_of(m.get("content"))) for m in old)
    if old_chars < 2000:
        return list(messages), 0
    lines = []
    for m in old:
        t = text_of(m.get("content")).strip()
        if t:
            lines.append(f"{m.get('role') or 'user'}: {_digest_turn(t, cap)}")
    if not lines:
        return list(messages), 0
    digest = {"role": "system",
              "content": "Resumo extrativo das mensagens antigas:\n" + "\n".join(lines)}
    before_total = sum(len(text_of(m.get("content"))) for m in dicts)
    after_total = (sum(len(text_of(m.get("content"))) for m in sys_msgs)
                   + len(digest["content"])
                   + sum(len(text_of(m.get("content"))) for m in recent))
    saved = before_total - after_total
    if saved <= 0:
        return list(messages), 0
    _LOCAL_COMPACT_STATS["history_digested"] += 1
    _LOCAL_COMPACT_STATS["saved_chars"] += saved
    return sys_msgs + [digest] + recent, saved

def apply_maxima_local(messages):
    """Nivel maxima: dedupe do system + digest do historico antigo.
    Devolve (mensagens, chars salvos). Nao muta a entrada."""
    saved = 0
    stage = []
    for m in messages:
        if isinstance(m, dict) and str(m.get("role") or "user").lower() in ("system", "developer"):
            content = m.get("content")
            if isinstance(content, str):
                new_text = slim_system(content)
                if new_text != content:
                    saved += len(content) - len(new_text)
                    _LOCAL_COMPACT_STATS["system_deduped"] += 1
                    _LOCAL_COMPACT_STATS["saved_chars"] += len(content) - len(new_text)
                    nm = dict(m); nm["content"] = new_text
                    stage.append(nm); continue
            elif isinstance(content, list):
                new_parts, changed = [], False
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                        nt = slim_system(part["text"])
                        if nt != part["text"]:
                            saved += len(part["text"]) - len(nt)
                            _LOCAL_COMPACT_STATS["system_deduped"] += 1
                            _LOCAL_COMPACT_STATS["saved_chars"] += len(part["text"]) - len(nt)
                            np_ = dict(part); np_["text"] = nt
                            new_parts.append(np_); changed = True; continue
                    new_parts.append(part)
                if changed:
                    nm = dict(m); nm["content"] = new_parts
                    stage.append(nm); continue
        stage.append(m)
    stage, d_saved = digest_history(stage)
    saved += d_saved
    return stage, saved

def build_prompt(messages):
    parts = [(str(m.get("role") or "user").lower(), text_of(m.get("content"))) for m in messages if isinstance(m, dict)]
    parts = [(role, text) for role, text in parts if text.strip()]
    if not parts:
        raise ValueError("nenhuma mensagem com texto")
    if len(parts) == 1 and parts[0][0] == "user":
        return parts[0][1]
    labels = {"system": "System", "developer": "System", "user": "User", "assistant": "Assistant", "tool": "Tool result"}
    transcript = "\n\n".join(f"{labels.get(role, role.title())}: {text}" for role, text in parts)
    return transcript + "\n\nContinue a conversa e responda a ultima mensagem do usuario."


def muse_args(model, prompt_file, jsonl, write_mode=None, workspace=None):
    # Web fora sempre. Shell/escrita so existem no modo workspace -- e o sandbox
    # do muse (padrao ligado) continua confinado ao --workspace da sessao.
    args = [MUSE_BIN, "exec", "--provider", PROVIDER,
            "--disable-web-tools",
            "--disable-reminders", "--disable-request-user-input",
            "--no-foreign-personal-context", "--no-session-log",
            "--prompt-file", prompt_file, "--workspace", workspace or WORKSPACE]
    if _mode_or_global(write_mode) == "readonly":
        args += ["--disable-shell", "--disable-write"]
    if PROVIDER != "echo" and PASS_MODEL:
        args += ["--model", PASS_MODEL]
    if EFFORT:
        args += ["--reasoning-effort", EFFORT]
    if jsonl:
        args += ["--json"]
    return args


class MuseError(Exception):
    def __init__(self, message, status=502, retry_after=None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


def _parse_retry_after(value):
    # Retry-After em segundos ou HTTP-date -> segundos (float) ou None.
    if value is None:
        return None
    txt = str(value).strip()
    if not txt:
        return None
    try:
        secs = float(txt)
        return secs if secs >= 0 else None
    except ValueError:
        pass
    try:
        from email.utils import parsedate_to_datetime
        dt = parsedate_to_datetime(txt)
        if dt is not None:
            import datetime as _dt
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=_dt.timezone.utc)
            return max(0.0, dt.timestamp() - time.time())
    except Exception:
        return None
    return None


def _provider_http_error(name, exc):
    """MuseError com o status HTTP original do provedor (401/429/5xx...)."""
    status = getattr(exc, "code", 502) or 502
    raw = b""
    try:
        raw = exc.read() or b""
    except Exception:
        raw = b""
    message = ""
    try:
        data = json.loads(raw.decode("utf-8", "replace") or "{}")
        err = data.get("error") if isinstance(data, dict) else None
        if isinstance(err, dict):
            message = str(err.get("message") or "")
        elif isinstance(err, str):
            message = err
    except Exception:
        message = raw.decode("utf-8", "replace").strip()
    retry_after = None
    _hdrs = getattr(exc, "headers", None) or getattr(exc, "hdrs", None)
    if _hdrs is not None:
        try:
            retry_after = _parse_retry_after(_hdrs.get("Retry-After") or _hdrs.get("retry-after"))
        except Exception:
            retry_after = None
    return MuseError(f"{name} falhou ({status}): {(message or 'erro do provedor')[:300]}", status=status, retry_after=retry_after)


def _provider_headers(name, with_body=False):
    cfg = OPENAI_COMPAT_PROVIDERS[name]
    headers = {"Accept": "application/json"}
    key = provider_api_key(name)
    if key:
        headers["Authorization"] = "Bearer " + key
    if with_body:
        headers["Content-Type"] = "application/json"
    return headers



def _sanitize_tool_arguments(args):
    # Retorna (arguments_str_valida, reparou?). dict/list viram JSON;
    # string vazia/invalida (ex.: truncada pelo limite de saida) vira {}.
    if isinstance(args, str):
        txt = args.strip()
        if not txt:
            return "{}", True
        try:
            json.loads(txt)
            return args, False
        except ValueError:
            return "{}", True
    if args is None:
        return "{}", True
    try:
        return json.dumps(args, ensure_ascii=False), True
    except (TypeError, ValueError):
        return "{}", True


def _sanitize_tool_call(call):
    # Normaliza UM tool_call/function_call. None = descartar a chamada.
    if not isinstance(call, dict):
        return None, False
    fn = call.get("function")
    repaired = False
    if not isinstance(fn, dict):
        # formato legado solto {name, arguments}
        if call.get("name"):
            fn = {"name": call.get("name"), "arguments": call.get("arguments")}
            repaired = True
        else:
            return None, True
    name = fn.get("name")
    if not isinstance(name, str) or not name.strip():
        return None, True
    clean_args, fixed = _sanitize_tool_arguments(fn.get("arguments"))
    repaired = repaired or fixed
    out = dict(call)
    out["type"] = out.get("type") or "function"
    out["function"] = {"name": name, "arguments": clean_args}
    if fn.get("name") != name:
        repaired = True
    return out, repaired


def sanitize_tool_calls_in_messages(messages):
    # Copia profunda das mensagens reparando tool_calls/function_call com
    # arguments invalido (truncado pelo limite de saida, objeto em vez de
    # string, vazio...). Sem reparo, devolve a lista original intacta.
    # Retorna (mensagens, reparos). Nao muta a entrada.
    import copy as _copy
    if not isinstance(messages, list):
        return messages, 0
    repaired_total = 0
    changed = False
    out_messages = []
    for msg in messages:
        if not isinstance(msg, dict):
            out_messages.append(msg)
            continue
        msg_changed = False
        new_msg = msg
        for key in ("tool_calls",):
            calls = msg.get(key)
            if isinstance(calls, list) and calls:
                cleaned = []
                for call in calls:
                    clean_call, fixed = _sanitize_tool_call(call)
                    if fixed:
                        repaired_total += 1
                    if clean_call is not None:
                        cleaned.append(clean_call)
                        if fixed:
                            msg_changed = True
                    else:
                        msg_changed = True
                if cleaned != calls:
                    msg_changed = True
                if msg_changed and new_msg is msg:
                    new_msg = _copy.deepcopy(msg)
                if msg_changed:
                    if cleaned:
                        new_msg[key] = cleaned
                    else:
                        new_msg.pop(key, None)
        fc = msg.get("function_call")
        if isinstance(fc, dict):
            clean_fc, fixed = _sanitize_tool_call({"function": fc})
            if fixed:
                repaired_total += 1
            if msg_changed is False and not fixed and clean_fc is not None:
                pass
            if clean_fc is None:
                if new_msg is msg:
                    new_msg = _copy.deepcopy(msg)
                new_msg.pop("function_call", None)
                msg_changed = True
            elif fixed:
                if new_msg is msg:
                    new_msg = _copy.deepcopy(msg)
                new_msg["function_call"] = {"name": clean_fc["function"]["name"],
                                            "arguments": clean_fc["function"]["arguments"]}
                msg_changed = True
        if msg_changed:
            changed = True
        out_messages.append(new_msg if msg_changed else msg)
    return (out_messages if changed else messages), repaired_total


def _sanitize_tool_calls_in_payload(payload):
    if not isinstance(payload, dict):
        return payload, 0
    msgs = payload.get("messages")
    if not isinstance(msgs, list):
        return payload, 0
    cleaned, n = sanitize_tool_calls_in_messages(msgs)
    if not n:
        return payload, 0
    new_payload = dict(payload)
    new_payload["messages"] = cleaned
    return new_payload, n


def _sanitize_tool_calls_in_response(data):
    # Resposta completa (nao-stream): tool_calls do assistente com
    # arguments truncado/invalido viram {} em vez de quebrar o proximo turno.
    if not isinstance(data, dict):
        return data, 0
    total = 0
    new_data = data
    choices = data.get("choices")
    if not isinstance(choices, list):
        return data, 0
    new_choices = []
    changed = False
    for ch in choices:
        if not isinstance(ch, dict):
            new_choices.append(ch)
            continue
        msg = ch.get("message")
        if not isinstance(msg, dict):
            new_choices.append(ch)
            continue
        cleaned_msg, n = sanitize_tool_calls_in_messages([msg])
        total += n
        if n:
            changed = True
            new_ch = dict(ch)
            new_ch["message"] = cleaned_msg[0]
            new_choices.append(new_ch)
        else:
            new_choices.append(ch)
    if changed:
        new_data = dict(data)
        new_data["choices"] = new_choices
    return new_data, total


def run_openai_compat(provider_name, upstream_model, request_body):
    """POST chat/completions ao provedor, repassando o corpo (ja comprimido)
    quase intacto — tools/temperature/max_tokens/usage preservados. So o
    model volta reescrito para o id prefixado."""
    _refresh_provider_registry()
    cfg = OPENAI_COMPAT_PROVIDERS.get(provider_name)
    if not cfg or not provider_configured(provider_name):
        raise MuseError(f"provedor {provider_name} nao configurado", status=503)
    payload, n_repaired = _sanitize_tool_calls_in_payload(dict(request_body or {}))
    if n_repaired:
        print(f"llm-proxy: tool_calls reparados antes de {provider_name}: {n_repaired}", file=sys.stderr)
    payload["model"] = upstream_model
    payload["stream"] = False
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(cfg["base_url"] + "/chat/completions", data=body,
                                        
                                 headers=_provider_headers(provider_name, with_body=True), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        raise _provider_http_error(provider_name, exc) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise MuseError(f"{provider_name} indisponivel: {exc}", status=502) from None
    data, n_fixed_resp = _sanitize_tool_calls_in_response(data)
    if n_fixed_resp:
        print(f"llm-proxy: tool_calls reparados na resposta de {provider_name}: {n_fixed_resp}", file=sys.stderr)
    if isinstance(data, dict):
        data["model"] = f"{provider_name}/{upstream_model}"
    return data


def open_openai_compat_stream(provider_name, upstream_model, request_body):
    """Abre o stream do provedor e devolve a resposta (iteravel por linhas).
    Erros antes dos headers viram MuseError com o status original."""
    _refresh_provider_registry()
    cfg = OPENAI_COMPAT_PROVIDERS.get(provider_name)
    if not cfg or not provider_configured(provider_name):
        raise MuseError(f"provedor {provider_name} nao configurado", status=503)
    payload, n_repaired = _sanitize_tool_calls_in_payload(dict(request_body or {}))
    if n_repaired:
        print(f"llm-proxy: tool_calls reparados antes de {provider_name}: {n_repaired}", file=sys.stderr)
    payload["model"] = upstream_model
    payload["stream"] = True
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(cfg["base_url"] + "/chat/completions", data=body,
                                        
                                 headers=_provider_headers(provider_name, with_body=True), method="POST")
    try:
        return urllib.request.urlopen(req, timeout=TIMEOUT)
    except urllib.error.HTTPError as exc:
        raise _provider_http_error(provider_name, exc) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise MuseError(f"{provider_name} indisponivel: {exc}", status=502) from None


def compat_response_text(data):
    try:
        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or choice.get("delta") or {}
        content = msg.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
    except Exception:
        pass
    return ""


def _muse_usage_from_payload(payload):
    """Tokens reais do evento run.usage do Muse (payload.models[])."""
    if not isinstance(payload, dict):
        return None, None
    tin = tout = 0
    seen = False
    for m in payload.get("models") or []:
        if not isinstance(m, dict):
            continue
        i = _num(m.get("input_tokens")); o = _num(m.get("output_tokens"))
        if i is None and o is None:
            continue
        seen = True
        tin += int(i or 0); tout += int(o or 0)
    return (tin, tout) if seen else (None, None)


def _muse_label(public_model):
    mid = str(public_model or "").strip()
    return mid if mid.startswith("muse") else PUBLIC_MODEL


def run_muse(model, prompt, write_mode=None, workspace=None):
    """Chamada simples via JSONL (mesmo caminho do streaming): devolve o
    texto final e registra o uso real do evento run.usage quando vem."""
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as fh:
        fh.write(prompt)
        prompt_file = fh.name
    try:
        proc = subprocess.run(muse_args(model, prompt_file, jsonl=True, write_mode=write_mode, workspace=workspace),
                              capture_output=True, text=True, timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        raise MuseError(f"muse demorou mais de {TIMEOUT}s e foi interrompido")
    finally:
        os.unlink(prompt_file)
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-5:]
        raise MuseError("muse exec falhou: " + " | ".join(tail))
    seen_text = ""
    tin = tout = None
    for line in (proc.stdout or "").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        payload = event.get("payload") or {}
        ptype = event.get("payload_type") or ""
        if ptype == "run.usage":
            tin, tout = _muse_usage_from_payload(payload)
        elif ptype in ("run.output.delta", "run.terminal.completed"):
            t = payload.get("text") or ""
            if t:
                seen_text += t[len(seen_text):] if t.startswith(seen_text) else t
    if tin is not None or tout is not None:
        record_usage_model(_muse_label(model), "muse", tin, tout, real=True)
    return seen_text.strip() or proc.stdout.strip()


def iter_muse_deltas(model, prompt, write_mode=None, workspace=None):
    """Streaming: le o JSONL do muse e rende so os trechos novos de texto."""
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as fh:
        fh.write(prompt)
        prompt_file = fh.name
    proc = subprocess.Popen(muse_args(model, prompt_file, jsonl=True, write_mode=write_mode, workspace=workspace),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    seen = ""
    try:
        for line in proc.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            payload = event.get("payload") or {}
            if event.get("payload_type") == "run.usage":
                _tin, _tout = _muse_usage_from_payload(payload)
                if _tin is not None or _tout is not None:
                    record_usage_model(_muse_label(model), "muse", _tin, _tout, real=True)
                continue
            text = ""
            if event.get("payload_type") == "run.output.delta":
                text = payload.get("text") or ""
            elif event.get("payload_type") == "run.terminal.completed":
                text = payload.get("text") or ""
            if not text:
                continue
            # aceita delta incremental ou cumulativo sem duplicar
            fresh = text[len(seen):] if text.startswith(seen) else text
            if fresh:
                seen += fresh
                yield fresh
        proc.wait(timeout=10)
    finally:
        os.unlink(prompt_file)
        if proc.poll() is None:
            proc.kill()
    if proc.returncode not in (0, None):
        tail = (proc.stderr.read() or "").strip().splitlines()[-5:] if proc.stderr else []
        raise MuseError("muse exec falhou: " + " | ".join(tail))


ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def json_error_message(line):
    try:
        data = json.loads(line)
    except ValueError:
        return None
    current = data.get("error") if isinstance(data, dict) else None
    while isinstance(current, dict):
        message = current.get("message")
        if isinstance(message, str) and message.strip() and not message.lstrip().startswith("{"):
            return message.strip()
        current = current.get("data") or current.get("error")
    return None


def backend_error(name, proc):
    raw = ANSI_RE.sub("", proc.stderr or proc.stdout or "")
    lines = []
    for ln in raw.splitlines():
        ln = ln.strip()
        if not ln or ln.startswith(("Warning:", "Ripgrep is not available", "Loaded cached credentials")):
            continue
        lines.append(json_error_message(ln) or ln)
    _status = _classify_backend_status(raw) or 502
    return MuseError(f"{name} falhou: " + " | ".join(lines[-3:]), status=_status)


def opencode_args(model_arg, prompt, write_mode=None):
    mode = _mode_or_global(write_mode)
    agent = OPENCODE_AGENT or ("build" if mode == "workspace" else "plan")
    args = [OPENCODE_BIN, "run", "--agent", agent, "--format", "json"]
    if mode == "workspace":
        args += ["--auto"]  # auto-aprova permissoes nao negadas (agente build, no workspace)
    if model_arg:
        args += ["-m", model_arg]
    args += [prompt]
    return args


def run_opencode(model_arg, prompt, write_mode=None, workspace=None, usage_label=None):
    args = opencode_args(model_arg, prompt, write_mode=write_mode)
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=TIMEOUT,
                              stdin=subprocess.DEVNULL, cwd=workspace or WORKSPACE)
    except FileNotFoundError:
        raise MuseError("opencode CLI nao encontrado no PATH")
    except subprocess.TimeoutExpired:
        raise MuseError(f"opencode demorou mais de {TIMEOUT}s e foi interrompido")
    if proc.returncode != 0:
        raise backend_error("opencode", proc)
    parts, order = {}, []
    oc_tin = oc_tout = 0
    oc_seen = False
    for line in (proc.stdout or "").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "step_finish":
            _p = event.get("part") if isinstance(event.get("part"), dict) else event
            _t = _p.get("tokens") if isinstance(_p, dict) else None
            if isinstance(_t, dict):
                _cache = _t.get("cache") if isinstance(_t.get("cache"), dict) else {}
                _i = _num(_t.get("input")); _o = _num(_t.get("output")); _r = _num(_t.get("reasoning"))
                if _i is not None or _o is not None:
                    oc_seen = True
                    oc_tin += int(_i or 0) + int(_num(_cache.get("read")) or 0) + int(_num(_cache.get("write")) or 0)
                    oc_tout += int(_o or 0) + int(_r or 0)
            continue
        part = event.get("part") if isinstance(event.get("part"), dict) else event
        if isinstance(part, dict) and part.get("type") == "text" and part.get("text"):
            key = part.get("id") or event.get("messageID") or f"part{len(order)}"
            if key not in parts:
                order.append(key)
            parts[key] = part["text"]  # texto da parte vem cumulativo; ultima versao vale
    if oc_seen:
        record_usage_model(usage_label or (f"opencode/{model_arg}" if model_arg else "opencode"),
                           "opencode", oc_tin, oc_tout, real=True)
    text = "".join(parts[key] for key in order).strip()
    return text or proc.stdout.strip()


def codex_args(model_arg, prompt, write_mode=None):
    # Sandbox explicita nos dois modos (nao depende do config do usuario):
    # workspace-write confina escrita/shell a cwd; read-only = historico.
    args = [CODEX_BIN, "exec", "--ephemeral", "--skip-git-repo-check",
            "--sandbox", "workspace-write" if _mode_or_global(write_mode) == "workspace" else "read-only"]
    args += ["--json"]
    if model_arg:
        args += ["-m", model_arg]
    args += ["-"]
    return args


def run_codex(model_arg, prompt, write_mode=None, workspace=None, usage_label=None):
    # codex exec sem tela, prompt por stdin ("-"): padrao documentado p/ script.
    # --json (codex_args) expoe agent_message + turn.completed com usage real;
    # versao antiga sem a flag cai p/ stdout puro numa segunda tentativa.
    args = codex_args(model_arg, prompt, write_mode=write_mode)

    def _once(argv):
        return subprocess.run(argv, input=prompt, capture_output=True, text=True, timeout=TIMEOUT,
                              cwd=workspace or WORKSPACE)

    try:
        proc = _once(args)
    except FileNotFoundError:
        raise MuseError("codex nao encontrado: instale com `npm i -g @openai/codex` ou defina CODEX_BIN")
    except subprocess.TimeoutExpired:
        raise MuseError(f"codex demorou mais de {TIMEOUT}s e foi interrompido")
    _errtxt = ((proc.stderr or "") + (proc.stdout or "")).lower()
    if proc.returncode != 0 and "--json" in args and "--json" in _errtxt and ("unexpected" in _errtxt or "unknown" in _errtxt or "unrecognized" in _errtxt):
        try:
            proc = _once([a for a in args if a != "--json"])
        except (FileNotFoundError, subprocess.TimeoutExpired):
            raise backend_error("codex", proc)
    if proc.returncode != 0:
        raise backend_error("codex", proc)
    texts = []
    tin = tout = None
    for line in (proc.stdout or "").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        etype = event.get("type") or ""
        if etype in ("item.completed", "agent_message"):
            _it = event.get("item") if isinstance(event.get("item"), dict) else event
            _txt = ""
            if isinstance(_it, dict):
                _c = _it.get("content")
                if isinstance(_c, str):
                    _txt = _c
                elif isinstance(_c, list):
                    _txt = "".join(str(pt.get("text", "")) for pt in _c if isinstance(pt, dict) and pt.get("text"))
                elif isinstance(_it.get("text"), str):
                    _txt = _it["text"]
            if _txt.strip():
                texts.append(_txt.strip())
        elif etype == "turn.completed":
            _u = event.get("usage") if isinstance(event.get("usage"), dict) else None
            if isinstance(_u, dict):
                _i = _num(_u.get("input_tokens")); _o = _num(_u.get("output_tokens"))
                if _i is not None or _o is not None:
                    tin, tout = int(_i or 0), int(_o or 0)
    if tin is not None or tout is not None:
        record_usage_model(usage_label or (f"codex/{model_arg}" if model_arg else "codex"), "codex", tin, tout, real=True)
    return "\n".join(texts).strip() or proc.stdout.strip()


def claude_args(model_arg, prompt, write_mode=None):
    # claude -p sem tela, JSON oficial (resposta no campo result).
    # workspace: acceptEdits (edita sem prompts); readonly: dontAsk (nega o que pediria aprovacao).
    args = [CLAUDE_BIN, "-p", prompt, "--output-format", "json",
            "--permission-mode", "acceptEdits" if _mode_or_global(write_mode) == "workspace" else "dontAsk"]
    if model_arg:
        args += ["--model", model_arg]
    return args


def run_claude(model_arg, prompt, write_mode=None, workspace=None, usage_label=None):
    args = claude_args(model_arg, prompt, write_mode=write_mode)
    env = dict(os.environ)
    # shortcut: o OpenBot aponta CLAUDE_CONFIG_DIR p/ uma config isolada propria;
    # o login do usuario mora em ~/.claude, entao esse desvio e removido aqui.
    if "provider-homes" in env.get("CLAUDE_CONFIG_DIR", ""):
        env.pop("CLAUDE_CONFIG_DIR", None)
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=TIMEOUT,
                              stdin=subprocess.DEVNULL, cwd=workspace or WORKSPACE, env=env)
    except FileNotFoundError:
        raise MuseError("claude nao encontrado no PATH")
    except subprocess.TimeoutExpired:
        raise MuseError(f"claude demorou mais de {TIMEOUT}s e foi interrompido")
    if proc.returncode != 0:
        raise backend_error("claude", proc)
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        return proc.stdout.strip()
    if isinstance(data, dict):
        result = data.get("result")
        if data.get("is_error"):
            raise MuseError(f"claude falhou: {str(result or data.get('subtype') or 'erro')[:300]}")
        _u = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        _tin = _num(_u.get("input_tokens")); _rout = _num(_u.get("output_tokens"))
        _cread = _num(_u.get("cache_read_input_tokens")); _ccreate = _num(_u.get("cache_creation_input_tokens"))
        _reported = _num(data.get("total_cost_usd"))
        if _tin is not None or _rout is not None or _reported is not None:
            _total_in = int(_tin) + int(_cread or 0) + int(_ccreate or 0) if _tin is not None else None
            record_usage_model(usage_label or (f"claude/{model_arg}" if model_arg else "claude"), "claude",
                               _total_in, int(_rout) if _rout is not None else None, real=True,
                               reported_cost_usd=_reported)
        if isinstance(result, str):
            return result.strip()
    return proc.stdout.strip()


def run_backend(backend, model_arg, label, prompt, write_mode=None, workspace=None):
    if backend == "antigravity":
        return run_antigravity(model_arg, prompt, write_mode=write_mode, workspace=workspace, usage_label=label)
    if backend == "opencode":
        return run_opencode(model_arg, prompt, write_mode=write_mode, workspace=workspace, usage_label=label)
    if backend == "codex":
        return run_codex(model_arg, prompt, write_mode=write_mode, workspace=workspace, usage_label=label)
    if backend == "claude":
        return run_claude(model_arg, prompt, write_mode=write_mode, workspace=workspace, usage_label=label)
    return run_muse(label, prompt, write_mode=write_mode, workspace=workspace)


def iter_backend_deltas(backend, model_arg, label, prompt, write_mode=None, workspace=None):
    if backend == "muse":
        yield from iter_muse_deltas(label, prompt, write_mode=write_mode, workspace=workspace)
    else:  # shortcut: os demais backends so entregam no fim; o cliente recebe em 1 pedaco
        text = run_backend(backend, model_arg, label, prompt, write_mode=write_mode, workspace=workspace)
        if text:
            yield text


def completion_body(model, content, cid, backend=""):
    _tin, _tout, _rcost = take_last_usage(backend) if backend else (None, None, None)
    return {
        "id": cid, "object": "chat.completion", "created": int(time.time()), "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": int(_tin or 0), "completion_tokens": int(_tout or 0),
                  "total_tokens": int((_tin or 0) + (_tout or 0))},
    }


def chunk_body(model, cid, delta, finish_reason=None):
    return {
        "id": cid, "object": "chat.completion.chunk", "created": int(time.time()), "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }



def anthropic_to_openai(body):
    """Converte o corpo /v1/messages (Anthropic) na lista de mensagens que
    build_prompt ja entende. system vira role system; blocos tool_result
    viram mensagens role tool; tool_use vira nota de texto; thinking e
    ignorado; imagens seguem omitidas como no caminho OpenAI."""
    out = []
    sys_val = body.get("system")
    if sys_val:
        sys_text = text_of(sys_val)
        if sys_text.strip():
            out.append({"role": "system", "content": sys_text})

    def flush(role, pending):
        if pending:
            out.append({"role": role, "content": "\n".join(pending)})
            pending.clear()

    for m in body.get("messages") or []:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "user").lower()
        if role not in ("user", "assistant"):
            role = "user"
        content = m.get("content")
        if isinstance(content, str):
            out.append({"role": role, "content": content})
            continue
        if isinstance(content, list):
            pending = []
            for block in content:
                if not isinstance(block, dict):
                    if isinstance(block, str):
                        pending.append(block)
                    continue
                btype = block.get("type")
                if btype == "text":
                    if block.get("text"):
                        pending.append(str(block["text"]))
                elif btype == "tool_result":
                    flush(role, pending)
                    t = text_of(block.get("content"))
                    msg = {"role": "tool", "content": t or "[resultado de ferramenta vazio]"}
                    if block.get("tool_use_id"):
                        msg["tool_call_id"] = block["tool_use_id"]
                    out.append(msg)
                elif btype == "tool_use":
                    args = json.dumps(block.get("input") or {}, ensure_ascii=False)[:500]
                    pending.append(f"[chamada de ferramenta: {block.get('name') or '?'}({args})]")
                elif btype == "thinking":
                    continue
                elif btype in ("image", "document"):
                    pending.append("[imagem omitida: o proxy nao repassa imagens]")
                elif block.get("text"):
                    pending.append(str(block["text"]))
            flush(role, pending)
            continue
        if content is not None:
            out.append({"role": role, "content": str(content)})
    return out


def anthropic_body(model, content, mid, input_tokens=0, output_tokens=0):
    return {
        "id": mid, "type": "message", "role": "assistant", "model": model,
        "content": [{"type": "text", "text": content}],
        "stop_reason": "end_turn", "stop_sequence": None,
        "usage": {"input_tokens": int(input_tokens), "output_tokens": int(output_tokens)},
    }

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # sem conteudo das mensagens nos logs
        print(f"llm-proxy: {self.command} {self.path} -> {fmt % args}", file=sys.stderr)

    def send_json(self, status, body, extra_headers=None):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self._send_cors()
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def send_error_json(self, status, message, err_type="server_error", extra_headers=None):
        self.send_json(status, {"error": {"message": message, "type": err_type, "code": None}}, extra_headers)

    def authorized(self):
        if not API_KEY:
            return True
        auth = self.headers.get("Authorization") or ""
        scheme, _, token = auth.partition(" ")
        return scheme.lower() == "bearer" and hmac.compare_digest(token.strip(), API_KEY)

    def authorized_anthropic(self):
        """Aceita x-api-key (ANTHROPIC_API_KEY) ou Authorization Bearer
        (ANTHROPIC_AUTH_TOKEN) — os dois jeitos que o Claude Code usa."""
        if not API_KEY:
            return True
        xkey = (self.headers.get("x-api-key") or "").strip()
        if xkey and hmac.compare_digest(xkey, API_KEY):
            return True
        return self.authorized()

    def _send_cors(self):
        # Clientes de IDE (webview/Electron) fazem preflight CORS contra o
        # proxy local: sem isto, o fetch de /v1/models nem chega ao handler.
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, X-Api-Key, X-Proxy-Compress, X-Proxy-Write, X-Proxy-Workspace, anthropic-version, anthropic-beta")
        self.send_header("Access-Control-Expose-Headers", "X-Proxy-Tokens-Saved, X-Proxy-Jev-Mode, X-Proxy-Jev-Ok, X-Proxy-Jev-Applied, X-Proxy-Jev-Tier, X-Proxy-Jev-Suggested, X-Proxy-Jev-Fallback, X-Proxy-Jev-Fallback-Used, X-Proxy-Jev-Latency-Ms")

    def do_OPTIONS(self):
        self.send_response(204)
        self._send_cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def send_error_anthropic(self, status, message, err_type="api_error", extra_headers=None):
        self.send_json(status, {"type": "error", "error": {"type": err_type, "message": message}}, extra_headers)

    def _handle_probe(self):
        """Sonda nivel 4: chamada minima (max_tokens=1) p/ provar gratis vs pago.

        Veredito por 3 sinais: erro de billing, custo na resposta, delta de cota.
        Dedupe semanal via tabela probes; teto: aborta se pior preco sugerir
        custo > US$ 0,001. Nunca sonda nao-chat, pseudo ou em cooldown.
        """
        if not self.authorized():
            return self.send_error_json(401, "chave invalida ou ausente", "invalid_request_error")
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        model = (query.get("model") or [""])[0].strip()
        force = (query.get("force") or [""])[0].strip().lower() in ("1", "true", "yes")
        if not model or is_jev_pseudo(model):
            return self.send_json(400, {"error": {"message": "informe ?model=<id de chat>"}})
        if _JEV_NON_CHAT_RE.search(model):
            return self.send_json(400, {"error": {"message": "modelo nao-chat nao e sondado"}})
        if not force:
            last = db_probe_last(model)
            if last:
                return self.send_json(200, {"model": model, "verdict": last["verdict"],
                                            "detail": last["detail"], "cached": True,
                                            "probed_at": last["ts"]})
        pr = model_pricing(model)
        if pr is not None and (float(pr.get("input") or 0) + float(pr.get("output") or 0)) > 1.0:
            return self.send_json(200, {"model": model, "verdict": "skipped",
                                        "detail": "preco de catálogo alto demais para sondar; use needs_review"})
        before = json.dumps(quota_snapshot(), sort_keys=True, default=str)
        body = json.dumps({"model": model, "max_tokens": 1, "temperature": 0,
                           "messages": [{"role": "user", "content": "ping"}]}).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{PORT}/v1/chat/completions", data=body, method="POST",
            headers={"Content-Type": "application/json", "User-Agent": "cli-proxy/1.0",
                     "Authorization": "Bearer " + (self.headers.get("Authorization") or "").split(" ", 1)[-1]})
        verdict, detail, cost = "needs_review", "", None
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            usage = data.get("usage") or {}
            cost = usage.get("cost", data.get("cost"))
            # '"cost":' na resposta nao e cobranca se o valor e 0/None
            # (gateways como o Kilo ecoam cost:0 mesmo nos :free).
            if cost in (None, 0, "0", 0.0):
                low = json.dumps(data).lower()
                if any(k in low for k in ("billed", "charged")):
                    verdict, detail = "paid_confirmed", "sinal de cobranca na resposta"
            else:
                after = json.dumps(quota_snapshot(), sort_keys=True, default=str)
                if after != before and any(k in low for k in ("quota", "credits", "remaining")):
                    verdict, detail = "paid_confirmed", "cota/creditos diminuiu apos a chamada"
                else:
                    verdict, detail = "free_confirmed", "200 OK sem sinal de cobranca; cota intacta"
        except urllib.error.HTTPError as exc:
            try:
                err = exc.read().decode("utf-8", "replace").lower()
            except Exception:
                err = ""
            if any(k in err for k in ("insufficient_quota", "billing", "payment", "credit",
                                      "exceeded your", "quota exceeded", "plan")):
                verdict, detail = "paid_confirmed", f"HTTP {exc.code}: {err[:200]}"
            else:
                verdict, detail = "needs_review", f"HTTP {exc.code}: {err[:200]}"
        except Exception as exc:
            verdict, detail = "needs_review", f"falha de transporte: {exc}"
        db_probe_record(model, verdict, detail, cost)
        return self.send_json(200, {"model": model, "verdict": verdict, "detail": detail,
                                    "cached": False, "cost_usd": cost})

    def _stats_events(self):
        """SSE: snapshot na conexao, a cada requisicao e a cada 5s (tick).

        O tick importa: as janelas hourly/minutely sao rolantes, entao sem
        ele o grafico congelaria entre requisicoes e uma requisicao antiga
        nunca sairia da janela de 60 min enquanto o proxy estivesse ocioso.
        Sem Content-Length (fluxo aberto); clientes reconectam em queda —
        o estado completo vai no 1o evento.
        """
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self._send_cors()
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True
        # retry + 1o snapshot no MESMO bloco SSE (um write so): bloco separado
        # fazia cliente que le ate o 1o \n\n ver so o retry (wfile e unbuffered).
        first_write = b"retry: 3000\n"
        sent_version = None
        try:
            while True:
                with _stats_changed:
                    version = _stats_version
                    if version == sent_version:
                        _stats_changed.wait(timeout=5)
                        version = _stats_version
                # Envia sempre: versao nova = requisicao nova; sem mudanca,
                # e o tick de 5s que faz as janelas rolantes andarem.
                sent_version = version
                payload = json.dumps(stats_snapshot(), ensure_ascii=False)
                block = f"event: stats\ndata: {payload}\n\n".encode("utf-8")
                if first_write:
                    block = first_write + block
                    first_write = b""
                self.wfile.write(block)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def do_GET(self):
        if self.path == "/":
            st = stats_snapshot()
            hourly = st["hourly"]
            peak = max(hourly) or 1
            bars = "".join(
                f'<div class="bar" style="height:{max(2, int(v * 76 / peak))}px;background:{"#4fbf5a" if v else "#3a3b3f"}" title="{html.escape(st["hourly_labels"][i])}: {v} req, {st["hourly_failures"][i]} falhas"></div>'
                for i, v in enumerate(hourly)
            )
            rows = "".join(f'<li><code>{html.escape(m)}</code></li>' for m in all_public_model_ids())
            page = (
                '<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width,initial-scale=1">'
                '<title>CLI Proxy</title><style>'
                'body{margin:0;background:#101012;color:#e8e8e8;font-family:system-ui,-apple-system,sans-serif}'
                '.wrap{max-width:720px;margin:0 auto;padding:32px 16px}'
                '.card{background:#1b1c1f;border:1px solid #2e2f33;border-radius:14px;padding:20px}'
                '.head{display:flex;align-items:center;gap:10px}'
                '.logo{width:32px;height:32px;border-radius:9px;background:#2b2c30;display:flex;align-items:center;justify-content:center;font-size:13px}'
                '.title{font-size:17px;font-weight:700}'
                '.addr{color:#9a9aa0;font-size:12px}'
                '.status{margin-left:auto;color:#c9c9cc;font-size:12px;display:flex;align-items:center;gap:6px}'
                '.dot{width:8px;height:8px;border-radius:4px;background:#3ecf5e}'
                '.stats{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:16px}'
                '.stat{background:#26272b;border-radius:12px;padding:12px}'
                '.num{font-size:24px;font-weight:700}'
                '.lbl{color:#9a9aa0;font-size:9px;letter-spacing:.4px}'
                '.ok{color:#4fce62;font-size:11px}'
                '.chart{display:flex;align-items:flex-end;gap:4px;height:84px;margin-top:16px}'
                '.bar{width:10px;border-radius:4px}'
                '.axis{display:flex;justify-content:space-between;color:#8a8a90;font-size:10px;margin-top:4px}'
                '.last{display:flex;justify-content:space-between;margin-top:14px;font-size:12px}'
                '.last .k{color:#9a9aa0}'
                '.last .v{font-weight:600}'
                'hr{border:0;border-top:1px solid #2e2e33;margin:14px 0}'
                'h2{font-size:14px;margin:18px 0 8px}'
                'ul{list-style:none;margin:0;padding:0;columns:2;column-gap:16px}'
                'li{margin:0 0 6px;break-inside:avoid}'
                'code{background:#26272b;border-radius:6px;padding:2px 6px;font-size:12px}'
                '.use{color:#9a9aa0;font-size:12px}'
                '</style></head><body><div class="wrap"><div class="card">'
                '<div class="head"><div class="logo">●</div><div>'
                '<div class="title">CLI Proxy</div>'
                f'<div class="addr">127.0.0.1:{PORT}</div></div>'
                '<div class="status"><span class="dot"></span>em execução</div></div>'
                '<div class="stats">'
                f'<div class="stat"><div class="num" id="req">{st["requests_today"]}</div>'
                '<div class="lbl">SOLICITAÇÕES HOJE</div>'
                f'<div class="ok" id="succ">{st["success_pct"]}% de sucesso · <span id="fail">{st["failures_today"]}</span> falhas · lat. média <span id="avgms">{st["avg_ms_today"]}</span> ms (p95 <span id="p95ms">{st["p95_ms_today"]}</span> ms)</div></div>'
                f'<div class="stat"><div class="num" id="tok">{st["tokens_today"]}</div>'
                '<div class="lbl">TOKENS HOJE</div>'
                f'<div class="ok">−<span id="saved">{st["tokens_saved_today"]}</span> economizados · <span id="lasthour">{st["requests_last_hour"]}</span> req na última hora</div></div></div>'
                f'<div class="chart" id="chart">{bars}</div>'
                '<div class="axis"><span>24 h atrás</span>'
                f'<span id="peak">pico {st["peak_hour"]}/h</span><span>agora · <span id="live">ao vivo</span></span></div>'
                '<h2>Últimos 60 minutos</h2><div class="chart" id="chart60" style="height:48px"></div>'
                '<div class="axis"><span>-60 min</span><span id="peak60"></span><span>agora</span></div>'
                '<div class="last"><span class="k">Último modelo</span>'
                f'<span class="v" id="lastmodel">{html.escape(st["last_model"] or "—")}</span></div>'
                f'<div class="last"><span class="k">Escrita</span><span class="v">{html.escape(WRITE_MODE)} · {html.escape(WORKSPACE)}</span></div>'
                '<hr><h2>Modelos</h2><ul>' + rows + '</ul>'
                '<h2>Como usar</h2><p class="use">Base URL OpenAI: '
                '<code>http://127.0.0.1:8787/v1</code> e o campo <code>model</code> '
                'escolhe a ferramenta.</p></div></div>'
                '<script>'
                'function bars(el,vals,fails,labels,h){vals=vals||[];fails=fails||[];var p=Math.max.apply(null,vals.concat([1]));el.innerHTML=vals.map(function(v,i){var t=h||84;var ht=Math.max(2,Math.round(v*t/p));var f=fails[i]||0;var fh=v?Math.round(ht*f/v):0;var tip=(labels?labels[i]:"")+": "+v+" req, "+f+" falhas";return "<div class=\\"bar\\" title=\\""+tip+"\\" style=\\"height:"+ht+"px;background:"+(v?"#4fbf5a":"#3a3b3f")+";position:relative\\">"+(fh?"<div style=\\"position:absolute;top:0;left:0;right:0;height:"+fh+"px;background:#e0483e;border-radius:4px 4px 0 0\\"></div>":"")+"</div>"}).join("")}'
                'function apply(s){document.getElementById("req").textContent=s.requests_today;document.getElementById("succ").firstChild.textContent=s.success_pct+"% de sucesso · ";document.getElementById("fail").textContent=s.failures_today;document.getElementById("avgms").textContent=s.avg_ms_today;document.getElementById("p95ms").textContent=s.p95_ms_today;document.getElementById("tok").textContent=s.tokens_today;document.getElementById("saved").textContent=s.tokens_saved_today;document.getElementById("lasthour").textContent=s.requests_last_hour;document.getElementById("lastmodel").textContent=s.last_model||"—";document.getElementById("peak").textContent="pico "+s.peak_hour+"/h";document.getElementById("peak60").textContent="pico "+(s.peak_minute||0)+"/min";bars(document.getElementById("chart"),s.hourly,s.hourly_failures,s.hourly_labels,84);bars(document.getElementById("chart60"),s.minutely,s.minutely_failures,s.minutely_labels,48)}'
                'var poll=null;function startPoll(){if(poll)return;poll=setInterval(function(){fetch("/v1/stats").then(function(r){return r.json()}).then(apply).catch(function(){})},2000)}'
                'try{var es=new EventSource("/v1/events");es.addEventListener("stats",function(e){document.getElementById("live").textContent="ao vivo";apply(JSON.parse(e.data))});es.onerror=function(){document.getElementById("live").textContent="reconectando…";if(es.readyState===2)startPoll()}}catch(e){startPoll()}'
                'fetch("/v1/stats").then(function(r){return r.json()}).then(apply).catch(function(){});'
                '</script></body></html>'
            )
            data = page.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path == "/health":
            compat_health = {n: fetch_provider_models(n) for n in OPENAI_COMPAT_PROVIDERS if provider_configured(n)}
            return self.send_json(200, {"status": "ok", "models": all_public_model_ids(),
                                        "backends": {"muse": MODELS, "opencode": OPENCODE_MODELS,
                                                     "codex": ["codex"], "claude": ["claude"], **compat_health},
                                        "default_model": PUBLIC_MODEL, "write_mode": WRITE_MODE, "workspace": WORKSPACE, "stats": stats_snapshot(),
                                        "cooldowns": cooldown_snapshot(), "pricing_cached": bool(_PRICES_CACHE["data"])})
        _route_path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if _route_path in ("/v1/models", "/models"):
            if not self.authorized():
                return self.send_error_json(401, "chave invalida ou ausente", "invalid_request_error")
            now = int(time.time())
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            refresh = query.get("refresh", [""])[0].strip().lower() in ("1", "true", "yes", "on")
            ids = all_public_model_ids(refresh=refresh)
            quota = quota_snapshot()
            return self.send_json(200, {"object": "list", "data": [
                {"id": m, "object": "model", "created": now, "owned_by": model_provider_group(m),
                 "pricing": model_pricing(m), "quota": model_quota_state(m, quota)} for m in ids]})
        if self.path.split("?", 1)[0] == "/v1/usage":
            if not self.authorized():
                return self.send_error_json(401, "chave invalida ou ausente", "invalid_request_error")
            return self.send_json(200, usage_snapshot())
        if self.path.split("?")[0] == "/v1/probe":
            return self._handle_probe()
        if self.path == "/v1/stats":
            snap = stats_snapshot()
            snap["observed"] = db_observed_costs()
            return self.send_json(200, snap)
        if self.path == "/v1/events":
            return self._stats_events()
        if self.path == "/v1/settings":
            return self.send_json(200, settings_snapshot())
        if self.path == "/v1/requests":
            return self.send_json(200, {"requests": request_log_snapshot()})
        if self.path.split("?", 1)[0] == "/v1/history":
            _q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            _lim = _q.get("limit", ["50"])[0]
            return self.send_json(200, {"history": history_snapshot(limit=_lim), "summary": _history_summary()})
        if self.path == "/v1/providers":
            return self.send_json(200, {"providers": provider_status()})
        return self.send_error_json(404, f"rota nao encontrada: {self.path}", "invalid_request_error")


    def _anthropic_messages(self):
        """POST /v1/messages (API Anthropic): converte para o caminho OpenAI
        interno — mesma compressao, mesmo roteamento por model, mesmos
        backends — e responde no formato Anthropic (streaming SSE incluso)."""
        if not ANTHROPIC_API:
            return self.send_error_anthropic(404, f"rota nao encontrada: {self.path}", "invalid_request_error")
        if not self.authorized_anthropic():
            return self.send_error_anthropic(401, "chave invalida ou ausente", "authentication_error")
        jev_decision = None
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length > 16 * 1024 * 1024:
                return self.send_error_anthropic(413, "corpo maior que 16 MB", "invalid_request_error")
            raw_body = self.rfile.read(length) or b"{}"
            body = json.loads(raw_body.decode("utf-8") or "{}")
            request = {"model": body.get("model"), "messages": anthropic_to_openai(body),
                       "stream": bool(body.get("stream"))}
            raw = json.dumps(request, ensure_ascii=False).encode("utf-8")
            want_compress = COMPRESS and self.headers.get("X-Proxy-Compress", "1") != "0"
            request, saved = compress_request(raw) if want_compress else (request, 0)
            messages_in = request.get("messages") or []
            if COMPACT_HISTORY and want_compress:
                messages_in, local_saved_chars = compact_history(messages_in, allow_fold=ECONOMY_LEVEL in ("equilibrada", "maxima"))
            else:
                local_saved_chars = 0
            if ECONOMY_LEVEL == "maxima" and want_compress:
                messages_in, maxima_saved_chars = apply_maxima_local(messages_in)
                local_saved_chars += maxima_saved_chars
            backend, model, model_arg, jev_decision = resolve_route_with_jev(request.get("model"), messages_in, request_body={**request, "tools": body.get("tools") or []})
            _ROUTE_CTX.decision = jev_decision
            _ROUTE_CTX.requested_model = request.get("model")
            if backend == "openai_compat":
                if jev_decision and jev_decision.get("applied"):
                    # Jev sugeriu provedor HTTP: /v1/messages nao o serve;
                    # fail-open p/ a rota padrao em vez de 501.
                    backend, model, model_arg = route("")
                else:
                    return self.send_error_anthropic(501, "provedores OpenAI-compatible ainda nao suportados em /v1/messages", "api_error")
            prompt = build_prompt(messages_in)
            eff_write = resolve_write_mode(self.headers)
            eff_workspace = resolve_workspace(self.headers, body, messages_in)
            if local_saved_chars:
                saved += int(local_saved_chars / 4)
        except MuseError as exc:
            return self.send_error_anthropic(exc.status or 400, str(exc), "invalid_request_error")
        except (ValueError, json.JSONDecodeError) as exc:
            return self.send_error_anthropic(400, f"pedido invalido: {exc}", "invalid_request_error")

        mid = "msg_" + uuid.uuid4().hex[:24]
        transparency = {"X-Proxy-Tokens-Saved": str(saved)} if saved else {}
        transparency.update(jev_transparency_headers(jev_decision))
        stream_started = False
        started = time.time()
        input_tokens = int(len(prompt) / 4)

        def took_ms():
            return int((time.time() - started) * 1000)

        _jev_fallback_used = False
        while True:
            try:
                if request.get("stream"):
                    # Primeiro delta ANTES dos headers: se o backend falhar no
                    # inicio, responde o status real (nao um 200 SSE que faz o
                    # cliente entrar em retry/reconnect).
                    deltas = iter_backend_deltas(backend, model_arg, model, prompt, write_mode=eff_write, workspace=eff_workspace)
                    first_delta = next(deltas, None)
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self._send_cors()
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Transfer-Encoding", "chunked")
                    for k2, v2 in transparency.items():
                        self.send_header(k2, v2)
                    self.end_headers()

                    def emit_event(event, payload):
                        block = f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")
                        self.wfile.write(f"{len(block):X}\r\n".encode() + block + b"\r\n")

                    stream_started = True
                    emit_event("message_start", {"type": "message_start", "message": {
                        "id": mid, "type": "message", "role": "assistant", "model": model,
                        "content": [], "stop_reason": None, "stop_sequence": None,
                        "usage": {"input_tokens": input_tokens, "output_tokens": 0}}})
                    emit_event("content_block_start", {"type": "content_block_start", "index": 0,
                                                       "content_block": {"type": "text", "text": ""}})
                    streamed = []
                    if first_delta is not None:
                        streamed.append(first_delta)
                        emit_event("content_block_delta", {"type": "content_block_delta", "index": 0,
                                                           "delta": {"type": "text_delta", "text": first_delta}})
                    for delta in deltas:
                        streamed.append(delta)
                        emit_event("content_block_delta", {"type": "content_block_delta", "index": 0,
                                                           "delta": {"type": "text_delta", "text": delta}})
                    record_stat(True, model, prompt, "".join(streamed), backend=backend, duration_ms=took_ms(), saved=saved)
                    emit_event("content_block_stop", {"type": "content_block_stop", "index": 0})
                    _rtin, _rtout, _rc = take_last_usage(backend)
                    emit_event("message_delta", {"type": "message_delta",
                                                 "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                                                 "usage": {"output_tokens": int(_rtout) if _rtout is not None else int(len("".join(streamed)) / 4)}})
                    emit_event("message_stop", {"type": "message_stop"})
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                else:
                    text = run_backend(backend, model_arg, model, prompt, write_mode=eff_write, workspace=eff_workspace)
                    record_stat(True, model, prompt, text, backend=backend, duration_ms=took_ms(), saved=saved)
                    _rtin, _rtout, _rc = take_last_usage(backend)
                    self.send_json(200, anthropic_body(model, text, mid, _rtin if _rtin is not None else input_tokens, _rtout if _rtout is not None else int(len(text) / 4)), transparency)
                break
            except MuseError as exc:
                maybe_open_cooldown(backend, model, exc)
                _fb = None
                if (not _jev_fallback_used and not stream_started and jev_decision
                        and jev_decision.get("applied")
                        and is_retriable_model_failure(exc)):
                    _fb = _jev_fallback_route(jev_decision, backend, model, allow_http=False)
                if _fb:
                    _jev_fallback_used = True
                    backend, model, model_arg = _fb
                    if isinstance(jev_decision, dict):
                        jev_decision["fallback_used"] = model
                        _ROUTE_CTX.decision = jev_decision
                        _ROUTE_CTX.requested_model = request.get("model")
                    prompt = build_prompt(messages_in)
                    input_tokens = int(len(prompt) / 4)
                    transparency = {"X-Proxy-Tokens-Saved": str(saved)} if saved else {}
                    transparency.update(jev_transparency_headers(jev_decision))
                    stream_started = False
                    print(f"llm-proxy: jev fallback -> {model} ({backend}) apos {getattr(exc, 'status', None)}", file=sys.stderr)
                    continue
                if stream_started:
                    try:
                        emit_event("error", {"type": "error", "error": {"type": "api_error", "message": str(exc)}})
                        self.wfile.write(b"0\r\n\r\n")
                        self.wfile.flush()
                    except Exception:
                        pass
                else:
                    record_stat(False, model, prompt, "", backend=backend, duration_ms=took_ms(), error=str(exc), saved=saved)
                    _rh = {"Retry-After": str(int(exc.retry_after))} if getattr(exc, "retry_after", None) else None
                    self.send_error_anthropic(exc.status if exc.status else 502, str(exc), "api_error", extra_headers=_rh)
                break
            except (BrokenPipeError, ConnectionResetError):
                break

    def do_POST(self):
        if self.path == "/v1/settings" and not self.authorized():
            return self.send_error_json(401, "chave invalida ou ausente", "invalid_request_error")
        if self.path == "/v1/settings":
            length = int(self.headers.get("Content-Length") or 0)
            return do_POST_settings(self, length)
        if self.path == "/v1/providers":
            if not self.authorized():
                return self.send_error_json(401, "chave invalida ou ausente", "invalid_request_error")
            length = int(self.headers.get("Content-Length") or 0)
            return do_POST_providers(self, length)
        if self.path == "/v1/messages":
            return self._anthropic_messages()
        if (self.path.split("?", 1)[0].rstrip("/") or "/") != "/v1/chat/completions":
            return self.send_error_json(404, f"rota nao encontrada: {self.path}", "invalid_request_error")
        if not self.authorized():
            return self.send_error_json(401, "chave invalida ou ausente", "invalid_request_error")
        jev_decision = None
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length > 16 * 1024 * 1024:
                return self.send_error_json(413, "corpo maior que 16 MB", "invalid_request_error")
            raw = self.rfile.read(length) or b"{}"
            want_compress = COMPRESS and self.headers.get("X-Proxy-Compress", "1") != "0"
            request, saved = compress_request(raw) if want_compress else (json.loads(raw), 0)
            # Compactacao local do historico: roda depois do headroom, so
            # sobre mensagens antigas (build_prompt achata tudo num prompt
            # so, entao e aqui que o historico realmente economiza).
            messages_in = request.get("messages") or []
            if COMPACT_HISTORY and want_compress:
                messages_in, local_saved_chars = compact_history(messages_in, allow_fold=ECONOMY_LEVEL in ("equilibrada", "maxima"))
            else:
                local_saved_chars = 0
            if ECONOMY_LEVEL == "maxima" and want_compress:
                messages_in, maxima_saved_chars = apply_maxima_local(messages_in)
                local_saved_chars += maxima_saved_chars
            backend, model, model_arg, jev_decision = resolve_route_with_jev(request.get("model"), messages_in, request_body=request)
            _ROUTE_CTX.decision = jev_decision
            _ROUTE_CTX.requested_model = request.get("model")
            request["messages"] = messages_in
            eff_write = resolve_write_mode(self.headers)
            eff_workspace = resolve_workspace(self.headers, request, messages_in)
            strip_workspace_fields(request)
            if backend == "openai_compat":
                prompt = json.dumps(messages_in, ensure_ascii=False)  # so para stats
            else:
                prompt = build_prompt(messages_in)
            if local_saved_chars:
                # Header/stats contam o headroom (estimativa) + o local
                # (chars/4, mesma regua do tokens_today) — rotulo na UI diz
                # "estimativa" justamente por isso.
                saved += int(local_saved_chars / 4)
        except MuseError as exc:
            return self.send_error_json(exc.status or 400, str(exc))
        except (ValueError, json.JSONDecodeError) as exc:
            return self.send_error_json(400, f"pedido invalido: {exc}", "invalid_request_error")

        cid = "chatcmpl-" + uuid.uuid4().hex[:24]
        transparency = {"X-Proxy-Tokens-Saved": str(saved)} if saved else {}
        transparency.update(jev_transparency_headers(jev_decision))
        stream_started = False
        emit = None
        started = time.time()

        def took_ms():
            return int((time.time() - started) * 1000)

        _jev_fallback_used = False
        while True:
            try:
                if backend == "openai_compat":
                    provider_name, upstream_model = model_arg
                    prefixed = f"{provider_name}/{upstream_model}"
                    if request.get("stream"):
                        resp = open_openai_compat_stream(provider_name, upstream_model, request)
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self._send_cors()
                        self.send_header("Cache-Control", "no-cache")
                        self.send_header("Transfer-Encoding", "chunked")
                        for key, value in transparency.items():
                            self.send_header(key, value)
                        self.end_headers()
                        def emit(payload):
                            block = f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")
                            self.wfile.write(f"{len(block):X}\r\n".encode() + block + b"\r\n")
                        stream_started = True
                        streamed = []
                        sent_done = False
                        stream_usage = None
                        try:
                            with resp:
                                for raw_line in resp:
                                    line = raw_line.decode("utf-8", "replace").strip()
                                    if not line:
                                        continue
                                    if line.startswith("data:"):
                                        payload_text = line[5:].strip()
                                        if payload_text == "[DONE]":
                                            if not sent_done:
                                                self.wfile.write(b"E\r\ndata: [DONE]\n\n\r\n")
                                                sent_done = True
                                            continue
                                        try:
                                            chunk = json.loads(payload_text)
                                        except ValueError:
                                            continue
                                        if isinstance(chunk, dict):
                                            if isinstance(chunk.get("usage"), dict):
                                                stream_usage = chunk["usage"]
                                            chunk["model"] = prefixed
                                            streamed.append(compat_response_text(chunk))
                                            emit(chunk)
                                        else:
                                            _raw = f"data: {payload_text}\n\n".encode("utf-8")
                                            self.wfile.write(f"{len(_raw):X}\r\n".encode() + _raw + b"\r\n")
                                    elif line.startswith("event:"):
                                        _ev = f"{line}\n\n".encode("utf-8")
                                        self.wfile.write(f"{len(_ev):X}\r\n".encode() + _ev + b"\r\n")
                        except (urllib.error.URLError, TimeoutError, OSError) as exc:
                            raise MuseError(f"{provider_name} stream falhou: {exc}", status=502) from None
                        if isinstance(stream_usage, dict):
                            record_usage_model(model, backend, _num(stream_usage.get("prompt_tokens", stream_usage.get("input_tokens"))), _num(stream_usage.get("completion_tokens", stream_usage.get("output_tokens"))), real=True)
                        record_stat(True, model, prompt, "".join(streamed), backend=backend, duration_ms=took_ms(), saved=saved)
                        if not sent_done:
                            self.wfile.write(b"E\r\ndata: [DONE]\n\n\r\n")
                        self.wfile.write(b"0\r\n\r\n")
                        self.wfile.flush()
                    else:
                        data = run_openai_compat(provider_name, upstream_model, request)
                        _u = data.get("usage") if isinstance(data, dict) else None
                        if isinstance(_u, dict):
                            record_usage_model(model, backend, _num(_u.get("prompt_tokens", _u.get("input_tokens"))), _num(_u.get("completion_tokens", _u.get("output_tokens"))), real=True)
                        record_stat(True, model, prompt, compat_response_text(data), backend=backend, duration_ms=took_ms(), saved=saved)
                        self.send_json(200, data, transparency)
                elif request.get("stream"):
                    # Idem Anthropic: nada de 200 SSE antes da 1a resposta do
                    # backend; erro inicial vira o status real (ex. 502).
                    deltas = iter_backend_deltas(backend, model_arg, model, prompt, write_mode=eff_write, workspace=eff_workspace)
                    first_delta = next(deltas, None)
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self._send_cors()
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Transfer-Encoding", "chunked")
                    for key, value in transparency.items():
                        self.send_header(key, value)
                    self.end_headers()
                    def emit(payload):
                        block = f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")
                        self.wfile.write(f"{len(block):X}\r\n".encode() + block + b"\r\n")
                    stream_started = True
                    emit(chunk_body(model, cid, {"role": "assistant", "content": ""}))
                    streamed = []
                    if first_delta is not None:
                        streamed.append(first_delta)
                        emit(chunk_body(model, cid, {"content": first_delta}))
                    for delta in deltas:
                        streamed.append(delta)
                        emit(chunk_body(model, cid, {"content": delta}))
                    record_stat(True, model, prompt, "".join(streamed), backend=backend, duration_ms=took_ms(), saved=saved)
                    _fin = chunk_body(model, cid, {}, "stop")
                    _tin2, _tout2, _rc2 = take_last_usage(backend)
                    if _tin2 is not None or _tout2 is not None:
                        _fin["usage"] = {"prompt_tokens": int(_tin2 or 0), "completion_tokens": int(_tout2 or 0),
                                         "total_tokens": int((_tin2 or 0) + (_tout2 or 0))}
                    emit(_fin)
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                else:
                    text = run_backend(backend, model_arg, model, prompt, write_mode=eff_write, workspace=eff_workspace)
                    record_stat(True, model, prompt, text, backend=backend, duration_ms=took_ms(), saved=saved)
                    self.send_json(200, completion_body(model, text, cid, backend=backend), transparency)
                break
            except MuseError as exc:
                record_stat(False, model, prompt, "", backend=backend, duration_ms=took_ms(), error=str(exc))
                maybe_open_cooldown(backend, model, exc)
                _fb = None
                if (not _jev_fallback_used and not stream_started and jev_decision
                        and jev_decision.get("applied")
                        and is_retriable_model_failure(exc)):
                    _fb = _jev_fallback_route(jev_decision, backend, model)
                if _fb:
                    _jev_fallback_used = True
                    backend, model, model_arg = _fb
                    if isinstance(jev_decision, dict):
                        jev_decision["fallback_used"] = model
                        _ROUTE_CTX.decision = jev_decision
                        _ROUTE_CTX.requested_model = request.get("model")
                    prompt = json.dumps(messages_in, ensure_ascii=False) if backend == "openai_compat" else build_prompt(messages_in)
                    transparency = {"X-Proxy-Tokens-Saved": str(saved)} if saved else {}
                    transparency.update(jev_transparency_headers(jev_decision))
                    stream_started = False
                    emit = None
                    print(f"llm-proxy: jev fallback -> {model} ({backend}) apos {getattr(exc, 'status', None)}", file=sys.stderr)
                    continue
                if stream_started and emit is not None:
                    try:
                        emit({"error": {"message": str(exc), "type": "server_error", "code": None}})
                        self.wfile.write(b"0\r\n\r\n")
                        self.wfile.flush()
                    except Exception:
                        pass
                else:
                    _rh = {"Retry-After": str(int(exc.retry_after))} if getattr(exc, "retry_after", None) else None
                    self.send_error_json(exc.status, str(exc), extra_headers=_rh)
                break
            except (BrokenPipeError, ConnectionResetError):
                break


def _cooldown_recheck_loop(interval_s=3600):
    """Re-teste horario de modelos desabilitados (cooldown por 429/quota).

    Para cada entrada ativa de cooldown, faz uma chamada minima (max_tokens=1)
    via roteamento interno: 200 OK -> cooldown liberado na hora (nao espera o
    backoff expirar); falha -> cooldown segue. Cada sonda fica no SQLite.
    """
    while True:
        time.sleep(interval_s)
        try:
            with _COOLDOWNS_LOCK:
                pending = [ent.get("trigger_model") or m
                           for (_b, _m), ent in list(_COOLDOWNS.items())
                           if ent.get("until", 0) > time.time()]
            models = list(dict.fromkeys(str(m) for m in pending if m))
            if not models:
                continue
            key = jev_api_key() or ""
            recovered = []
            for model in models:
                if is_jev_pseudo(model) or _JEV_NON_CHAT_RE.search(model):
                    continue
                body = json.dumps({"model": model, "max_tokens": 1, "temperature": 0,
                                   "messages": [{"role": "user", "content": "ping"}]}).encode("utf-8")
                req = urllib.request.Request(
                    f"http://127.0.0.1:{PORT}/v1/chat/completions", data=body, method="POST",
                    headers={"Content-Type": "application/json", "User-Agent": "cli-proxy/1.0", "Authorization": "Bearer " + key})
                try:
                    with urllib.request.urlopen(req, timeout=120) as resp:
                        ok = resp.status == 200
                except Exception:
                    ok = False
                if ok:
                    recovered.append(model)
                    with _COOLDOWNS_LOCK:
                        for (b, m) in list(_COOLDOWNS.keys()):
                            ent = _COOLDOWNS[(b, m)]
                            if (ent.get("trigger_model") or m) == model:
                                _COOLDOWNS.pop((b, m), None)
                    db_probe_record(model, "recovered", "re-teste horario: modelo voltou")
            if recovered:
                print(f"llm-proxy: re-teste horario liberou cooldown de: {', '.join(recovered)}",
                      file=sys.stderr)
        except Exception:
            pass  # rotina nunca derruba o proxy


def main():
    threading.Thread(target=fetch_price_catalog, kwargs={"refresh": True}, daemon=True).start()
    threading.Thread(target=_cooldown_recheck_loop, daemon=True).start()
    _quota_refresh_async()
    threading.Thread(target=_curated_remote_dataset, daemon=True).start()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"llm-proxy no ar: http://{HOST}:{PORT}/v1  muse={len(MODELS)} opencode={len(OPENCODE_MODELS)} modelos", file=sys.stderr)
    print("Ctrl+C para parar. Base URL para as CLIs: http://127.0.0.1:8787/v1", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
