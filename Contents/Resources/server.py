#!/usr/bin/env python3
"""
Venice Deck - a loopback-only desktop client for the Venice API.

Owns three things the plain API does not: conversation persistence, a local
token authority with per-token daily caps, and usage accounting that stays on
this machine.

Rules it never breaks:
  * binds 127.0.0.1 only, and refuses any request whose Host or Origin is not
    the local origin, so neither a web page nor another host can drive it
  * the Venice key lives in the macOS Keychain (0600 file fallback) and is only
    ever used server-side
  * tokens are HMAC-signed, revocable, scoped, and cannot invent a role
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie
from urllib.parse import parse_qs
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:  # the funding layer: billing flattening and read-only Base reads
    import chain
except Exception:  # keep the app booting even if that file is missing
    chain = None
try:  # verified transaction plans and receipt reads
    import funding
except Exception:  # keep the app booting even if that file is missing
    funding = None
try:  # the RPC meter: what each node read was billed at
    import baserpc
except Exception:  # keep the app booting even if that file is missing
    baserpc = None

DEFAULT_UPSTREAM = "https://api.venice.ai/api/v1"
RESOURCES = Path(__file__).resolve().parent
STATE_DIR = Path(os.environ.get("VD_STATE_DIR") or (Path.home() / ".venice-deck"))
STATE_FILE = STATE_DIR / "state.json"
KEY_FILE = STATE_DIR / "keys.json"
KEYCHAIN_SERVICE = "venice-deck"

VERSION = "2.7"
SCHEMA = 2
ROLES = ("owner", "admin", "user")
TID_RE = re.compile(r"^[0-9a-f]{16}$")
THREAD_RE = re.compile(r"^[0-9a-f]{12}$")
TOKEN_PREFIX = "vd1."
AUDIT_MAX = 400
STATS_MAX = 600
THREAD_MAX = 200
MESSAGE_LIMIT = 400
MAX_BODY = 8 * 1024 * 1024       # a long paste is fine; a flood is not
KEY_CACHE_TTL = 0.5              # one Keychain read can serve a whole request
AUDIT_KEEP = 120                 # rows kept when the console prunes the log


# ---------------------------------------------------------------- small helpers

def b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def now() -> int:
    return int(time.time())


def day_key(ts: int | None = None) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ts if ts is not None else now()))


def jdump(obj) -> str:
    return json.dumps(obj, separators=(",", ":"), sort_keys=True)


def build_id() -> str:
    """Fingerprint of the code on disk, so the launcher can spot a stale process."""
    digest = hashlib.sha256()
    # tools/ is in the fingerprint because funding.py imports the curve and the
    # inverse from it: a tools edit that keeps the old process alive would leave
    # the planner running arithmetic that is no longer on disk.
    candidates = (sorted(RESOURCES.glob("*.py"))
                  + sorted((RESOURCES / "tools").glob("*.py"))
                  + sorted((RESOURCES / "ui").glob("*")))
    for path in candidates:
        if path.is_file():
            digest.update(path.name.encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()[:12]


BUILD = build_id()
START_TIME = time.time()


# --------------------------------------------------------------------- storage

class Store:
    """Thread-safe JSON state: atomic writes, 0600, schema migration."""

    def __init__(self, path: Path = STATE_FILE):
        self.path = Path(path)
        self.lock = threading.RLock()
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(STATE_DIR, 0o700)
        except OSError:
            pass
        self.data = {}
        self._load()

    def _load(self) -> None:
        with self.lock:
            fresh = {
                "schema": SCHEMA,
                "secret": b64e(secrets.token_bytes(32)),
                "session": b64e(secrets.token_bytes(24)),
                "tokens": [],
                "threads": [],
                "stats": [],
                "audit": [],
                "wallet": "",
            }
            if self.path.exists():
                try:
                    loaded = json.loads(self.path.read_text("utf-8"))
                    if isinstance(loaded, dict):
                        fresh.update({k: v for k, v in loaded.items() if v is not None})
                except (OSError, ValueError):
                    try:
                        self.path.rename(self.path.with_suffix(".corrupt"))
                    except OSError:
                        pass
            self.data = fresh
            for key, default in (("tokens", []), ("threads", []), ("stats", []), ("audit", [])):
                if not isinstance(self.data.get(key), list):
                    self.data[key] = default
            if not isinstance(self.data.get("wallet"), str):
                self.data["wallet"] = ""
            # v1 -> v2: tokens gain a daily cap counter.
            for token in self.data["tokens"]:
                token.setdefault("daily", 0)
                token.setdefault("days", {})
            self.data["schema"] = SCHEMA
            self._write()

    def _write(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(jdump(self.data), "utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.path)

    def save(self) -> None:
        with self.lock:
            self._write()

    @property
    def secret(self) -> bytes:
        return b64d(self.data["secret"])

    @property
    def session(self) -> str:
        return self.data["session"]

    def audit(self, actor: str, action: str, detail: str = "") -> None:
        with self.lock:
            self.data["audit"].append({"ts": now(), "actor": actor, "action": action,
                                       "detail": detail[:300]})
            del self.data["audit"][:-AUDIT_MAX]
            self.save()

    def stat(self, model: str, ms: int, tin: int, tout: int, role: str) -> None:
        with self.lock:
            self.data["stats"].append({"ts": now(), "model": model, "ms": ms,
                                       "tin": tin, "tout": tout, "role": role})
            del self.data["stats"][:-STATS_MAX]
            self.save()

    def stats_summary(self) -> dict:
        with self.lock:
            rows = list(self.data["stats"])
        today = day_key()
        today_rows = [r for r in rows if day_key(r["ts"]) == today]
        total_ms = sum(r.get("ms") or 0 for r in today_rows)
        return {
            "date": today,
            "requests": len(today_rows),
            "tokens_in": sum(r.get("tin") or 0 for r in today_rows),
            "tokens_out": sum(r.get("tout") or 0 for r in today_rows),
            "avg_ms": int(total_ms / len(today_rows)) if today_rows else 0,
            "all_time_requests": len(rows),
        }

    def tokens(self) -> list:
        with self.lock:
            return list(self.data["tokens"])

    def find_token(self, tid: str):
        with self.lock:
            for token in self.data["tokens"]:
                if token["tid"] == tid:
                    return token
        return None

    def threads(self) -> list:
        with self.lock:
            return sorted(self.data["threads"], key=lambda t: t.get("uat", 0), reverse=True)

    def find_thread(self, tid: str):
        with self.lock:
            for thread in self.data["threads"]:
                if thread["tid"] == tid:
                    return thread
        return None

    def new_thread(self, title: str = "New chat", model: str = "") -> dict:
        thread = {"tid": secrets.token_hex(6), "title": (title or "New chat")[:80],
                  "iat": now(), "uat": now(), "model": model or "", "messages": []}
        with self.lock:
            self.data["threads"].insert(0, thread)
            del self.data["threads"][THREAD_MAX:]
            self.save()
        return thread


STORE = Store()


# ------------------------------------------------------------- token authority

def sign(payload_b64: str) -> str:
    mac = hmac.new(STORE.secret, (TOKEN_PREFIX + payload_b64).encode("ascii"), hashlib.sha256)
    return b64e(mac.digest())


def mint_token(label: str, role: str, days: int, max_uses: int, daily: int, models) -> dict:
    if role not in ROLES:
        raise ValueError("unknown role")
    tid = secrets.token_hex(8)
    issued = now()
    payload = {
        "tid": tid, "lbl": label[:64], "role": role, "iat": issued,
        "exp": issued + days * 86400 if days > 0 else 0,
        "lim": int(max_uses or 0), "day": int(daily or 0),
        "mdl": models or None, "nonce": secrets.token_hex(6),
    }
    body = b64e(jdump(payload).encode("utf-8"))
    record = {
        "tid": tid, "label": label[:64], "role": role, "iat": issued,
        "exp": payload["exp"], "lim": payload["lim"], "daily": payload["day"],
        "mdl": payload["mdl"], "token": TOKEN_PREFIX + body + "." + sign(body),
        "uses": 0, "days": {}, "revoked": False, "last_used": 0,
    }
    with STORE.lock:
        STORE.data["tokens"].append(record)
        STORE.save()
    return record


def verify_token(token: str) -> dict | None:
    token = (token or "").strip()
    if not token.startswith(TOKEN_PREFIX) or token.count(".") != 2:
        return None
    _, body, mac = token.split(".", 2)
    if not hmac.compare_digest(sign(body), mac):
        return None
    try:
        payload = json.loads(b64d(body))
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict) or not TID_RE.match(str(payload.get("tid", ""))):
        return None
    record = STORE.find_token(payload["tid"])
    if record is None or record.get("revoked"):
        return None
    exp = int(payload.get("exp") or 0)
    if exp and now() > exp:
        return None
    if payload.get("role") not in ROLES:
        return None
    return {"tid": payload["tid"], "role": payload["role"],
            "label": record.get("label", ""), "models": payload.get("mdl")}


def consume_use(tid: str) -> tuple[bool, str]:
    """Count one use. Returns (ok, reason)."""
    with STORE.lock:
        record = STORE.find_token(tid)
        if record is None or record.get("revoked"):
            return False, "revoked"
        limit = int(record.get("lim") or 0)
        if limit and int(record.get("uses", 0)) >= limit:
            return False, "use limit reached"
        daily = int(record.get("daily") or 0)
        days = record.setdefault("days", {})
        today = day_key()
        if daily and int(days.get(today, 0)) >= daily:
            return False, "daily cap reached"
        record["uses"] = int(record.get("uses", 0)) + 1
        days[today] = int(days.get(today, 0)) + 1
        # keep the counter map small
        if len(days) > 40:
            for stale in sorted(days)[:-30]:
                days.pop(stale, None)
        record["last_used"] = now()
        STORE.save()
        return True, ""


def public_token(record: dict, reveal: bool = False) -> dict:
    out = {k: record.get(k) for k in
           ("tid", "label", "role", "iat", "exp", "lim", "daily", "uses",
            "revoked", "last_used", "mdl")}
    out["today"] = int((record.get("days") or {}).get(day_key(), 0))
    out["token"] = record.get("token") if reveal else (record.get("token", "")[:14] + "...")
    return out


# ------------------------------------------------------------------- key vault

def keychain_cli() -> str | None:
    return shutil.which("security") if sys.platform == "darwin" else None


def _file_keys() -> dict:
    try:
        loaded = json.loads(KEY_FILE.read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


# A Keychain read is a subprocess. Several endpoints ask for the same key twice
# in one request, so the answer is held for a moment and dropped on write.
_KEY_CACHE: dict[str, tuple[float, str]] = {}
_KEY_LOCK = threading.Lock()


def _read_key(kind: str) -> str:
    cli = keychain_cli()
    if cli:
        try:
            proc = subprocess.run(
                [cli, "find-generic-password", "-a", f"{kind}-api-key",
                 "-s", KEYCHAIN_SERVICE, "-w"],
                capture_output=True, text=True, timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            proc = None
        if proc is not None and proc.returncode == 0:
            return proc.stdout.strip()
    value = _file_keys().get(kind, "")
    return value if isinstance(value, str) else ""


def get_key(kind: str) -> str:
    """The stored key for that slot, cached briefly so a request reads it once."""
    with _KEY_LOCK:
        cached = _KEY_CACHE.get(kind)
        if cached and time.monotonic() - cached[0] < KEY_CACHE_TTL:
            return cached[1]
    value = _read_key(kind)
    with _KEY_LOCK:
        _KEY_CACHE[kind] = (time.monotonic(), value)
    return value


def forget_key(kind: str | None = None) -> None:
    """Drop the cached read, after a write or when the vault changes."""
    with _KEY_LOCK:
        if kind is None:
            _KEY_CACHE.clear()
        else:
            _KEY_CACHE.pop(kind, None)


def set_key(kind: str, value: str) -> None:
    value = value.strip()
    forget_key(kind)
    cli = keychain_cli()
    if cli:
        if not value:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                subprocess.run([cli, "delete-generic-password", "-a", f"{kind}-api-key",
                                "-s", KEYCHAIN_SERVICE], capture_output=True, timeout=5)
        else:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                subprocess.run([cli, "add-generic-password", "-a", f"{kind}-api-key",
                                "-s", KEYCHAIN_SERVICE, "-w", value, "-U"],
                               capture_output=True, text=True, timeout=5)
        return
    keys = _file_keys()
    if value:
        keys[kind] = value
    else:
        keys.pop(kind, None)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    KEY_FILE.write_text(jdump(keys), "utf-8")
    try:
        os.chmod(KEY_FILE, 0o600)
    except OSError:
        pass


def key_hint(value: str) -> str:
    if not value:
        return ""
    return value[:6] + "..." + value[-4:] if len(value) > 14 else "set"


# ------------------------------------------------------------------ HTTP layer

MODEL_CACHE = {"at": 0.0, "tried": 0.0, "entries": []}
MODEL_LOCK = threading.Lock()
UPSTREAM = DEFAULT_UPSTREAM


def upstream_json(method: str, path: str, payload, key: str, timeout: int = 60):
    headers = {"Accept": "application/json"}
    data = None
    if key:
        headers["Authorization"] = f"Bearer {key}"
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(UPSTREAM.rstrip("/") + path, data=data,
                                     headers=headers, method=method)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())


def as_model_list(data) -> list:
    """Normalise the several shapes Venice may return for /models."""
    if isinstance(data, dict):
        body = data.get("data", data.get("models", data))
        return as_model_list(body) if not isinstance(body, dict) or "id" not in body else [body]
    if isinstance(data, list):
        return [item for item in data if isinstance(item, (str, dict))]
    return []


def unwrap(data) -> dict:
    """Venice wraps most payloads in {"data": ...}. Accept either shape."""
    if not isinstance(data, dict):
        return {}
    body = data.get("data")
    return body if isinstance(body, dict) else data


def pick(entry: dict, *names, default=None):
    for name in names:
        if name in entry and entry[name] not in (None, ""):
            return entry[name]
    return default


def normalise_model(entry) -> dict | None:
    if isinstance(entry, str):
        return {"id": entry, "name": entry, "context": None, "pricing": None}
    if not isinstance(entry, dict):
        return None
    model_id = pick(entry, "id", "model", "name")
    if not isinstance(model_id, str) or "/" in model_id.strip("/ "):
        return None
    spec = entry.get("model_spec") if isinstance(entry.get("model_spec"), dict) else {}
    pricing = entry.get("pricing") if isinstance(entry.get("pricing"), dict) else spec.get("pricing")
    price = None
    if isinstance(pricing, dict):
        price = {
            "in": pick(pricing, "input", "prompt", "input_usd", default=None),
            "out": pick(pricing, "output", "completion", "output_usd", default=None),
        }
        if price["in"] is None and price["out"] is None:
            price = None
    context = pick(entry, "context_length", "context_window", "context", "max_context",
                   default=spec.get("availableContextTokens"))
    return {
        "id": model_id,
        "name": pick(entry, "name", "display_name", default=model_id),
        "context": context if isinstance(context, int) else None,
        "pricing": price,
    }


class RequestError(Exception):
    """A request refused before any route runs."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class Handler(BaseHTTPRequestHandler):
    server_version = f"VeniceDeck/{VERSION}"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        if os.environ.get("VD_VERBOSE"):
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    @property
    def port(self) -> int:
        return self.server.server_address[1]

    # -- plumbing -----------------------------------------------------------
    def origin_ok(self) -> bool:
        host = (self.headers.get("Host") or "").strip()
        if host not in (f"127.0.0.1:{self.port}", f"localhost:{self.port}"):
            return False
        origin = self.headers.get("Origin")
        if origin and origin not in (f"http://127.0.0.1:{self.port}", f"http://localhost:{self.port}"):
            return False
        return True

    def query(self) -> dict:
        raw = self.path.split("?", 1)[1] if "?" in self.path else ""
        return {key: values[0] for key, values in parse_qs(raw).items()}

    def body(self) -> dict:
        """The JSON body, or an empty dict. Never leaves bytes in the socket:
        reading exactly Content-Length keeps the next keep-alive request aligned."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise RequestError(400, "Content-Length must be a number") from None
        if length <= 0:
            return {}
        if length > MAX_BODY:
            raise RequestError(413, f"body exceeds the {MAX_BODY // 1024} KB limit")
        raw = self.rfile.read(length)
        if not raw.strip():
            return {}
        try:
            parsed = json.loads(raw)
        except ValueError:
            raise RequestError(400, "body must be valid JSON") from None
        if not isinstance(parsed, dict):
            raise RequestError(400, "body must be a JSON object")
        return parsed

    def send_json(self, status: int, obj, extra_headers=None) -> None:
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        for key, val in (extra_headers or {}).items():
            self.send_header(key, val)
        self.end_headers()
        self.wfile.write(raw)

    def fail(self, status: int, message: str) -> None:
        self.send_json(status, {"error": message})

    def session_ok(self) -> bool:
        cookie = SimpleCookie(self.headers.get("Cookie") or "")
        got = cookie["vd_session"].value if "vd_session" in cookie else ""
        return bool(got) and hmac.compare_digest(got, STORE.session)

    def whoami(self):
        auth = self.headers.get("Authorization") or ""
        if auth.startswith("Bearer " + TOKEN_PREFIX):
            return verify_token(auth[7:])
        if self.session_ok():
            return {"tid": "session", "role": "owner", "label": "local session", "models": None}
        return None

    def _require(self, *roles):
        """The caller, when it holds one of these roles.

        Otherwise the refusal has already been written, so every route can read
        `who = self._require("owner")` / `if who is None: return` and move on.
        """
        who = self.whoami()
        if who is None:
            self.fail(401, "not authenticated")
            return None
        if roles and who["role"] not in roles:
            self.fail(403, f"{' or '.join(roles)} role required")
            return None
        return who

    # -- routing ------------------------------------------------------------
    ROUTES = {
        ("GET", "/health"): "_health",
        ("GET", "/api/me"): "_me",
        ("GET", "/api/models"): "_models",
        ("GET", "/api/stats"): "_stats",
        ("GET", "/api/keys"): "_keys_status",
        ("GET", "/api/account/credits"): "_account_credits",
        ("GET", "/api/account/wallet"): "_wallet_get",
        ("POST", "/api/account/wallet"): "_wallet_set",
        ("POST", "/api/account/funding/plan"): "_funding_plan",
        ("POST", "/api/account/funding/receipt"): "_funding_receipt",
        ("POST", "/api/account/web3-key/challenge"): "_web3_key_challenge",
        ("POST", "/api/account/web3-key/mint"): "_web3_key_mint",
        ("POST", "/api/account/x402/balance"): "_x402_balance",
        ("GET", "/api/audit"): "_audit",
        ("GET", "/api/threads"): "_threads_list",
        ("POST", "/api/threads"): "_threads_create",
        ("GET", "/api/tokens"): "_tokens_list",
        ("POST", "/api/tokens"): "_tokens_mint",
        ("POST", "/api/tokens/revoke"): "_tokens_revoke",
        ("POST", "/api/chat"): "_chat",
        ("POST", "/api/keys"): "_keys_set",
        ("DELETE", "/api/keys"): "_keys_clear",
        ("POST", "/api/session/reset"): "_session_reset",
        ("GET", "/api/console"): "_console_get",
        ("POST", "/api/console"): "_console_post",
    }

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def do_PUT(self):
        self._refuse_method()

    def do_PATCH(self):
        self._refuse_method()

    def do_OPTIONS(self):
        self._refuse_method()

    def _refuse_method(self):
        """Answer unknown methods in JSON, not with the stdlib HTML page."""
        if not self.origin_ok():
            return self.fail(403, "cross-origin request refused")
        self.send_json(405, {"error": f"{self.command} is not used by this app"},
                       {"Allow": "GET, POST, DELETE"})

    def _dispatch(self, method: str):
        if not self.origin_ok():
            return self.fail(403, "cross-origin request refused")
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            return self._static("index.html", "text/html; charset=utf-8")
        if path.startswith("/ui/"):
            return self._static(path[4:], None)

        handler = self.ROUTES.get((method, path))
        if handler is None and path.startswith("/api/threads/"):
            match = THREAD_RE.match(path.rsplit("/", 1)[-1])
            if match:
                handler = {"GET": "_thread_get", "POST": "_thread_update",
                           "DELETE": "_thread_delete"}.get(method)
                if handler:
                    return self._invoke(method, handler, match.group(0))
        if handler is None:
            return self.fail(404, "not found")
        return self._invoke(method, handler)

    def _invoke(self, method: str, handler: str, *args):
        if method != "GET" and self.headers.get("X-Venice-Deck") != "1":
            return self.fail(403, "missing X-Venice-Deck header")
        try:
            return getattr(self, handler)(*args)
        except BrokenPipeError:
            return
        except RequestError as exc:
            # The body was refused, so what is left in the socket is unknown.
            self.close_connection = True
            return self.fail(exc.status, str(exc))
        except Exception as exc:
            STORE.audit("system", "error", f"{handler}: {exc}")
            return self.fail(500, f"{type(exc).__name__}: {exc}")

    # -- static -------------------------------------------------------------
    def _static(self, name: str, ctype: str | None):
        root = (RESOURCES / "ui").resolve()
        target = (root / name).resolve()
        # is_relative_to, not a string prefix: ".../ui2/x" also starts with
        # ".../ui", so a prefix test would let a sibling directory through.
        if target != root and not target.is_relative_to(root):
            return self.fail(404, "not found")
        if target.name.startswith(".") or not target.is_file():
            return self.fail(404, "not found")
        types = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                 ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml",
                 ".png": "image/png", ".ico": "image/x-icon"}
        raw = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype or types.get(target.suffix, "application/octet-stream"))
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        if name == "index.html":
            self.send_header("Set-Cookie",
                             f"vd_session={STORE.session}; Path=/; HttpOnly; SameSite=Strict")
        self.end_headers()
        self.wfile.write(raw)

    # -- basic --------------------------------------------------------------
    def _health(self):
        self.send_json(200, {"ok": True, "app": "Venice Deck", "version": VERSION,
                             "build": BUILD, "pid": os.getpid(), "schema": SCHEMA,
                             "uptime_s": int(time.time() - START_TIME)})

    def _me(self):
        who = self._require()
        if who is None:
            return
        self.send_json(200, {"role": who["role"], "label": who["label"], "tid": who["tid"],
                             "keys": {"inference": key_hint(get_key("inference")),
                                      "admin": key_hint(get_key("admin"))},
                             "version": VERSION, "build": BUILD,
                             "stats": STORE.stats_summary()})

    def _stats(self):
        who = self._require()
        if who is None:
            return
        self.send_json(200, {"data": STORE.stats_summary()})

    def _audit(self):
        who = self._require()
        if who is None:
            return
        self.send_json(200, {"data": STORE.data["audit"][-120:]})

    def _models(self):
        if not self.whoami():
            return self.fail(401, "not authenticated")
        full = self.query().get("full") == "1"
        # Refresh a healthy cache every 5 minutes; retry a failed fetch at most
        # every 30 seconds instead of hammering upstream on every request.
        with MODEL_LOCK:
            stale = bool(MODEL_CACHE["entries"]) and time.time() - MODEL_CACHE["at"] > 300
            retry = not MODEL_CACHE["entries"] and time.time() - MODEL_CACHE["tried"] > 30
            if stale or retry:
                MODEL_CACHE["tried"] = time.time()
        if stale or retry:
            # The network call runs outside the lock, so a slow upstream cannot
            # stall the requests that only want to read the cache.
            entries = self._fetch_models()
            if entries:
                with MODEL_LOCK:
                    MODEL_CACHE.update(at=time.time(), entries=entries)
        with MODEL_LOCK:
            entries = list(MODEL_CACHE["entries"])
        if full:
            return self.send_json(200, {"data": entries})
        self.send_json(200, {"data": [m["id"] for m in entries]})

    def _fetch_models(self) -> list:
        """The model list, deduplicated and sorted. Empty when Venice is down."""
        for suffix in ("?type=text", ""):
            try:
                data = upstream_json("GET", "/models" + suffix, None, get_key("inference"),
                                     timeout=20)
            except Exception:
                continue
            entries = [m for m in (normalise_model(e) for e in as_model_list(data)) if m]
            if entries:
                unique = {entry["id"]: entry for entry in entries}
                return sorted(unique.values(), key=lambda m: m["id"])
        return []

    def _account_credits(self):
        """This account's own balance, usage and rate limits. Admin key optional."""
        who = self._require("owner", "admin")
        if who is None:
            return
        admin_key = get_key("admin")
        inference_key = get_key("inference")
        out = {"has_admin": bool(admin_key), "today": STORE.stats_summary()}
        if admin_key:
            for name, path in (("balance", "/billing/balance"),
                               ("usage", "/billing/usage-history?days=7")):
                try:
                    out[name] = upstream_json("GET", path, None, admin_key, timeout=25)
                except urllib.error.HTTPError as exc:
                    out[name] = {"error": f"HTTP {exc.code}"}
                except Exception as exc:
                    out[name] = {"error": str(exc)}
        else:
            out["balance"] = {"error": "an ADMIN key is required to read the balance"}
        out["billing"] = chain.parse_billing(out.get("balance")) if chain else {}
        out["wallet"] = str(STORE.data.get("wallet") or "")
        key = admin_key or inference_key
        if key:
            try:
                out["limits"] = upstream_json("GET", "/api_keys/rate_limits", None, key, timeout=20)
            except urllib.error.HTTPError as exc:
                out["limits"] = {"error": f"HTTP {exc.code}"}
            except Exception as exc:
                out["limits"] = {"error": str(exc)}
        self.send_json(200, out)

    # -- on-chain -----------------------------------------------------------
    def _wallet_get(self):
        """Read-only VVV / sVVV / DIEM / ETH for the saved Base address."""
        who = self._require("owner", "admin")
        if who is None:
            return
        if chain is None:
            return self.fail(500, "the funding module is missing from the app bundle")
        empty = {"configured": False, "contracts": chain.contracts()}
        address = str(STORE.data.get("wallet") or "")
        if not address:
            return self.send_json(200, empty)
        try:
            result = chain.read_wallet(address, get_key("admin") or get_key("inference"), UPSTREAM)
        except ValueError:
            return self.send_json(200, dict(empty, address=address,
                                            error="the saved address is not a Base address"))
        except Exception as exc:
            return self.send_json(200, dict(empty, address=address, error=str(exc)))
        self.send_json(200, result)

    def _wallet_set(self):
        who = self._require("owner")
        if who is None:
            return
        if chain is None:
            return self.fail(500, "the funding module is missing from the app bundle")
        address = str(self.body().get("address") or "").strip()
        if address and not chain.valid_address(address):
            return self.fail(400, "enter a Base address: 0x followed by 40 hex characters")
        with STORE.lock:
            STORE.data["wallet"] = address
            STORE.save()
        STORE.audit("owner", "wallet.set", address or "cleared")
        self.send_json(200, {"wallet": address})

    # -- funding PoC --------------------------------------------------------
    def _funding_plan(self):
        who = self._require("owner")
        if who is None:
            return
        if funding is None:
            return self.fail(500, "the funding transaction module is missing")
        payload = self.body()
        address = str(STORE.data.get("wallet") or "")
        if not chain or not chain.valid_address(address):
            return self.fail(400, "save a valid Base address first")
        try:
            before = baserpc.snapshot() if baserpc else {}
            plan = funding.build_plan(
                str(payload.get("action") or ""), address,
                str(payload.get("amount") or ""), payload.get("slippageBps", 100),
                get_key("admin") or get_key("inference"), UPSTREAM)
            plan["cost"] = baserpc.diff(before, baserpc.snapshot()) if baserpc else {}
        except ValueError as exc:
            return self.fail(400, str(exc))
        except Exception as exc:
            return self.fail(502, f"funding RPC failed: {exc}")
        STORE.audit("owner", "funding.plan", f"{plan['action']} {address}")
        self.send_json(200, plan)

    def _funding_receipt(self):
        who = self._require("owner")
        if who is None:
            return
        if funding is None:
            return self.fail(500, "the funding transaction module is missing")
        tx_hash = str(self.body().get("txHash") or "")
        try:
            receipt = funding.get_receipt(
                tx_hash, get_key("admin") or get_key("inference"), UPSTREAM)
        except ValueError as exc:
            return self.fail(400, str(exc))
        except Exception as exc:
            return self.fail(502, f"receipt RPC failed: {exc}")
        if receipt["status"] != "pending":
            STORE.audit("owner", "funding.receipt",
                        f"{receipt['status']} {receipt['transactionHash']}")
        self.send_json(200, receipt)

    def _web3_key_challenge(self):
        who = self._require("owner")
        if who is None:
            return
        payload = self.body()
        address = str(payload.get("address") or STORE.data.get("wallet") or "")
        api_key_type = str(payload.get("apiKeyType") or "INFERENCE").upper()
        saved = str(STORE.data.get("wallet") or "")
        if not chain or not chain.valid_address(address) or not saved:
            return self.fail(400, "save a valid Base address first")
        if address.lower() != saved.lower():
            return self.fail(400, "the address must match the saved Base wallet")
        if api_key_type not in ("INFERENCE", "ADMIN"):
            return self.fail(400, "apiKeyType must be INFERENCE or ADMIN")
        path = f"/api_keys/generate_web3_key?address={address}&apiKeyType={api_key_type}"
        try:
            data = upstream_json("GET", path, None, "", timeout=20)
        except Exception as exc:
            return self.fail(502, f"Venice key challenge failed: {exc}")
        body = unwrap(data)
        token, message = body.get("token"), body.get("message")
        if not isinstance(token, str) or not isinstance(message, str):
            return self.fail(502, "Venice returned an invalid key challenge")
        STORE.audit("owner", "web3_key.challenge", f"{api_key_type} {address}")
        self.send_json(200, {"address": address, "apiKeyType": api_key_type,
                             "token": token, "message": message})

    def _web3_key_mint(self):
        who = self._require("owner")
        if who is None:
            return
        payload = self.body()
        address = str(payload.get("address") or "")
        api_key_type = str(payload.get("apiKeyType") or "").upper()
        token = str(payload.get("token") or "")
        signature = str(payload.get("signature") or "")
        saved = str(STORE.data.get("wallet") or "")
        if not chain or not chain.valid_address(address) or not saved:
            return self.fail(400, "save a valid Base address first")
        if address.lower() != saved.lower():
            return self.fail(400, "the address must match the saved Base wallet")
        if api_key_type not in ("INFERENCE", "ADMIN"):
            return self.fail(400, "apiKeyType must be INFERENCE or ADMIN")
        if not token or len(token) > 8192 or not signature or len(signature) > 512:
            return self.fail(400, "invalid key challenge or signature")
        outgoing = {"address": address, "signature": signature, "token": token,
                    "apiKeyType": api_key_type}
        description = str(payload.get("description") or "").strip()
        if description:
            outgoing["description"] = description[:200]
        cap = payload.get("consumptionLimit")
        if cap is not None:
            if not isinstance(cap, dict):
                return self.fail(400, "consumptionLimit must be an object")
            limit = {}
            for name in ("diem", "usd"):
                value = cap.get(name)
                if value is None:
                    continue
                try:
                    value = float(value)
                except (TypeError, ValueError):
                    return self.fail(400, f"consumptionLimit.{name} must be a number")
                if value < 0:
                    return self.fail(400, f"consumptionLimit.{name} cannot be negative")
                limit[name] = value
            if limit:
                outgoing["consumptionLimit"] = limit
        try:
            data = upstream_json("POST", "/api_keys/generate_web3_key", outgoing, "",
                                 timeout=30)
        except Exception as exc:
            return self.fail(502, f"Venice key mint failed: {exc}")
        body = unwrap(data)
        api_key = body.get("apiKey")
        if not isinstance(api_key, str) or not api_key:
            return self.fail(502, "Venice did not return an API key")
        kind = "admin" if api_key_type == "ADMIN" else "inference"
        set_key(kind, api_key)
        STORE.audit("owner", "web3_key.mint", f"{kind} {address}")
        self.send_json(200, {"ok": True, "kind": kind, "hint": key_hint(api_key)})

    # -- x402 wallet rail ------------------------------------------------------
    def _x402_balance(self):
        """Relay Venice's prepaid-USDC balance read for the wallet.

        The page builds and wallet-signs the single-use SIGN-IN-WITH-X proof
        (fresh nonce, 5-minute validity); this endpoint only forwards it, so
        no private key ever reaches the server."""
        who = self._require("owner")
        if who is None:
            return
        payload = self.body()
        address = str(payload.get("address") or "")
        siwx = str(payload.get("siwx") or "")
        saved = str(STORE.data.get("wallet") or "")
        if not chain or not chain.valid_address(address) or not saved:
            return self.fail(400, "save a valid Base address first")
        if address.lower() != saved.lower():
            return self.fail(400, "the address must match the saved Base wallet")
        if not siwx or len(siwx) > 8192:
            return self.fail(400, "missing sign-in-with-x proof")
        request = urllib.request.Request(
            UPSTREAM.rstrip("/") + f"/x402/balance/{address}",
            headers={"Accept": "application/json", "SIGN-IN-WITH-X": siwx},
            method="GET")
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                data = json.loads(response.read())
        except urllib.error.HTTPError as exc:
            detail = exc.read()[:300].decode("utf-8", "replace")
            return self.fail(exc.code if 400 <= exc.code < 600 else 502,
                             f"Venice x402 answered HTTP {exc.code}: {detail}")
        except Exception as exc:
            return self.fail(502, f"cannot reach Venice: {exc}")
        STORE.audit("owner", "x402.balance", address)
        self.send_json(200, data)

    # -- keys ---------------------------------------------------------------
    def _keys_status(self):
        if not self.whoami():
            return self.fail(401, "not authenticated")
        self.send_json(200, {"inference": key_hint(get_key("inference")),
                             "admin": key_hint(get_key("admin")),
                             "vault": "keychain" if keychain_cli() else "file"})

    def _keys_set(self):
        who = self._require("owner")
        if who is None:
            return
        payload = self.body()
        which = payload.get("kind")
        if which not in ("inference", "admin"):
            return self.fail(400, "kind must be inference or admin")
        value = str(payload.get("value") or "").strip()
        if value and len(value) < 12:
            return self.fail(400, "that does not look like a Venice API key")
        previous = get_key(which)
        set_key(which, value)
        note = ""
        if value and value != previous:
            note = self._probe_key(which, value)
        STORE.audit("owner", "key.set", f"{which} {note}".strip())
        self.send_json(200, {"ok": True, "kind": which, "hint": key_hint(value), "probe": note})

    def _probe_key(self, kind: str, value: str) -> str:
        """Cheap liveness check so a bad key is caught at save time, not mid-chat."""
        path = "/models" if kind == "inference" else "/api_keys/rate_limits"
        try:
            upstream_json("GET", path, None, value, timeout=15)
            return "verified"
        except urllib.error.HTTPError as exc:
            return {401: "rejected by Venice (401)", 403: "not permitted for this key type"}.get(
                exc.code, f"HTTP {exc.code}")
        except Exception as exc:
            return f"unverified ({type(exc).__name__})"

    def _keys_clear(self):
        who = self._require("owner")
        if who is None:
            return
        which = (self.body() or {}).get("kind", "inference")
        if which not in ("inference", "admin"):
            return self.fail(400, "kind must be inference or admin")
        set_key(which, "")
        STORE.audit("owner", "key.clear", which)
        self.send_json(200, {"ok": True})

    def _session_reset(self):
        who = self._require("owner")
        if who is None:
            return
        with STORE.lock:
            STORE.data["session"] = b64e(secrets.token_bytes(24))
            STORE.save()
        STORE.audit("owner", "session.reset")
        self.send_json(200, {"ok": True},
                       {"Set-Cookie": "vd_session=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict"})

    # -- owner console --------------------------------------------------------
    def _console_get(self):
        who = self._require("owner")
        if who is None:
            return
        self.send_json(200, self._console_state())

    def _console_state(self) -> dict:
        try:
            size = STATE_FILE.stat().st_size
        except OSError:
            size = 0
        with STORE.lock:
            threads = list(STORE.data["threads"])
            counts = {
                "threads": len(threads),
                "messages": sum(len(t.get("messages", [])) for t in threads),
                "tokens": len(STORE.data["tokens"]),
                "stats": len(STORE.data["stats"]),
                "audit": len(STORE.data["audit"]),
            }
            wallet = str(STORE.data.get("wallet") or "")
        return {
            "version": VERSION,
            "build": BUILD,
            "pid": os.getpid(),
            "port": self.port,
            "python": sys.version.split()[0],
            "upstream": UPSTREAM,
            "uptime_s": int(time.time() - START_TIME),
            "vault": "keychain" if keychain_cli() else "file",
            "keys": {"inference": bool(get_key("inference")), "admin": bool(get_key("admin"))},
            "wallet": wallet,
            "counts": counts,
            "rpc": baserpc.snapshot() if baserpc else {},
            "state_bytes": size,
            "log_tail": self._log_tail(80),
        }

    def _log_tail(self, lines: int) -> list:
        try:
            with open(STATE_DIR / "server.log", "rb") as handle:
                handle.seek(0, 2)
                size = handle.tell()
                handle.seek(max(0, size - 16384))
                blob = handle.read().decode("utf-8", "replace")
            return blob.splitlines()[-lines:]
        except OSError:
            return []

    def _console_post(self):
        who = self._require("owner")
        if who is None:
            return
        action = str(self.body().get("action") or "")
        if action == "clear_model_cache":
            with MODEL_LOCK:
                MODEL_CACHE.update(at=0.0, tried=0.0, entries=[])
            result = {"ok": True, "note": "model cache cleared; the list reloads on next use"}
        elif action == "probe_upstream":
            started = time.time()
            try:
                data = upstream_json("GET", "/models", None, "", timeout=10)
                count = len(as_model_list(data))
                result = {"ok": True,
                          "note": f"Venice reachable in {int((time.time() - started) * 1000)} ms; "
                                  f"{count} models visible without a key"}
            except urllib.error.HTTPError as exc:
                result = {"ok": False, "note": f"Venice answered HTTP {exc.code}"}
            except Exception as exc:
                result = {"ok": False, "note": f"cannot reach Venice: {exc}"}
        elif action == "prune_stats":
            cutoff = now() - 30 * 86400
            with STORE.lock:
                before = len(STORE.data["stats"])
                STORE.data["stats"] = [r for r in STORE.data["stats"] if r.get("ts", 0) >= cutoff]
                after = len(STORE.data["stats"])
                STORE.save()
            result = {"ok": True,
                      "note": f"kept {after} of {before} stat rows (dropped rows older than 30 days)"}
        elif action == "prune_audit":
            with STORE.lock:
                before = len(STORE.data["audit"])
                del STORE.data["audit"][:-AUDIT_KEEP]
                after = len(STORE.data["audit"])
                STORE.save()
            result = {"ok": True, "note": f"kept {after} of {before} audit rows"}
        elif action == "export_state":
            with STORE.lock:
                data = json.loads(jdump(STORE.data))
            data["secret"] = "[redacted]"
            data["session"] = "[redacted]"
            for token in data.get("tokens", []):
                token["token"] = "[redacted]"
            result = {"ok": True, "note": "redacted state export ready", "export": data}
        elif action == "revoke_all_tokens":
            with STORE.lock:
                before = len(STORE.data["tokens"])
                for record in STORE.data["tokens"]:
                    record["revoked"] = True
                STORE.save()
            result = {"ok": True, "note": f"revoked {before} token(s)"}
        elif action == "delete_all_threads":
            with STORE.lock:
                before = len(STORE.data["threads"])
                STORE.data["threads"] = []
                STORE.save()
            result = {"ok": True, "note": f"deleted {before} chat(s)"}
        elif action == "restart":
            self.send_json(200, {"ok": True,
                                 "note": "restarting the server; the page reconnects automatically"})
            STORE.audit("owner", "console", action)

            def _respawn():
                time.sleep(0.5)
                try:
                    log = open(STATE_DIR / "server.log", "a")
                    subprocess.Popen(
                        [sys.executable, str(Path(__file__).resolve()), "--port", str(self.port)],
                        stdout=log, stderr=log, start_new_session=True)
                    log.close()
                except Exception as exc:
                    sys.stderr.write(f"restart failed: {exc}\n")
                    sys.stderr.flush()
                os._exit(0)

            threading.Timer(1.0, _respawn).start()
            return
        else:
            return self.fail(400, "unknown console action")
        STORE.audit("owner", "console", action)
        self.send_json(200, result)

    # -- tokens -------------------------------------------------------------
    def _tokens_list(self):
        who = self._require("owner", "admin")
        if who is None:
            return
        reveal = self.query().get("reveal") == "1"
        rows = [public_token(r, reveal) for r in STORE.tokens()]
        if who["role"] == "admin":
            rows = [r for r in rows if r["role"] != "owner"]
        rows.sort(key=lambda r: r["iat"], reverse=True)
        self.send_json(200, {"data": rows, "now": now(), "day": day_key()})

    def _tokens_mint(self):
        who = self._require("owner", "admin")
        if who is None:
            return
        payload = self.body()
        role = str(payload.get("role") or "user")
        if role not in ROLES:
            return self.fail(400, "unknown role")
        if role == "owner" and who["role"] != "owner":
            return self.fail(403, "only an owner may mint an owner token")
        if who["role"] == "admin" and role in ("admin", "owner"):
            return self.fail(403, "an admin may only mint user tokens")
        try:
            days = max(0, min(3650, int(payload.get("days") or 0)))
            limit = max(0, int(payload.get("max_uses") or 0))
            daily = max(0, int(payload.get("daily") or 0))
        except (TypeError, ValueError):
            return self.fail(400, "days, max_uses and daily must be integers")
        models = payload.get("models")
        if models is not None and not (isinstance(models, list)
                                       and all(isinstance(m, str) for m in models)):
            return self.fail(400, "models must be a list of model ids")
        record = mint_token(str(payload.get("label") or "token"), role, days, limit, daily, models)
        STORE.audit(f"{who['role']}:{who['label']}", "token.mint", f"{role} {record['label']}")
        self.send_json(200, {"ok": True, "token": record["token"], "meta": public_token(record)})

    def _tokens_revoke(self):
        who = self._require("owner", "admin")
        if who is None:
            return
        tid = str(self.body().get("tid") or "")
        if not TID_RE.match(tid):
            return self.fail(400, "bad tid")
        with STORE.lock:
            record = STORE.find_token(tid)
            if record is None:
                return self.fail(404, "no such token")
            if who["role"] == "admin" and record["role"] == "owner":
                return self.fail(403, "an admin may not revoke an owner token")
            record["revoked"] = True
            STORE.save()
        STORE.audit(f"{who['role']}:{who['label']}", "token.revoke", record["label"])
        self.send_json(200, {"ok": True})

    # -- threads ------------------------------------------------------------
    def _threads_list(self):
        if not self.whoami():
            return self.fail(401, "not authenticated")
        rows = [{"tid": t["tid"], "title": t.get("title", ""), "iat": t.get("iat", 0),
                 "uat": t.get("uat", 0), "model": t.get("model", ""),
                 "count": len(t.get("messages", []))} for t in STORE.threads()]
        self.send_json(200, {"data": rows})

    def _threads_create(self):
        if not self.whoami():
            return self.fail(401, "not authenticated")
        payload = self.body()
        thread = STORE.new_thread(str(payload.get("title") or "New chat"),
                                  str(payload.get("model") or ""))
        self.send_json(200, {"data": thread})

    def _thread_get(self, tid: str):
        if not self.whoami():
            return self.fail(401, "not authenticated")
        thread = STORE.find_thread(tid)
        if thread is None:
            return self.fail(404, "no such thread")
        self.send_json(200, {"data": thread})

    def _thread_update(self, tid: str):
        if not self.whoami():
            return self.fail(401, "not authenticated")
        payload = self.body()
        with STORE.lock:
            thread = STORE.find_thread(tid)
            if thread is None:
                return self.fail(404, "no such thread")
            if isinstance(payload.get("title"), str) and payload["title"].strip():
                thread["title"] = payload["title"].strip()[:80]
            if isinstance(payload.get("model"), str) and payload["model"]:
                thread["model"] = payload["model"]
            thread["uat"] = now()
            STORE.save()
        self.send_json(200, {"ok": True})

    def _thread_delete(self, tid: str):
        if not self.whoami():
            return self.fail(401, "not authenticated")
        with STORE.lock:
            before = len(STORE.data["threads"])
            STORE.data["threads"] = [t for t in STORE.data["threads"] if t["tid"] != tid]
            removed = before != len(STORE.data["threads"])
            STORE.save()
        if not removed:
            return self.fail(404, "no such thread")
        STORE.audit("session", "thread.delete", tid)
        self.send_json(200, {"ok": True})

    # -- chat ---------------------------------------------------------------
    def _chat(self):
        who = self._require()
        if who is None:
            return
        payload = self.body()
        messages = payload.get("messages")
        if not isinstance(messages, list) or not messages:
            return self.fail(400, "messages required")
        model = str(payload.get("model") or "").strip()
        if not model:
            return self.fail(400, "model required")
        scope = who.get("models")
        if scope and model not in scope:
            return self.fail(403, f"token is not scoped to {model}")
        if who["tid"] != "session":
            ok, reason = consume_use(who["tid"])
            if not ok:
                return self.fail(429, f"token {reason}")

        key = get_key("inference")
        if not key:
            return self.fail(400, "no Venice API key configured")

        system = payload.get("system")
        if isinstance(system, str) and system.strip():
            messages = [{"role": "system", "content": system.strip()}] + messages

        try:
            temperature = float(payload.get("temperature", 0.7))
        except (TypeError, ValueError):
            return self.fail(400, "temperature must be a number")
        forward = {"model": model, "messages": messages, "stream": True,
                   "temperature": temperature}
        if payload.get("max_tokens"):
            try:
                forward["max_tokens"] = int(payload["max_tokens"])
            except (TypeError, ValueError):
                return self.fail(400, "max_tokens must be an integer")

        thread = STORE.find_thread(str(payload.get("thread_id") or "")) \
            if payload.get("thread_id") else None
        user_text = ""
        for message in reversed(messages):
            if message.get("role") == "user":
                user_text = str(message.get("content") or "")
                break

        started = time.time()
        try:
            response = self._open_upstream(forward, key)
        except urllib.error.HTTPError as exc:
            detail = exc.read()[:300].decode("utf-8", "replace")
            STORE.audit(f"{who['role']}:{who['label']}", "chat.error", f"{exc.code} {detail[:120]}")
            return self.fail(exc.code if 400 <= exc.code < 600 else 502,
                             f"upstream {exc.code}: {detail}")
        except urllib.error.URLError as exc:
            return self.fail(502, f"cannot reach Venice: {exc.reason}")

        STORE.audit(f"{who['role']}:{who['label']}", "chat", model)
        # Venice answers inference calls with live balance headers; keep them so
        # the page can show the remaining DIEM/USD after every reply.
        balance_diem = response.headers.get("x-venice-balance-diem")
        balance_usd = response.headers.get("x-venice-balance-usd")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

        collected, usage = [], {"tin": 0, "tout": 0}
        try:
            with response:
                for line in response:
                    if not line.strip():
                        continue
                    self.wfile.write(line if line.endswith(b"\n\n") else line + b"\n")
                    self.wfile.flush()
                    if not line.startswith(b"data:"):
                        continue
                    chunk = line[5:].strip()
                    if chunk in (b"[DONE]", b""):
                        continue
                    try:
                        parsed = json.loads(chunk)
                    except ValueError:
                        continue
                    token_usage = parsed.get("usage")
                    if isinstance(token_usage, dict):
                        usage["tin"] = int(token_usage.get("prompt_tokens") or usage["tin"] or 0)
                        usage["tout"] = int(token_usage.get("completion_tokens") or usage["tout"] or 0)
                    choices = parsed.get("choices") or []
                    if choices:
                        delta = choices[0].get("delta") or {}
                        if isinstance(delta.get("content"), str):
                            collected.append(delta["content"])
        except (BrokenPipeError, ConnectionResetError):
            pass

        elapsed = int((time.time() - started) * 1000)
        answer = "".join(collected)
        if answer:
            STORE.stat(model, elapsed, usage["tin"], usage["tout"], who["role"])
            if thread is not None:
                self._persist_turn(thread, model, user_text, answer, usage, elapsed)
        try:
            meta = {"venice_deck": {"ms": elapsed, "tin": usage["tin"], "tout": usage["tout"],
                                    "thread": thread["tid"] if thread else None}}
            if balance_diem is not None:
                meta["venice_deck"]["bal_diem"] = balance_diem
            if balance_usd is not None:
                meta["venice_deck"]["bal_usd"] = balance_usd
            self.wfile.write(f"data: {json.dumps(meta)}\n\n".encode())
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _open_upstream(self, forward: dict, key: str):
        """One retry on 429/5xx before any bytes reach the client."""
        request_body = json.dumps(forward).encode("utf-8")
        headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json",
                   "Accept": "text/event-stream"}
        last_error = None
        for attempt in range(2):
            request = urllib.request.Request(UPSTREAM.rstrip("/") + "/chat/completions",
                                             data=request_body, headers=headers, method="POST")
            try:
                return urllib.request.urlopen(request, timeout=300)
            except urllib.error.HTTPError as exc:
                last_error = exc
                if exc.code not in (429, 500, 502, 503, 504) or attempt == 1:
                    raise
                time.sleep(1.0)
            except urllib.error.URLError:
                if attempt == 1:
                    raise
                time.sleep(0.7)
        raise last_error  # pragma: no cover

    def _persist_turn(self, thread: dict, model: str, user_text: str, answer: str,
                      usage: dict, elapsed: int) -> None:
        with STORE.lock:
            live = STORE.find_thread(thread["tid"])
            if live is None:
                return
            messages = live.setdefault("messages", [])
            if user_text:
                messages.append({"role": "user", "content": user_text, "ts": now()})
            messages.append({"role": "assistant", "content": answer, "ts": now(),
                             "model": model, "ms": elapsed,
                             "tin": usage["tin"], "tout": usage["tout"]})
            del messages[:-MESSAGE_LIMIT]
            live["uat"] = now()
            if live.get("title") in ("", "New chat") and user_text:
                live["title"] = " ".join(user_text.split())[:60]
            STORE.save()


def main() -> int:
    global UPSTREAM
    parser = argparse.ArgumentParser(description="Venice Deck local client")
    parser.add_argument("--port", type=int, default=int(os.environ.get("VD_PORT", 8787)))
    parser.add_argument("--upstream", default=os.environ.get("VD_UPSTREAM", DEFAULT_UPSTREAM))
    args = parser.parse_args()
    UPSTREAM = args.upstream

    # Retry the bind so a restarting server can wait for the old process to
    # release the port; the owner console's restart action spawns this file again.
    server = None
    for attempt in range(40):
        try:
            server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
            break
        except OSError:
            if attempt == 39:
                raise
            time.sleep(0.5)
    server.daemon_threads = True
    sys.stderr.write(f"Venice Deck {VERSION} build {BUILD} on http://127.0.0.1:{args.port} "
                     f"(upstream {UPSTREAM})\n")
    sys.stderr.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
