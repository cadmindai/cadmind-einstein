"""The einstein validator's HTTP face (DESIGN.md). Stdlib ``http.server``.

Miners (``btauth/1``, signed by the miner's hotkey and addressed to the validator's; registered on
the metagraph):

- ``POST /v1/miners/agent_key {contact?}`` -- ``{key_id}``: the id of the miner's own agent key,
  as the platform has it for the hotkey (the miner made it there and holds its secret; 409 with
  ``code: miner_not_linked`` and the platform's instruction when the platform has none); under
  manual approval (the default) a hotkey the operator has not approved gets ``202
  {"pending": true, "message", "retry_after_s", "waitlist"}`` instead (its ask recorded, with
  ``contact``, an optional note for the operator; ``waitlist``: its place in line, ``{position,
  of}``, or ``{position: null, duplicate_of}`` when its coldkey already holds the one place it
  may: :meth:`.desk.Desk._waitlist`), and a refused or revoked one 403 with the operator's reason;
- ``POST /v1/jobs/work {ack?}`` -- the miner's assignment, if any (poll every few seconds: it is
  also how the validator knows the miner is alive), and ``cancelled``: the id of its last job when
  the client cancelled it (stop working on it; said until the miner accepts another job), and its
  ``lane`` (production or improvement), ``rating`` and the ``threshold`` between the lanes. An
  improvement job (served to a free miner of the improvement lane once the lanes are open) adds
  ``improvement: true``, ``base`` (a read-only copy of the delivered version it improves),
  ``level`` and ``notes`` (what the judge said of that version). ``verdicts`` (only when there are
  any): the validator's verdicts on its submitted attempts it has not acknowledged, oldest first,
  at most 10, each ``{id, job, kind, state, verdict, passed, points, rating_points, stage,
  assigned_ms, submitted_ms, why?, void?}`` (``why``: a failure's reason, the receipt's words);
  told on every poll until the miner echoes their ``id`` in ``ack`` (a list; a bare job id acks
  that job's verdict), and again when a verdict changes (:meth:`.desk.Desk.work`);
- ``POST /v1/jobs/verdict {job}`` -- the miner's own last attempt at the job, in the same shape
  (``state`` assigned, working, judging, passed, failed or void); 404 when it has none, or the job
  is another miner's or unknown;
- ``POST /v1/jobs/accept {job}``, ``POST /v1/jobs/submit {job, workspace, digest, summary?,
  setup?, host_refused?}`` (``{job, state: "judging"}``: the hand-over starts the validator's
  judging, not the delivery; the verdict comes on ``work`` and ``verdict``;
  410 for a job its client cancelled; ``summary``: the builder's words on what blocks delivery;
  ``host_refused`` (``{code, why}`` or its why): the builder stopped because the platform refused
  its Watt runs' results, which the validator's own guard run then reproduces);
- ``POST /v1/jobs/reject {job, category?, message?}`` -- the job handed back; on an improvement
  job, only before it is accepted (409 ``improvement_accepted`` after), the device is rejected
  for good for this hotkey, nothing is counted and the miner is free;
- ``POST /v1/miners/admission`` -- its entry test, a job assigned to it alone (with the lanes
  open: ``{"admitted": true, "retired": true, "lane", "rating"}``, no test);
- ``POST /v1/practice`` and ``GET /v1/practice`` -- 410 ``practice_retired``: improvement jobs
  replace practice;
- ``POST /v1/miners/receipt`` -- its jobs, their points, its weight (the sum of its points over 7
  days) and average (points per job over 7 days), and its recent attempts that did not pass with
  why (``failures``: a gate failure says what the gate found);
- ``POST /v1/miners/stats`` -- everything that affects its weight (:mod:`.stats`): standing and
  share, counters over 24 hours, 7 days and its lifetime (and its coldkey's), its last 100 jobs
  with what decided their points, the client's signals and the validators' votes with their
  evidence, and the weight rule.

The platform and the operator (Bearer): ``GET /v1/capacity`` (active and free admitted miners, the
median job time: the platform's single queue computes positions and ETAs), ``POST /v1/cancel {job}``
(a claimed job: not charged), ``POST /v1/signals {job, kind, stars?, quality?}`` (the client's
download, stars, change request or refund; a ``trust`` is ignored; ``kind: forget`` when the client
deleted the job: its calibration archive goes; ``kind: exclude`` with ``release`` and ``reason``
when the job ran on a release withdrawn for a fault: every outcome of it is void; on an
improvement try, ``job`` its try id, also the answer to its offer: ``accepted``, ``try_again``,
``not_interested`` or ``withdrawn``),
``GET /v1/jobs/{job}`` (the whole job; a miner reads its own attempt with ``verdict`` above),
``GET /v1/scores``, ``POST /v1/weights/close`` (the hour's report now: dry runs), ``GET
/v1/chain`` (our stake share, kappa, the weights path), ``GET /v1/stats/miners?hotkeys=a,b`` (the
stats of up to 20 hotkeys: the platform's miner dashboard; each with ``key_request``, its own
request's state and place on the
waitlist, never its note). Onboarding (the operator; ``cadmind-einstein-operator``): ``GET
/v1/operator/key_requests?state=pending|approved|refused|revoked|all``, ``POST /v1/operator/approve
{hotkey}``, ``POST /v1/operator/refuse {hotkey, reason}`` and ``POST /v1/operator/revoke {hotkey,
reason}`` (no longer keyed, its open job workspaces frozen, the admission dropped, its job sent to
another miner unscored); ``POST /v1/operator/unblock {hotkey, reason, readmit?}`` (a wrong disable
lifted: the block ends, the last strike is taken back, the abuse counts so far are marked acted on;
``readmit: true`` gives back the admission of a hotkey that had passed its entry test; it is not
keyed again: the miner asks as usual); ``POST /v1/operator/admit {hotkey, reason}`` (an approved,
keyed hotkey admitted without another entry test, its entry-test failures taken back: a test the
subnet's own fault failed); ``GET /v1/operator/launch_equal`` and ``POST
/v1/operator/launch_equal {on}`` (the launch rule, on or off at runtime; 409 while the lanes are
open); ``GET /v1/operator/lanes_open`` and ``POST /v1/operator/lanes_open {on}`` (the lanes, open
or closed at runtime: ``{lanes_open, was, launch_equal}``; opening them turns the launch rule
off and, the first time, starts the weight ramp); ``GET /v1/operator/weight_ramp`` and ``POST
/v1/operator/weight_ramp {days?, end?, restart?}`` (the weight ramp: its length, start, end, frozen
launch cohort and ``p``; ``days`` sets the length, ``end`` ends it, ``restart`` -- 409 while the
lanes are open -- forgets it so the next opening starts a new one); ``POST
/v1/operator/release {job, reason}`` (a client job taken back from the miner working it, nobody
scored); ``POST /v1/operator/void {job, reason, kind?}`` (every rejection -- or with ``kind`` copy
verdict, or gate failure the platform caused -- of a job counts for nothing: out of the records,
weights and failure counts); ``POST /v1/operator/clear {hotkeys, reason,
before_ms?, kinds?}`` (miners' failures the network caused: their client-lane gate failures,
timeouts and rejections -- ``kinds``; a copy verdict only by name -- ended before ``before_ms``
made void, their failure counters zeroed and their abuse marks forgotten; passes, improvement
tries and ``assigned`` untouched: ``Desk.clear``); ``POST /v1/operator/override {job, reason,
deliver?, charge?, force?}`` (the gate override of one failed job, docs/GATE-OVERRIDE.md: its
builder's last version verified on today's Watt -- with ``force``, past its design's errors --
judged, recorded as a pass worth the judge's value and, with ``deliver`` (never a forced one),
handed to its client at the price ``charge``: ``Desk.override``); ``POST /v1/operator/rejudge
{job, reason}`` (a delivered job judged again, its vote made on wrong inputs, docs/REJUDGE.md: the
platform forgets its review bundle, the review is taken again and the new vote replaces the old:
``Desk.rejudge``). Jobs are not
posted here: the validator CLAIMS them from the platform's queue when it has a free admitted miner
(``platform.claim``).

Public (no auth): ``GET /v1/reports`` (every hourly report's name and SHA-256, and the block its
hash was committed at), ``GET /v1/reports/hour-N.json`` (the report's exact bytes), for
``cadmind-recompute``, and ``GET /v1/stats/network`` (the leaderboard by hotkey).

**Exposure.** The server refuses before it reads a body: a missing, negative, non-numeric,
duplicated or oversized ``Content-Length`` (and any ``Transfer-Encoding``), an unsigned request on
a signed route, a request from an unregistered hotkey, and a Bearer route without the token. It
reads at most ``MAX_BODY`` bytes, gives a connection ``timeout_s`` per read and ``deadline_s`` per
request, and holds at most ``max_connections`` connections (``max_per_ip`` from one address); past
either it answers 503 and closes. ``/v1/miners/agent_key`` (a call to the platform each time)
is rate-limited per hotkey and per address. In production a reverse proxy (nginx) stands in front
anyway, with TLS, ``client_max_body_size``, ``client_body_timeout``/``client_header_timeout``,
``limit_conn`` and ``limit_req``; it is named in ``trusted_proxies`` so its ``X-Real-IP`` is the
address the per-address limits count (and the proxy itself is not capped per address).

**Signed answers.** Every answer on a miner's (signed) route is signed by the validator's hotkey:
``X-Einstein-Validator`` (its ss58) and ``X-Einstein-Signature`` over :func:`response_payload` --
the status, the request's method, path and ``btauth/1`` nonce, the miner's hotkey and the SHA-256
of the answer's exact bytes. The miner checks it with :func:`verify_response` against the
validator hotkey it already addresses its requests to, so an answer that was forged, altered,
replayed from another request or sent to another miner is refused, TLS or not. (A refusal
answered before the request's signature was checked is signed too: it carries the nonce the
request named.)
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import inspect
import json
import re
import socket
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

from .desk import Desk, DeskError, not_registered_message
from .scoring import public_row, report_order

MAX_BODY = 4 * 1024 * 1024
REPORT = re.compile(r"^hour-(\d{1,12})(?:-\d{1,6})?\.(json|sha256)$")
SIGNED = ("/v1/miners/", "/v1/jobs/", "/v1/practice")
"""routes a miner signs (``btauth/1``)"""
BEARER = (
    "/v1/cancel",
    "/v1/signals",
    "/v1/weights/close",
    "/v1/operator/approve",
    "/v1/operator/refuse",
    "/v1/operator/revoke",
    "/v1/operator/unblock",
    "/v1/operator/admit",
    "/v1/operator/launch_equal",
    "/v1/operator/lanes_open",
    "/v1/operator/weight_ramp",
    "/v1/operator/release",
    "/v1/operator/void",
    "/v1/operator/clear",
    "/v1/operator/override",
    "/v1/operator/rejudge",
)
"""POST routes for the platform and the operator"""
PRACTICE_RETIRED = {
    "error": "practice is retired: improvement jobs replace it",
    "code": "practice_retired",
}
"""what the practice routes answer (410)"""
MAX_STATS_HOTKEYS = 20
MAX_ACK = 100
"""verdict ids read from one ``work`` poll's ``ack``"""
SIGNATURE_HEADERS = ("X-Bittensor-Hotkey", "X-Bittensor-Nonce", "X-Bittensor-Signature")
TIMEOUT_S = 20.0
"""one read or write on a connection (a request line, a header line, a body chunk)"""
DEADLINE_S = 60.0
"""one whole request, from its first byte to its answer"""
MAX_CONNECTIONS = 64
MAX_PER_IP = 16
AGENT_KEY_PER_HOTKEY = (6, 3600.0)
"""agent key requests per hotkey per hour"""
AGENT_KEY_PER_IP = (60, 3600.0)
"""agent key requests per client address per hour"""
RESPONSE_PROTOCOL = "cadmind-einstein-response/1"
HEADER_VALIDATOR = "X-Einstein-Validator"
HEADER_RESPONSE_SIGNATURE = "X-Einstein-Signature"
_BUSY_BODY = b'{"error": "busy, retry"}'
_BUSY = (
    b"HTTP/1.1 503 Service Unavailable\r\nContent-Type: application/json\r\n"
    + f"Content-Length: {len(_BUSY_BODY)}\r\n".encode()
    + b"Retry-After: 5\r\nConnection: close\r\n\r\n"
    + _BUSY_BODY
)


def _host_refused_of(value: Any) -> str:
    """A submit's ``host_refused``: ``{code, why}`` (a Watt run answer's) or its why; ''
    when absent."""
    if isinstance(value, dict):
        value = value.get("why") or ("the platform refused the run's result" if value else "")
    elif value is True:
        value = "the platform refused the run's result"
    elif not isinstance(value, str):
        value = ""
    return " ".join(value.split())[:500]


def response_payload(
    *, status: int, method: str, path: str, nonce: str, hotkey: str, validator: str, body: bytes
) -> bytes:
    """The exact bytes a validator signs for one answer (newline-joined UTF-8)."""
    return "\n".join(
        (
            RESPONSE_PROTOCOL,
            str(int(status)),
            method.upper(),
            path,
            str(nonce),
            hotkey,
            validator,
            hashlib.sha256(body).hexdigest(),
        )
    ).encode()


def verify_response(
    headers: Mapping[str, str],
    body: bytes,
    *,
    status: int,
    method: str,
    path: str,
    nonce: str,
    hotkey: str,
    validator: str,
) -> bool:
    """True when the answer is signed by ``validator`` for this request (its nonce) of ``hotkey``
    and these exact bytes."""
    low = {k.lower(): v for k, v in headers.items()}
    if low.get(HEADER_VALIDATOR.lower()) != validator:
        return False
    try:
        sig = bytes.fromhex(
            str(low.get(HEADER_RESPONSE_SIGNATURE.lower()) or "").removeprefix("0x")
        )
        from bittensor.sp_core import Keypair  # noqa: PLC0415

        payload = response_payload(
            status=status,
            method=method,
            path=path,
            nonce=nonce,
            hotkey=hotkey,
            validator=validator,
            body=body,
        )
        return bool(sig) and bool(Keypair(ss58_address=validator).verify(payload, sig))
    except Exception:  # noqa: BLE001 -- anything malformed is not a valid signature
        return False


class RateLimit:
    """At most ``count`` events per ``per_s`` seconds per key (a sliding window)."""

    def __init__(
        self, count: int, per_s: float, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.count, self.per_s, self.clock = int(count), float(per_s), clock
        self._seen: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = self.clock()
        with self._lock:
            q = self._seen.setdefault(key, deque())
            while q and now - q[0] >= self.per_s:
                q.popleft()
            if len(q) >= self.count:
                return False
            q.append(now)
            if len(self._seen) > 10_000:  # forget the keys whose window has passed
                for k in [k for k, v in self._seen.items() if not v or now - v[-1] >= self.per_s]:
                    del self._seen[k]
            return True


class Server(ThreadingHTTPServer):
    """``ThreadingHTTPServer`` with a bound on connections (in all, and per client address) and a
    watchdog that cuts a request past its deadline (a client trickling its headers or its body)."""

    daemon_threads = True
    block_on_close = False

    def __init__(
        self,
        addr: tuple[str, int],
        handler: type[BaseHTTPRequestHandler],
        *,
        max_connections: int = MAX_CONNECTIONS,
        max_per_ip: int = MAX_PER_IP,
        trusted_proxies: Iterable[str] = (),
    ) -> None:
        # Set before binding: a failed bind (the port is taken) calls `server_close`, which reads
        # `_closed`, and must surface the real OSError, not an AttributeError.
        self.max_connections, self.max_per_ip = max_connections, max_per_ip
        self.trusted_proxies = frozenset(trusted_proxies)
        self._conn_lock = threading.Lock()
        self._open = 0
        self._per_ip: dict[str, int] = {}
        self._deadline: dict[socket.socket, float] = {}
        self.refused = 0
        """connections answered 503 because a cap was reached"""
        self._closed = threading.Event()
        super().__init__(addr, handler)
        threading.Thread(target=self._watch, name="einstein-watchdog", daemon=True).start()

    def process_request(self, request: Any, client_address: Any) -> None:
        ip = str(client_address[0])
        with self._conn_lock:
            full = self._open >= self.max_connections or (
                ip not in self.trusted_proxies and self._per_ip.get(ip, 0) >= self.max_per_ip
            )
            if not full:
                self._open += 1
                self._per_ip[ip] = self._per_ip.get(ip, 0) + 1
            else:
                self.refused += 1
        if full:
            with contextlib.suppress(OSError):
                request.settimeout(1.0)
                request.sendall(_BUSY)
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._leave(ip, request)
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._leave(str(client_address[0]), request)

    def _leave(self, ip: str, request: Any) -> None:
        with self._conn_lock:
            self._open -= 1
            left = self._per_ip.get(ip, 1) - 1
            if left > 0:
                self._per_ip[ip] = left
            else:
                self._per_ip.pop(ip, None)
            self._deadline.pop(request, None)

    def open_connections(self) -> int:
        with self._conn_lock:
            return self._open

    def arm(self, conn: socket.socket, seconds: float) -> None:
        with self._conn_lock:
            self._deadline[conn] = time.monotonic() + seconds

    def disarm(self, conn: socket.socket) -> None:
        with self._conn_lock:
            self._deadline.pop(conn, None)

    def server_close(self) -> None:
        self._closed.set()
        super().server_close()

    def _watch(self) -> None:
        while not self._closed.wait(0.5):
            now = time.monotonic()
            with self._conn_lock:
                late = [c for c, t in self._deadline.items() if t <= now]
                for c in late:
                    del self._deadline[c]
            for c in late:
                with contextlib.suppress(OSError):
                    c.shutdown(socket.SHUT_RDWR)


def report_index(
    reports_dir: Path, commits: Mapping[str, Any] | None = None
) -> list[dict[str, Any]]:
    """The published reports, oldest first: name, SHA-256 and (when committed) the block."""
    out: list[dict[str, Any]] = []
    if not reports_dir.is_dir():
        return out
    for p in sorted(reports_dir.glob("hour-*.sha256"), key=report_order):
        sha = p.read_text(encoding="utf-8").split()[0]
        row: dict[str, Any] = {"report": f"{p.stem}.json", "sha256": sha}
        if commits and sha in commits:
            row["committed_block"] = commits[sha].get("block")
        out.append(row)
    return out


SR25519 = 1
"""``btauth/1``'s crypto-type code for sr25519: every Bittensor hotkey signs with it"""


def _sr25519_only(verify: Callable[..., Any]) -> Callable[..., Any]:
    """``verify`` trusting sr25519 senders, as every Bittensor hotkey is. bittensor 11.3.2 dropped
    ``verify``'s implicit sr25519 trust: without ``expected_crypto_type`` (or a configured
    registry) it refuses every request. An older ``verify`` takes no such argument and trusts
    sr25519 already, so it is passed only where the signature has it."""
    try:
        takes = "expected_crypto_type" in inspect.signature(verify).parameters
    except (TypeError, ValueError):
        takes = False
    if not takes:
        return verify

    def checked(*args: Any, **kwargs: Any) -> Any:
        kwargs.setdefault("expected_crypto_type", SR25519)
        return verify(*args, **kwargs)

    return checked


def _refusal(e: DeskError) -> dict[str, str]:
    """A refusal's body: its words, and its ``code`` when it has one."""
    return {"error": str(e), "code": e.code} if e.code else {"error": str(e)}


def serve(
    desk: Desk,
    host: str,
    port: int,
    *,
    token: str,
    validator_hotkey: str,
    verify: Callable[..., Any],
    close_hour: Callable[[], Mapping[str, Any] | None],
    reports_dir: Path | None = None,
    chain_info: Callable[[], Mapping[str, Any]] | None = None,
    timeout_s: float = TIMEOUT_S,
    deadline_s: float = DEADLINE_S,
    max_connections: int = MAX_CONNECTIONS,
    max_per_ip: int = MAX_PER_IP,
    trusted_proxies: Iterable[str] = (),
    agent_key_per_hotkey: tuple[int, float] = AGENT_KEY_PER_HOTKEY,
    agent_key_per_ip: tuple[int, float] = AGENT_KEY_PER_IP,
    clock: Callable[[], float] = time.monotonic,
    signer: Any = None,
    stats: Any = None,
) -> Server:
    """``signer``: the validator's hotkey (a wallet or a keypair), which signs every answer on a
    miner's route; without one, answers are unsigned (tests, a local stack)."""
    proxies = frozenset(trusted_proxies)
    verify = _sr25519_only(verify)
    sign_with: Any = None
    if signer is not None:
        from bittensor.signing import resolve_signer  # noqa: PLC0415

        sign_with = resolve_signer(signer, role="hotkey")
        if str(sign_with.ss58_address) != validator_hotkey:
            raise ValueError("the signer is not the validator's hotkey")
    key_by_hotkey = RateLimit(*agent_key_per_hotkey, clock=clock)
    key_by_ip = RateLimit(*agent_key_per_ip, clock=clock)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = timeout_s
        server: Server

        def log_message(self, _fmt: str, *_a: object) -> None:
            return None

        def handle_one_request(self) -> None:
            self.server.arm(self.connection, deadline_s)
            try:
                super().handle_one_request()
            finally:
                self.server.disarm(self.connection)

        def _send(self, code: int, body: Mapping[str, Any], *, close: bool = False) -> None:
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            nonce = str(self.headers.get("X-Bittensor-Nonce") or "").strip()
            if sign_with is not None and self.path.startswith(SIGNED) and nonce:
                payload = response_payload(
                    status=code,
                    method=self.command,
                    path=self.path,
                    nonce=nonce[:40],
                    hotkey=str(self.headers.get("X-Bittensor-Hotkey") or "").strip()[:100],
                    validator=validator_hotkey,
                    body=data,
                )
                self.send_header(HEADER_VALIDATOR, validator_hotkey)
                self.send_header(
                    HEADER_RESPONSE_SIGNATURE, "0x" + bytes(sign_with.sign(payload)).hex()
                )
            if close:
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            self.wfile.write(data)

        def _refuse(self, code: int, error: str) -> None:
            """Refused before the body is read: the connection closes (its unread body must not be
            taken for the next request)."""
            self._send(code, {"error": error}, close=True)

        def _client_ip(self) -> str:
            peer = str(self.client_address[0])
            if peer in proxies:
                real = (self.headers.get("X-Real-IP") or "").strip()
                if real:
                    return real[:64]
                fwd = (self.headers.get("X-Forwarded-For") or "").split(",")[-1].strip()
                if fwd:
                    return fwd[:64]
            return peer

        def _length(self) -> int | None:
            """The body's length, or None after a refusal: one decimal ``Content-Length`` within
            ``MAX_BODY``, no ``Transfer-Encoding``."""
            if self.headers.get("Transfer-Encoding") is not None:
                self._refuse(400, "Transfer-Encoding is not accepted: send a Content-Length")
                return None
            values = self.headers.get_all("Content-Length") or []
            if not values:
                self._refuse(411, "Content-Length required")
                return None
            text = {v.strip() for v in values}
            if len(text) != 1:
                self._refuse(400, "one Content-Length")
                return None
            raw = text.pop()
            if not raw.isascii() or not raw.isdigit() or len(raw) > 12:
                self._refuse(400, "Content-Length is a non-negative integer")
                return None
            n = int(raw)
            if n > MAX_BODY:
                self._refuse(413, "body too large")
                return None
            return n

        def _body(self, n: int) -> bytes | None:
            """Exactly ``n`` bytes (n <= MAX_BODY), read in chunks; a short body is refused."""
            parts: list[bytes] = []
            left = min(n, MAX_BODY)
            while left > 0:
                chunk = self.rfile.read(min(left, 65_536))
                if not chunk:
                    self._refuse(400, "body shorter than its Content-Length")
                    return None
                parts.append(chunk)
                left -= len(chunk)
            return b"".join(parts)

        def _bearer(self) -> bool:
            if hmac.compare_digest(
                (self.headers.get("Authorization") or "").encode(), f"Bearer {token}".encode()
            ):
                return True
            self._send(401, {"error": "token required"})
            return False

        def _public(self) -> bool:
            """The published reports and the leaderboard: anyone may read them."""
            if self.path == "/v1/stats/network":
                if stats is None:
                    self._send(404, {"error": "no stats here"})
                else:
                    self._send(200, stats.network())
                return True
            if reports_dir is None or not self.path.startswith("/v1/reports"):
                return False
            if self.path.rstrip("/") == "/v1/reports":
                commits = desk.store.items("commit") if desk.store is not None else {}
                self._send(200, {"reports": report_index(reports_dir, commits)})
                return True
            m = REPORT.match(self.path[len("/v1/reports/") :])
            path = reports_dir / self.path[len("/v1/reports/") :] if m else None
            if path is None or not path.is_file():
                self._send(404, {"error": "no such report"})
                return True
            data = path.read_bytes()
            self.send_response(200)
            self.send_header(
                "Content-Type", "application/json" if m and m.group(2) == "json" else "text/plain"
            )
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return True

        def do_GET(self) -> None:
            if self._public():
                return
            if self.path == "/v1/practice":
                self._send(410, PRACTICE_RETIRED)
                return
            if not self._bearer():
                return
            try:
                if self.path == "/v1/chain" and chain_info is not None:
                    self._send(200, dict(chain_info()))
                elif self.path.startswith("/v1/operator/key_requests"):
                    _, _, query = self.path.partition("?")
                    state = dict(parse_qsl(query)).get("state", "pending")
                    self._send(
                        200,
                        {"key_approval": desk.key_approval, "requests": desk.key_requests(state)},
                    )
                elif self.path == "/v1/operator/launch_equal":
                    self._send(200, {"launch_equal": desk.launch_equal})
                elif self.path == "/v1/operator/lanes_open":
                    self._send(
                        200, {"lanes_open": desk.lanes_open, "launch_equal": desk.launch_equal}
                    )
                elif self.path == "/v1/operator/weight_ramp":
                    self._send(200, desk.weight_ramp())
                elif self.path == "/v1/capacity":
                    self._send(200, desk.capacity())
                elif self.path.startswith("/v1/jobs/"):
                    self._send(200, desk.status(self.path.split("/", 3)[3]))
                elif self.path.startswith("/v1/stats/miners") and stats is not None:
                    _, _, query = self.path.partition("?")
                    params = dict(parse_qsl(query))
                    hotkeys = [h.strip() for h in params.get("hotkeys", "").split(",") if h.strip()]
                    if not hotkeys or len(hotkeys) > MAX_STATS_HOTKEYS:
                        self._send(
                            400, {"error": f"hotkeys is 1 to {MAX_STATS_HOTKEYS} comma-separated"}
                        )
                    else:
                        self._send(200, stats.docs(hotkeys))
                elif self.path == "/v1/scores":
                    jobs, weight, average = desk.ledger.snapshot(desk.now_ms())
                    self._send(
                        200,
                        {
                            "weight": weight,
                            "average": average,
                            "rating": desk.ledger.ratings(desk.now_ms()),
                            "lanes_open": desk.lanes_open,
                            "jobs": [public_row(o) for o in jobs[-200:]],
                            "miners": [asdict(m) for m in desk.miners.values()],
                            "rejections": desk.telemetry(),
                        },
                    )
                else:
                    self._send(404, {"error": "no such route"})
            except DeskError as e:
                self._send(e.status, _refusal(e))

        def _gate(self, signed: bool) -> bool:
            """Everything decided from the request line and the headers, before a byte of the body
            is read: the route, the caller's credentials (present, and for a miner a registered
            hotkey), the agent key's per-address rate."""
            if signed:
                if any(not self.headers.get(h) for h in SIGNATURE_HEADERS):
                    self._refuse(401, "btauth/1 signature required")
                    return False
                hk = str(self.headers.get("X-Bittensor-Hotkey") or "").strip()
                if hk not in set(desk.registered()):
                    self._refuse(403, not_registered_message(desk.sync_s))
                    return False
                if self.path == "/v1/miners/agent_key" and not key_by_ip.allow(self._client_ip()):
                    self._refuse(429, "too many agent key requests from this address")
                    return False
                return True
            if self.path not in BEARER:
                self._refuse(404, "no such route")
                return False
            if not hmac.compare_digest(
                (self.headers.get("Authorization") or "").encode(), f"Bearer {token}".encode()
            ):
                self._refuse(401, "token required")
                return False
            return True

        def do_POST(self) -> None:
            signed = self.path.startswith(SIGNED)
            if not self._gate(signed):
                return
            n = self._length()
            if n is None:
                return
            raw = self._body(n)
            if raw is None:
                return
            try:
                body = json.loads(raw or b"{}")
            except ValueError:
                self._send(400, {"error": "body is not JSON"})
                return
            if not isinstance(body, dict):
                self._send(400, {"error": "body is a JSON object"})
                return
            try:
                if signed:
                    try:
                        caller = verify(
                            dict(self.headers.items()),
                            raw,
                            method="POST",
                            path=self.path,
                            self_hotkey_ss58=validator_hotkey,
                        )
                    except Exception:  # noqa: BLE001 -- one refusal for every auth failure, echoing nothing
                        self._send(401, {"error": "btauth/1 signature required"})
                        return
                    hk = str(caller.hotkey_ss58)
                    if self.path == "/v1/miners/agent_key":
                        # ``x25519_public``, which miners before 0.6.0 send, is ignored
                        if not key_by_hotkey.allow(hk):
                            self._send(429, {"error": "too many agent key requests: retry later"})
                            return
                        got = desk.agent_key(
                            hk,
                            ip=self._client_ip(),
                            note=str(body.get("contact") or body.get("note") or ""),
                        )
                        # pending the operator's approval: recorded, not looked up yet
                        self._send(202 if got.get("pending") else 200, got)
                    elif self.path == "/v1/jobs/work":
                        ack = body.get("ack")
                        acks = ack[:MAX_ACK] if isinstance(ack, list) else []
                        self._send(200, desk.work(hk, [x for x in acks if isinstance(x, str)]))
                    elif self.path == "/v1/jobs/accept":
                        self._send(200, desk.accept(hk, str(body.get("job") or "")))
                    elif self.path == "/v1/jobs/submit":
                        self._send(
                            200,
                            desk.submit(
                                hk,
                                str(body.get("job") or ""),
                                str(body.get("workspace") or ""),
                                str(body.get("digest") or ""),
                                str(body.get("summary") or ""),
                                str(body.get("setup") or ""),
                                _host_refused_of(body.get("host_refused")),
                            ),
                        )
                    elif self.path == "/v1/jobs/verdict":
                        self._send(200, desk.mine(hk, str(body.get("job") or "")))
                    elif self.path == "/v1/jobs/reject":
                        self._send(
                            200,
                            desk.reject(
                                hk,
                                str(body.get("job") or ""),
                                str(body.get("category") or ""),
                                str(body.get("message") or ""),
                            ),
                        )
                    elif self.path == "/v1/miners/admission":
                        self._send(200, desk.admission(hk))
                    elif self.path == "/v1/practice":
                        self._send(410, PRACTICE_RETIRED)
                    elif self.path == "/v1/miners/stats":
                        if stats is None:
                            self._send(404, {"error": "no stats here"})
                        else:
                            self._send(
                                200, {**stats.docs([hk])["miners"][hk], "formula": stats.formula()}
                            )
                    elif self.path == "/v1/miners/receipt":
                        jobs, weight, average = desk.ledger.snapshot(desk.now_ms())
                        mine = [public_row(o) for o in jobs if o.hotkey == hk][-100:]
                        self._send(
                            200,
                            {
                                "hotkey": hk,
                                "weight": weight.get(hk, 0.0),
                                "average": average.get(hk, 0.0),
                                "rating": desk.ledger.ratings(desk.now_ms()).get(hk, 0.0),
                                "jobs": mine,
                                # its recent attempts that did not pass, and why
                                "failures": desk.failures(hk),
                            },
                        )
                    else:
                        self._send(404, {"error": "no such route"})
                    return
                if self.path == "/v1/cancel":
                    self._send(200, desk.cancel(str(body.get("job") or "")))
                elif self.path == "/v1/signals":
                    self._send(200, desk.signal(str(body.get("job") or ""), body))
                elif self.path == "/v1/weights/close":
                    self._send(200, dict(close_hour() or {"closed": False}))
                elif self.path == "/v1/operator/approve":
                    self._send(200, desk.approve(str(body.get("hotkey") or "")))
                elif self.path == "/v1/operator/refuse":
                    hk = str(body.get("hotkey") or "")
                    self._send(200, desk.refuse(hk, str(body.get("reason") or "")))
                elif self.path == "/v1/operator/launch_equal":
                    on = body.get("on")
                    if not isinstance(on, bool):
                        self._send(400, {"error": "on is true or false"})
                    else:
                        self._send(200, desk.set_launch_equal(on))
                elif self.path == "/v1/operator/lanes_open":
                    on = body.get("on")
                    if not isinstance(on, bool):
                        self._send(400, {"error": "on is true or false"})
                    else:
                        self._send(200, desk.set_lanes_open(on))
                elif self.path == "/v1/operator/weight_ramp":
                    days, end, restart = body.get("days"), body.get("end"), body.get("restart")
                    if days is not None and (
                        isinstance(days, bool) or not isinstance(days, (int, float))
                    ):
                        self._send(400, {"error": "days is a number from 0 to 365"})
                    elif not all(x is None or isinstance(x, bool) for x in (end, restart)):
                        self._send(400, {"error": "end and restart are true or false"})
                    else:
                        self._send(
                            200,
                            desk.set_weight_ramp(
                                days=None if days is None else float(days),
                                end=end is True,
                                restart=restart is True,
                            ),
                        )
                elif self.path == "/v1/operator/revoke":
                    hk = str(body.get("hotkey") or "")
                    self._send(200, desk.revoke(hk, str(body.get("reason") or "")))
                elif self.path == "/v1/operator/release":
                    self._send(
                        200, desk.release(str(body.get("job") or ""), str(body.get("reason") or ""))
                    )
                elif self.path == "/v1/operator/void":
                    self._send(
                        200,
                        desk.void(
                            str(body.get("job") or ""),
                            str(body.get("reason") or ""),
                            str(body.get("kind") or "reject"),
                        ),
                    )
                elif self.path == "/v1/operator/override":
                    deliver, charge = body.get("deliver", False), body.get("charge", "none")
                    force = body.get("force", False)
                    if (
                        not isinstance(deliver, bool)
                        or not isinstance(charge, str)
                        or not isinstance(force, bool)
                    ):
                        raise DeskError(
                            "deliver and force are true or false; charge is none or meter"
                        )
                    self._send(
                        200,
                        desk.override(
                            str(body.get("job") or ""),
                            str(body.get("reason") or ""),
                            deliver=deliver,
                            charge=charge,
                            force=force,
                        ),
                    )
                elif self.path == "/v1/operator/rejudge":
                    self._send(
                        200,
                        desk.rejudge(str(body.get("job") or ""), str(body.get("reason") or "")),
                    )
                elif self.path == "/v1/operator/clear":
                    hotkeys = body.get("hotkeys")
                    kinds = body.get("kinds")
                    before = body.get("before_ms", 0)
                    if not isinstance(hotkeys, list) or not all(
                        isinstance(h, str) for h in hotkeys
                    ):
                        raise DeskError("hotkeys is a list of hotkeys")
                    if kinds is not None and (
                        not isinstance(kinds, list) or not all(isinstance(k, str) for k in kinds)
                    ):
                        raise DeskError("kinds is a list of outcome kinds")
                    if not isinstance(before, int) or isinstance(before, bool) or before < 0:
                        raise DeskError("before_ms is epoch milliseconds")
                    self._send(
                        200,
                        desk.clear(
                            hotkeys,
                            str(body.get("reason") or ""),
                            before_ms=before,
                            **({"kinds": kinds} if kinds is not None else {}),
                        ),
                    )
                elif self.path == "/v1/operator/admit":
                    hk = str(body.get("hotkey") or "")
                    self._send(200, desk.admit(hk, str(body.get("reason") or "")))
                elif self.path == "/v1/operator/unblock":
                    readmit = body.get("readmit", False)
                    if not isinstance(readmit, bool):
                        self._send(400, {"error": "readmit is true or false"})
                    else:
                        hk = str(body.get("hotkey") or "")
                        why = str(body.get("reason") or "")
                        self._send(200, desk.unblock(hk, why, readmit=readmit))
                else:
                    self._send(404, {"error": "no such route"})
            except DeskError as e:
                self._send(e.status, _refusal(e))
            except ValueError as e:
                self._send(400, {"error": str(e)[:300]})

    return Server(
        (host, port),
        Handler,
        max_connections=max_connections,
        max_per_ip=max_per_ip,
        trusted_proxies=proxies,
    )
