"""A local model proxy with failover across several model providers (optional; stdlib only).

The agent CLI (Claude Code: ``ANTHROPIC_BASE_URL=http://127.0.0.1:PORT``) sends Anthropic Messages
requests here, and the proxy forwards each one to the first of its configured **upstreams** that
answers. An upstream is any service that speaks the Anthropic Messages API (``POST /v1/messages``,
streamed or not): a model provider's own API, or a gateway in front of it.

    python -m cadmind_einstein.model_proxy --config proxy.toml [--port N] [--check]

How a request is routed (docs/MINER.md, "Several model providers with automatic failover"):

- **Candidates.** Each upstream maps the asked model to an ordered list of its own model ids
  (``[upstream.models]``; the first is the asked model on that upstream, the others are its
  secondary models, e.g. Sonnet, then Opus). The candidates are every upstream's list, in upstream
  order: the secondary models of an upstream come before the next upstream.
- **Before the first byte** of an answer is sent on, a failed attempt is not seen by the agent:
  the same request goes to the next candidate, unchanged but for its model id and the upstream's
  headers. What each failure does (:func:`classify`):

  - *capacity* (408, 409, 429, 503, 504, 529, a "model unavailable" answer, no first byte within
    ``first_byte_s``): that model on that upstream cools down for ``cool_s`` and is marked
    degraded; the next model of the same upstream's list is tried;
  - *upstream* (no connection, 401/403 auth, 402 or another payment, credit or usage-limit
    answer, 500/502 and other 5xx): the whole upstream cools down; its other models are skipped
    and the next upstream is tried;
  - *request* (any other 4xx: the request itself was refused, e.g. a header it does not accept):
    the next upstream is tried; nothing cools down;
  - a dropped connection (reset, closed before an answer) is retried on the same candidate up to
    ``drop_retries`` times first, then handled as *upstream*.

  When every candidate failed, the last upstream answer is passed to the agent as it came (its
  status and body), so the agent CLI reports it as it would without the proxy; when no upstream
  answered at all, the agent gets a 502 ``api_error``.
- **Cooling and degraded candidates** are not refused: they are tried last, after every fresh one.
  A model degraded within ``degraded_s`` is tried last by new sessions only, so a new session
  starts on the next model of its list and keeps its prompt cache there.
- **After the first byte** an answer cannot be replayed: a failure mid-stream ends the answer to
  the agent, and that candidate cools down, so the agent's own retry lands on the next one.
- **Sticky sessions.** A session (the ``session_header`` the agent sends, Claude Code's session id)
  whose request was served by any candidate but the first stays on that candidate for ``sticky_s``
  after its last request there, so its prompt cache is not rebuilt on every switch.

Keys are read from files (``key_file``) or environment variables (``key_env``), never from the
config file. The proxy listens on 127.0.0.1 only. With ``$CADMIND_MODEL_PROXY_TOKEN`` set, it
answers only requests carrying that token (``x-api-key`` or ``Authorization: Bearer``), so another
local user cannot spend the keys; the reference miner sets one for its agent.

One JSON line per request goes to stdout and to ``usage_log`` (when set): the upstream and model
that served it, the model asked for, its status, timing, token usage when the upstream reported it
and every failed attempt. It never holds a key, a header or any request or answer text.
"""

from __future__ import annotations

import argparse
import contextlib
import hmac
import http.client
import json
import os
import re
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

HOST = "127.0.0.1"
"""The only address the proxy listens on."""
LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})
DEFAULT_PORT = 8787
TOKEN_ENV = "CADMIND_MODEL_PROXY_TOKEN"  # noqa: S105 -- a variable name, not a token
"""The environment variable holding the local token a request must carry (none: not checked)."""
HEALTH_PATH = "/_proxy/health"
UPSTREAM_HEADER = "x-model-proxy-upstream"
"""Added to each answer: the upstream that served it."""

CAPACITY_CODES = frozenset({408, 409, 429, 503, 504, 529})
AUTH_CODES = frozenset({401, 403})
PAYMENT = re.compile(
    rb"credit|balance|billing|payment|insufficient|quota|spend(?:ing)? limit|usage limit",
    re.IGNORECASE,
)
MODEL_UNAVAILABLE = re.compile(
    rb"model[^\n]{0,60}?(?:unavailable|not available|overloaded|capacity|cooling)",
    re.IGNORECASE,
)
_ERROR_TYPE = re.compile(r"[a-z][a-z0-9_]{0,39}")

DROP_IN = frozenset(
    {
        "host",
        "authorization",
        "x-api-key",
        "content-length",
        "accept-encoding",
        "connection",
        "keep-alive",
        "transfer-encoding",
        "proxy-connection",
        "proxy-authorization",
        "te",
        "trailer",
        "upgrade",
    }
)
"""Request headers never forwarded: hop-by-hop ones and the agent's own credentials."""
HOP_OUT = frozenset(
    {"connection", "keep-alive", "transfer-encoding", "content-length", "content-encoding"}
)
"""Answer headers not passed on as they came (the proxy sends the body chunked)."""
_CTX = ssl.create_default_context()


class ConfigError(ValueError):
    """The config file cannot be used (the message says why, never a key)."""


@dataclass
class Upstream:
    name: str
    base_url: str
    key: str = field(repr=False)
    auth: str = "x-api-key"
    model_ids: str = "as-is"
    models: dict[str, list[str]] = field(default_factory=dict)
    drop_headers: frozenset[str] = frozenset()
    drop_betas: frozenset[str] = frozenset()
    headers: dict[str, str] = field(default_factory=dict)

    def ladder(self, asked: str) -> list[str]:
        """This upstream's model ids for ``asked``, in the order they are tried."""
        if not asked:
            return [""]
        got = self.models.get(asked) or self.models.get(map_model_id(asked, self.model_ids))
        return list(got) if got else [map_model_id(asked, self.model_ids)]


@dataclass
class Config:
    upstreams: list[Upstream]
    port: int = DEFAULT_PORT
    cool_s: float = 60.0
    sticky_s: float = 21600.0
    degraded_s: float = 1800.0
    first_byte_s: float = 120.0
    read_s: float = 900.0
    drop_retries: int = 2
    session_header: str = "x-claude-code-session-id"
    usage_log: str = ""


def map_model_id(model: str, style: str) -> str:
    """A model id in an upstream's form: ``as-is``; ``dashed`` (``anthropic/claude-sonnet-5.5``
    -> ``claude-sonnet-5-5``); ``openrouter`` (``claude-sonnet-5-5`` ->
    ``anthropic/claude-sonnet-5.5``)."""
    if style == "dashed":
        bare = model.split("/", 1)[1] if model.startswith("anthropic/") else model
        return re.sub(r"(\d)\.(\d)", r"\1-\2", bare)
    if style == "openrouter":
        if "/" in model or not model.startswith("claude-"):
            return model
        dotted = re.sub(r"-(\d{1,2})-(\d{1,2})(?=$|-\d{8}$)", r"-\1.\2", model)
        return "anthropic/" + dotted
    return model


def _read_key(spec: Mapping[str, Any], name: str, env: Mapping[str, str], base: Path) -> str:
    if "api_key" in spec or "key" in spec:
        raise ConfigError(
            f"upstream {name}: a key in the config file is refused; name a key_file or key_env"
        )
    if spec.get("key_file"):
        path = Path(str(spec["key_file"])).expanduser()
        path = path if path.is_absolute() else base / path
        try:
            key = path.read_text(encoding="utf-8").strip()
        except OSError as e:
            raise ConfigError(f"upstream {name}: key_file {path}: {type(e).__name__}") from e
    elif spec.get("key_env"):
        key = env.get(str(spec["key_env"]), "").strip()
        if not key:
            raise ConfigError(f"upstream {name}: ${spec['key_env']} is not set")
    else:
        raise ConfigError(f"upstream {name}: key_file or key_env is required")
    if not key:
        raise ConfigError(f"upstream {name}: its key is empty")
    return key


def _models(raw: Any, name: str) -> dict[str, list[str]]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ConfigError(f"upstream {name}: models must be a table")
    out: dict[str, list[str]] = {}
    for asked, to in raw.items():
        ids = [to] if isinstance(to, str) else to
        if not isinstance(ids, list) or not ids or not all(isinstance(m, str) and m for m in ids):
            raise ConfigError(f"upstream {name}: models.{asked} must be a model id or a list")
        out[str(asked)] = list(ids)
    return out


def load_config(path: Path, env: Mapping[str, str] | None = None) -> Config:
    """The config at ``path`` (TOML), its keys read from their files or the environment."""
    env = os.environ if env is None else env
    try:
        raw = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ConfigError(f"{path}: {e}") from e
    host = str(raw.get("host", HOST))
    if host not in LOOPBACK:
        raise ConfigError(f"host {host!r}: the proxy listens on 127.0.0.1 only")
    ups_raw = raw.get("upstream") or []
    if not isinstance(ups_raw, list) or not ups_raw:
        raise ConfigError("at least one [[upstream]] is required")
    base = Path(path).resolve().parent
    ups: list[Upstream] = []
    for i, spec in enumerate(ups_raw):
        name = str(spec.get("name") or f"upstream{i + 1}")
        url = str(spec.get("base_url") or "").rstrip("/")
        if urlsplit(url).scheme not in ("http", "https") or not urlsplit(url).hostname:
            raise ConfigError(f"upstream {name}: base_url must be an http(s) URL")
        auth = str(spec.get("auth", "x-api-key")).lower()
        if auth not in ("x-api-key", "bearer"):
            raise ConfigError(f"upstream {name}: auth must be x-api-key or bearer")
        style = str(spec.get("model_ids", "as-is"))
        if style not in ("as-is", "dashed", "openrouter"):
            raise ConfigError(f"upstream {name}: model_ids must be as-is, dashed or openrouter")
        headers = spec.get("headers") or {}
        if any(k.lower() in ("authorization", "x-api-key") for k in headers):
            raise ConfigError(f"upstream {name}: credentials go in key_file or key_env")
        ups.append(
            Upstream(
                name=name,
                base_url=url,
                key=_read_key(spec, name, env, base),
                auth=auth,
                model_ids=style,
                models=_models(spec.get("models"), name),
                drop_headers=frozenset(h.lower() for h in spec.get("drop_headers") or []),
                drop_betas=frozenset(spec.get("drop_betas") or []),
                headers={str(k): str(v) for k, v in headers.items()},
            )
        )
    if len({u.name for u in ups}) != len(ups):
        raise ConfigError("upstream names must be distinct")
    return Config(
        upstreams=ups,
        port=int(raw.get("port", DEFAULT_PORT)),
        cool_s=float(raw.get("cool_s", 60)),
        sticky_s=float(raw.get("sticky_s", 21600)),
        degraded_s=float(raw.get("degraded_s", 1800)),
        first_byte_s=float(raw.get("first_byte_s", 120)),
        read_s=float(raw.get("read_s", 900)),
        drop_retries=int(raw.get("drop_retries", 2)),
        session_header=str(raw.get("session_header", "x-claude-code-session-id")).lower(),
        usage_log=str(Path(raw["usage_log"]).expanduser()) if raw.get("usage_log") else "",
    )


def classify(status: int, body: bytes) -> str:
    """What a non-2xx answer before the first byte means: ``capacity`` (the model: its next
    model on the same upstream), ``upstream`` (the whole upstream: the next upstream) or
    ``request`` (this request: the next upstream, nothing cools)."""
    if status == 402 or (400 <= status < 500 and PAYMENT.search(body)):
        return "upstream"
    if status in AUTH_CODES:
        return "upstream"
    if status in CAPACITY_CODES:
        return "capacity"
    if status >= 500:
        return "upstream"
    if MODEL_UNAVAILABLE.search(body):
        return "capacity"
    return "request"


def error_type(body: bytes) -> str:
    """The ``error.type`` of an Anthropic-style error body, when it is a short identifier
    (logged; the message itself never is)."""
    try:
        got = json.loads(body).get("error", {}).get("type", "")
    except (ValueError, AttributeError):
        return ""
    return got if isinstance(got, str) and _ERROR_TYPE.fullmatch(got) else ""


class Usage:
    """Token usage read from an SSE stream or a JSON body as it passes (integers only)."""

    def __init__(self) -> None:
        self.buf = b""
        self.u: dict[str, int] = {}

    def _take(self, obj: Any) -> None:
        if not isinstance(obj, dict):
            return
        u = obj.get("usage") or (obj.get("message") or {}).get("usage")
        if isinstance(u, dict):
            for k, v in u.items():
                if isinstance(v, int) and not isinstance(v, bool) and _ERROR_TYPE.fullmatch(k):
                    self.u[k] = v

    def feed(self, chunk: bytes) -> None:
        self.buf += chunk
        *lines, self.buf = self.buf.split(b"\n")
        for ln in lines:
            if ln.startswith(b"data:") and b"usage" in ln:
                with contextlib.suppress(ValueError):
                    self._take(json.loads(ln[5:]))

    def body(self, data: bytes) -> None:
        try:
            self._take(json.loads(data))
        except ValueError:
            self.feed(data + b"\n")


Key = tuple[str, str]
"""A candidate: (upstream name, upstream model id)."""


class State:
    """Cool-downs, degraded models and sticky sessions, shared by the request threads."""

    def __init__(self, cfg: Config, clock: Any = time.time) -> None:
        self.cfg, self.clock = cfg, clock
        self.lock = threading.Lock()
        self.up_cool: dict[str, float] = {}
        self.model_cool: dict[Key, float] = {}
        self.degraded: dict[Key, float] = {}
        self.sticky: dict[tuple[str, str], tuple[Key, float]] = {}

    def cool_upstream(self, name: str) -> None:
        with self.lock:
            self.up_cool[name] = self.clock() + self.cfg.cool_s

    def cool_model(self, key: Key, *, degraded: bool) -> None:
        with self.lock:
            now = self.clock()
            self.model_cool[key] = now + self.cfg.cool_s
            if degraded:
                self.degraded[key] = now

    def plan(self, asked: str, session: str) -> tuple[list[Key], Key | None]:
        """The candidates for one request, in the order they are tried, and its sticky one."""
        base = [(u.name, m) for u in self.cfg.upstreams for m in u.ladder(asked)]
        with self.lock:
            now = self.clock()
            for k in [k for k, (_, at) in self.sticky.items() if now - at > self.cfg.sticky_s]:
                del self.sticky[k]
            got = self.sticky.get((session, asked)) if session else None
            stuck = got[0] if got and got[0] in base else None
            # a sticky session starts on its candidate; the ones before it are its last resort
            head, tail = base, []
            if stuck is not None:
                i = base.index(stuck)
                head, tail = base[i:], base[:i]

            def deferred(k: Key) -> bool:
                if now < self.up_cool.get(k[0], 0.0) or now < self.model_cool.get(k, 0.0):
                    return True
                # a new session starts below a model that ran out lately: it keeps its cache there
                return stuck is None and now - self.degraded.get(k, -1e18) < self.cfg.degraded_s

            late = [k for k in head if deferred(k)]
        return [k for k in head if k not in late] + late + tail, stuck

    def served(self, asked: str, session: str, key: Key, first: Key) -> None:
        if not session:
            return
        with self.lock:
            if key == first:
                self.sticky.pop((session, asked), None)
            else:
                self.sticky[(session, asked)] = (key, self.clock())


class Logger:
    def __init__(self, path: str, out: Any = None) -> None:
        self.path, self.out = path, out
        self.lock = threading.Lock()

    def __call__(self, rec: dict[str, Any]) -> None:
        line = json.dumps({"ts": round(time.time(), 3), **rec}, separators=(",", ":"))
        with self.lock:
            out = self.out if self.out is not None else sys.stdout
            print(line, file=out, flush=True)
            if self.path and "event" not in rec:
                try:
                    with Path(self.path).open("a", encoding="utf-8") as f:
                        f.write(line + "\n")
                except OSError:
                    pass


class _Attempt:
    """What one attempt came to before the first byte: ``kind`` '' when it answered 2xx."""

    def __init__(self) -> None:
        self.status = 0
        self.kind = ""
        self.body = b""
        self.ctype = ""
        self.error = ""


def make_handler(cfg: Config, state: State, log: Logger, token: str) -> type:
    ups = {u.name: u for u in cfg.upstreams}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 -- stdlib's name
            pass  # one JSON line per request instead

        def do_GET(self) -> None:
            if self.path == HEALTH_PATH:
                self._json(200, {"ok": True, "pid": os.getpid()})
                return
            self.route(b"")

        def do_POST(self) -> None:
            n = int(self.headers.get("content-length") or 0)
            self.route(self.rfile.read(n) if n else b"")

        def _authorized(self) -> bool:
            if not token:
                return True
            bearer = self.headers.get("authorization", "")
            given = [self.headers.get("x-api-key", "")]
            if bearer.lower().startswith("bearer "):
                given.append(bearer[7:].strip())
            return any(g and hmac.compare_digest(g.encode(), token.encode()) for g in given)

        def route(self, body: bytes) -> None:
            t0 = time.time()
            if not self._authorized():
                self._json(401, _err("authentication_error", "the proxy's local token is wrong"))
                return
            try:
                j = json.loads(body) if body else None
            except ValueError:
                j = None
            asked = j.get("model", "") if isinstance(j, dict) else ""
            asked = asked if isinstance(asked, str) else ""
            session = self.headers.get(cfg.session_header, "")
            heads = {k: v for k, v in self.headers.items() if k.lower() not in DROP_IN}
            plan, stuck = state.plan(asked, session)
            first = (cfg.upstreams[0].name, cfg.upstreams[0].ladder(asked)[0])
            attempts: list[dict[str, Any]] = []
            skip: set[str] = set()
            last: _Attempt | None = None
            for key in plan:
                if key[0] in skip:
                    continue
                up = ups[key[0]]
                data = body
                if isinstance(j, dict) and key[1] and key[1] != asked:
                    data = json.dumps({**j, "model": key[1]}).encode()
                drops = 0
                while True:
                    at = self.attempt(up, key, self._heads(up, heads), data, asked, t0, attempts)
                    if at is None:  # answered (2xx), or failed mid-stream: nothing to replay
                        state.served(asked, session, key, first)
                        return
                    if at.kind == "dropped" and drops < cfg.drop_retries:
                        drops += 1
                        continue
                    break
                attempts.append(
                    {
                        "upstream": key[0],
                        "model": key[1],
                        "status": at.status,
                        "kind": at.kind,
                        **({"error": at.error} if at.error else {}),
                    }
                )
                if at.status:
                    last = at
                if at.kind == "capacity":
                    state.cool_model(key, degraded=at.status != 408 and at.status != 409)
                elif at.kind in ("upstream", "dropped", "unreachable"):
                    state.cool_upstream(up.name)
                    skip.add(up.name)
                else:  # request: refused as asked; another upstream may take it
                    skip.add(up.name)
            rec = {
                "asked": asked,
                "path": self.path,
                "attempts": attempts,
                "ms": int((time.time() - t0) * 1000),
                "sticky": stuck is not None,
            }
            if last is not None:
                log({**rec, "status": last.status, "served": None})
                self._send(last.status, last.body, last.ctype or "application/json")
            else:
                log({**rec, "status": 502, "served": None})
                self._json(502, _err("api_error", "no model upstream answered"))

        def _heads(self, up: Upstream, heads: dict[str, str]) -> dict[str, str]:
            h = {k: v for k, v in heads.items() if k.lower() not in up.drop_headers}
            for k in [k for k in h if k.lower() == "anthropic-beta"]:
                given = [b.strip() for b in h[k].split(",") if b.strip()]
                kept = [b for b in given if b not in up.drop_betas]
                if not kept:
                    del h[k]
                elif kept != given:
                    h[k] = ",".join(kept)
            h.update(up.headers)
            if up.auth == "bearer":
                h["authorization"] = f"Bearer {up.key}"
            else:
                h["x-api-key"] = up.key
            return h

        def attempt(
            self,
            up: Upstream,
            key: Key,
            heads: dict[str, str],
            data: bytes,
            asked: str,
            t0: float,
            attempts: list[dict[str, Any]],
        ) -> _Attempt | None:
            """One try on ``key``. None when an answer was sent on to the agent (it counts as
            served, even when it broke mid-stream); otherwise why not, nothing sent yet."""
            at = _Attempt()
            u = urlsplit(up.base_url)
            path = u.path.rstrip("/") + self.path
            if u.scheme == "http":
                conn: http.client.HTTPConnection = http.client.HTTPConnection(
                    u.hostname or "", u.port or 80, timeout=cfg.first_byte_s
                )
            else:
                conn = http.client.HTTPSConnection(
                    u.hostname or "", u.port or 443, timeout=cfg.first_byte_s, context=_CTX
                )
            try:
                conn.connect()
            except OSError as e:
                conn.close()
                at.kind, at.error = "unreachable", type(e).__name__
                return at
            try:
                if data:
                    heads = {**heads, "content-length": str(len(data))}
                conn.request(self.command, path, body=data or None, headers=heads)
                resp = conn.getresponse()
            except TimeoutError as e:
                conn.close()
                at.kind, at.error = "capacity", type(e).__name__  # no first byte in time
                return at
            except (OSError, http.client.HTTPException) as e:
                conn.close()
                at.kind, at.error = "dropped", type(e).__name__
                return at
            first_ms = int((time.time() - t0) * 1000)
            if not 200 <= resp.status < 300:
                try:
                    at.body = resp.read(200_000)
                except (OSError, http.client.HTTPException):
                    at.body = b""
                conn.close()
                at.status, at.ctype = resp.status, resp.getheader("content-type") or ""
                at.kind = classify(resp.status, at.body)
                at.error = error_type(at.body)
                return at
            usage, broke, gone = Usage(), "", ""

            def send(data: bytes) -> None:
                nonlocal gone
                if gone:
                    return
                try:
                    self.wfile.write(data)
                    self.wfile.flush()
                except OSError as e:  # the agent went away: no fault of the upstream
                    gone = type(e).__name__

            try:
                if conn.sock is not None:
                    conn.sock.settimeout(cfg.read_s)
                try:
                    self.send_response(resp.status)
                    for k, v in resp.getheaders():
                        if k.lower() not in HOP_OUT:
                            self.send_header(k, v)
                    self.send_header("transfer-encoding", "chunked")
                    self.send_header(UPSTREAM_HEADER, up.name)
                    self.end_headers()
                except OSError as e:
                    gone = type(e).__name__
                stream = "event-stream" in (resp.getheader("content-type") or "")
                whole = b""
                while not gone:
                    chunk = resp.read1(65536)
                    if not chunk:
                        if resp.length:  # closed before its content-length: a cut answer
                            raise http.client.IncompleteRead(b"", resp.length)
                        break
                    if stream:
                        usage.feed(chunk)
                    elif len(whole) < 4_000_000:
                        whole += chunk
                    send(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                if not stream:
                    usage.body(whole)
                send(b"0\r\n\r\n")
            except (OSError, http.client.HTTPException) as e:
                broke = type(e).__name__
            finally:
                conn.close()
            if broke or gone:
                self.close_connection = True
            if broke:  # the upstream failed mid-answer: the agent's retry goes elsewhere
                state.cool_model(key, degraded=False)
            log(
                {
                    "asked": asked,
                    "served": {"upstream": key[0], "model": key[1]},
                    "path": self.path,
                    "status": resp.status,
                    "first_byte_ms": first_ms,
                    "ms": int((time.time() - t0) * 1000),
                    "usage": usage.u,
                    "attempts": attempts,
                    **({"broke": broke} if broke else {}),
                    **({"agent_gone": gone} if gone else {}),
                }
            )
            return None

        def _send(self, status: int, data: bytes, ctype: str) -> None:
            try:
                self.send_response(status)
                self.send_header("content-type", ctype)
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except OSError:
                pass

        def _json(self, status: int, obj: dict[str, Any]) -> None:
            self._send(status, json.dumps(obj).encode(), "application/json")

    return Handler


def _err(kind: str, msg: str) -> dict[str, Any]:
    return {"type": "error", "error": {"type": kind, "message": msg}}


def serve(
    cfg: Config, *, port: int | None = None, token: str = "", out: Any = None
) -> tuple[ThreadingHTTPServer, State]:
    """A proxy server bound to 127.0.0.1 (not yet serving: call ``serve_forever``)."""
    state = State(cfg)
    log = Logger(cfg.usage_log, out)
    srv = ThreadingHTTPServer(
        (HOST, cfg.port if port is None else port), make_handler(cfg, state, log, token)
    )
    srv.daemon_threads = True
    return srv, state


def _watch_parent(ppid: int, srv: ThreadingHTTPServer) -> None:
    """Stop when the process that started the proxy is gone."""
    while os.getppid() == ppid:
        time.sleep(2.0)
    srv.shutdown()


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((HOST, 0))
        return int(s.getsockname()[1])


AGENT_ENV_DROP = ("ANTHROPIC_API_KEY", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX")
"""Removed from the agent's environment while the proxy serves it: a key of its own (sent to the
proxy instead of its local token) or a cloud route that would bypass the proxy."""
READY_S = 15.0


class ProxyProcess:
    """The proxy as a child of the miner: started on ``config``, checked to answer, restarted
    when it died, stopped with the miner. Its output (one JSON line per request) is appended to
    ``log_file``; ``pid_file`` lets a restarted miner (an update keeps the process ID) stop the
    proxy its earlier run left."""

    def __init__(
        self,
        config: Path,
        *,
        pid_file: Path,
        log_file: Path,
        say: Any = print,
        python: str = sys.executable,
    ) -> None:
        self.config, self.pid_file, self.log_file = Path(config), pid_file, log_file
        self.say, self.python = say, python
        self.proc: Any = None
        self.port = 0
        self.token = ""

    def start(self) -> str:
        """Start the proxy and wait until it answers; '' then, else why not."""
        try:
            cfg = load_config(self.config)
        except ConfigError as e:
            return str(e)
        self._stop_stale()
        self.port = cfg.port or free_port()
        if not self.token:
            self.token = "local-" + os.urandom(24).hex()
        # the proxy runs from the same code as the miner, wherever that is installed
        root = str(Path(__file__).resolve().parent.parent)
        path = os.pathsep.join(p for p in (root, os.environ.get("PYTHONPATH", "")) if p)
        env = {**os.environ, TOKEN_ENV: self.token, "PYTHONPATH": path}
        cmd = [self.python, "-m", "cadmind_einstein.model_proxy", "--config", str(self.config)]
        cmd += ["--port", str(self.port), "--parent-pid", str(os.getpid())]
        self.log_file.parent.mkdir(parents=True, exist_ok=True)
        with self.log_file.open("ab") as out:
            self.proc = subprocess.Popen(  # noqa: S603 -- this package's own module
                cmd, stdin=subprocess.DEVNULL, stdout=out, stderr=out, env=env
            )
        with contextlib.suppress(OSError):
            self.pid_file.write_text(str(self.proc.pid), encoding="utf-8")
        deadline = time.monotonic() + READY_S
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                return f"the model proxy exited {self.proc.returncode} (see {self.log_file})"
            if self.answers():
                names = ", ".join(u.name for u in cfg.upstreams)
                self.say(f"model proxy: listening on {HOST}:{self.port}; upstreams {names}")
                return ""
            time.sleep(0.1)
        self.stop()
        return f"the model proxy did not answer within {READY_S:g} s (see {self.log_file})"

    def answers(self) -> bool:
        """Whether this proxy (its own process ID) answers its health check."""
        try:
            conn = http.client.HTTPConnection(HOST, self.port, timeout=2.0)
            conn.request("GET", HEALTH_PATH)
            got = json.loads(conn.getresponse().read())
            conn.close()
        except (OSError, http.client.HTTPException, ValueError):
            return False
        return isinstance(got, dict) and got.get("pid") == getattr(self.proc, "pid", None)

    def ensure(self) -> str:
        """Restart the proxy when it is no longer running ('' when it runs)."""
        if self.proc is not None and self.proc.poll() is None:
            return ""
        self.say("model proxy: not running; starting it again")
        return self.start()

    def env(self) -> dict[str, str]:
        """What the agent's environment gets: the proxy as its API, the local token as its key."""
        return {
            "ANTHROPIC_BASE_URL": f"http://{HOST}:{self.port}",
            "ANTHROPIC_AUTH_TOKEN": self.token,
        }

    def stop(self) -> None:
        proc, self.proc = self.proc, None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(5)
        with contextlib.suppress(OSError):
            self.pid_file.unlink()

    def _stop_stale(self) -> None:
        """Stop the proxy an earlier run of this miner left (it is ours: the pid file names it
        and its command line is this module's)."""
        try:
            pid = int(self.pid_file.read_text(encoding="utf-8").strip())
            cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
        except (OSError, ValueError):
            return
        if b"cadmind_einstein.model_proxy" not in cmdline or pid == os.getpid():
            return
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGTERM)
            for _ in range(50):
                os.kill(pid, 0)
                time.sleep(0.1)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m cadmind_einstein.model_proxy",
        description="A local Anthropic Messages proxy with failover across model upstreams",
    )
    ap.add_argument("--config", type=Path, required=True, help="the proxy's TOML config")
    ap.add_argument("--port", type=int, default=None, help="overrides the config's port")
    ap.add_argument("--check", action="store_true", help="check the config and its keys, then exit")
    ap.add_argument("--parent-pid", type=int, default=0, help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    try:
        cfg = load_config(a.config)
    except ConfigError as e:
        print(f"model proxy: {e}", file=sys.stderr)  # noqa: T201 -- a CLI
        return 2
    plan = [{"upstream": u.name, "base_url": u.base_url, "models": u.models} for u in cfg.upstreams]
    if a.check:
        print(json.dumps({"ok": True, "upstreams": plan}, indent=1))  # noqa: T201 -- a CLI
        return 0
    try:
        srv, _ = serve(cfg, port=a.port, token=os.environ.get(TOKEN_ENV, ""))
    except OSError as e:
        say = f"model proxy: cannot listen on {HOST}:{a.port or cfg.port}: {e}"
        print(say, file=sys.stderr)  # noqa: T201 -- a CLI
        return 2
    Logger("")({"event": "start", "listen": f"{HOST}:{srv.server_address[1]}", "upstreams": plan})
    if a.parent_pid:
        threading.Thread(target=_watch_parent, args=(a.parent_pid, srv), daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
