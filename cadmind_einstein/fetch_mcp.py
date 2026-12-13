"""A local fetch tool for a miner's agent: a small MCP server over stdio, standard library only.

Many sites refuse automated fetches from the platform's address but answer a miner's own home or
office connection. This server gives the agent one tool, ``fetch_to_workspace(workspace, url,
save_as)``: it downloads the document **on the miner's machine** and uploads it into the job's
Watt workspace through the platform's upload route (``POST /api/agent/workspaces/{ws}/upload``),
where it is stored exactly as the hosted ``fetch`` stores a document (``assets/<name>`` with its
sha256, one fetch of the workspace's budget, ``via: "builder"``).

The agent gets no shell: this tool only downloads public http(s) documents and uploads them to the
platform with the miner's agent key. Briefs come from clients, so the download is fenced as a
server-side fetch would be (the agent may be steered to ask for anything):

- ``http`` and ``https`` only, no credentials in the url;
- every address the host resolves to must be public (no loopback, private, link-local, CGNAT,
  multicast or reserved address: the miner's own network stays out of reach), and the connection
  goes to an address that was checked (no second lookup a rebinding DNS could answer differently),
  each in turn until one answers: a host whose IPv6 address comes first is still reached over IPv4
  when this machine's IPv6 has no route (``Network is unreachable``, 2026-10-19..21);
- every redirect (at most 5) is checked again;
- 5 s to connect, 20 s for the whole download, and the platform's 15 MB per-file cap.

Two more tools only read: ``time_left()`` (the job's deadline, from the file the miner writes) and
``research_sources(workspace)`` (the workspace's stored sources with the number of values citing
each, the stored files no source declares and the sizes of the client's things that are
estimates, read from the workspace's export with the same agent key:
:func:`.final_pass.sources_of`).

    python -m cadmind_einstein.fetch_mcp --platform https://cadmind.ai --key-file STATE/agent.key

(``cadmind-einstein-fetch-mcp`` is the same program.) The reference miner writes this server into
its MCP config as ``cadmind-fetch`` beside the platform's ``cadmind-watt`` server.
"""

from __future__ import annotations

import argparse
import base64
import http.client
import ipaddress
import json
import socket
import ssl
import sys
import time
import urllib.error
import urllib.request
import zipfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any
from urllib.parse import quote, urljoin, urlsplit

from . import __version__, final_pass

SERVER_NAME = "cadmind-fetch"
TOOL = "fetch_to_workspace"
TIME_TOOL = "time_left"
"""The job's time left, read from the deadline the miner writes for each job
(``--deadline-file``): a model cannot feel time pass, and one that guessed handed over an
unfinished design with half its time left (2026-10-16)."""
SOURCES_TOOL = "research_sources"
"""The workspace's research as it stands (:func:`.final_pass.sources_of`): each stored source with
the number of values that cite it, the stored files no source declares, and the sizes of the
client's things that are estimates -- so the builder reconciles what it researched with the spec
before it builds (a builder's stored source or note often held the right fact while the design
used another)."""
MAX_BYTES = 15_000_000
"""The platform's per-file storage cap (15 MB, the hosted fetch's and the upload route's):
larger is refused before it is uploaded. It was 25 MB, which let a download through that the
platform then refused to store; the two limits agree at 15 MB."""


def _mb(n: int) -> str:
    return f"{n / 1_000_000:.3g}"


def too_large(url: str, size: int, max_bytes: int, *, at_least: bool = False) -> str:
    """The refusal of a document over the cap: ``too large: N MB, limit 15 MB``."""
    n = f"over {_mb(size)}" if at_least else _mb(size)
    return f"{url} is too large: {n} MB, limit {_mb(max_bytes)} MB"


CONNECT_S = 5.0
TIMEOUT_S = 20.0
MAX_REDIRECTS = 5
UPLOAD_TIMEOUT_S = 120.0
STORED_TIMEOUT_S = 30.0
"""How long the platform is given to answer whether it holds a stored copy; past it the document
is downloaded as if it held none."""
PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
USER_AGENT = (
    f"cadmind-einstein-miner/{__version__} "
    "(+https://github.com/cadmindai/cadmind-einstein; datasheet fetch for a client's device)"
)

Resolver = Callable[[str, int], str]

URL_SAFE = "/%:@!$&'()*+,;=-._~"
"""What stays as it is when a url's path is percent-encoded: its delimiters and what is already
encoded. Anything else -- a space, a non-ASCII letter (``/blogs/知識/...``) -- is
encoded, as a browser sends it (``http.client`` refuses both)."""


class FetchError(Exception):
    """A download or upload refused; the message is the agent's to read."""


@dataclass
class Download:
    url: str
    final_url: str
    status: int
    content_type: str
    data: bytes


# -- the download ---------------------------------------------------------------------------------


def public_address(host: str, port: int) -> str:
    """The first address ``host`` resolves to, when every address it resolves to is public."""
    return public_addresses(host, port)[0]


def public_addresses(host: str, port: int) -> list[str]:
    """Every address ``host`` resolves to, in the resolver's order, when each is public."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise FetchError(f"{host} does not resolve ({e})") from None
    addrs = [str(i[4][0]) for i in infos]
    if not addrs:
        raise FetchError(f"{host} has no address")
    for a in addrs:
        ip = ipaddress.ip_address(a.split("%")[0])
        if not ip.is_global or ip.is_multicast:
            raise FetchError(f"{host} resolves to {a}, which is not a public address")
    return list(dict.fromkeys(addrs))


def _connect(ips: list[str], port: int, timeout: float) -> socket.socket:
    """A connection to the first of ``ips`` that takes one; the last refusal when none does."""
    last: OSError | None = None
    for ip in ips:
        try:
            return socket.create_connection((ip, port), timeout)
        except OSError as e:  # unreachable, refused, silent: the host's next address
            last = e
    raise last or OSError("no address")


class _PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host: str, ips: list[str], port: int, timeout: float) -> None:
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self._ips = ips

    def connect(self) -> None:
        sock = _connect(self._ips, self.port, self.timeout)  # type: ignore[arg-type]
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)  # type: ignore[attr-defined]


class _PinnedHTTP(http.client.HTTPConnection):
    def __init__(self, host: str, ips: list[str], port: int, timeout: float) -> None:
        super().__init__(host, port, timeout=timeout)
        self._ips = ips

    def connect(self) -> None:
        self.sock = _connect(self._ips, self.port, self.timeout)  # type: ignore[arg-type]


def download(
    url: str,
    *,
    max_bytes: int = MAX_BYTES,
    connect_s: float = CONNECT_S,
    timeout_s: float = TIMEOUT_S,
    resolver: Resolver | None = None,
    user_agent: str = USER_AGENT,
) -> Download:
    """GET ``url`` within the fences above; ``resolver(host, port) -> ip`` replaces the
    public-address check (tests only)."""

    def check(host: str, port: int) -> list[str]:
        return [resolver(host, port)] if resolver else public_addresses(host, port)

    deadline = time.monotonic() + timeout_s
    current = url.strip()
    for _ in range(MAX_REDIRECTS + 1):
        try:
            parts = urlsplit(current)
            port = parts.port or (443 if parts.scheme == "https" else 80)
        except ValueError:
            raise FetchError(f"{current[:200]!r} is not a url") from None
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise FetchError(f"{current[:200]!r}: only http and https urls")
        if parts.username or parts.password:
            raise FetchError("a url with credentials is refused")
        ips = check(parts.hostname, port)
        left = deadline - time.monotonic()
        if left <= 0:
            raise FetchError(f"{url}: not downloaded within {timeout_s:g} s")
        cls = _PinnedHTTPS if parts.scheme == "https" else _PinnedHTTP
        conn = cls(parts.hostname, ips, port, min(left, connect_s))
        path = quote(parts.path or "/", safe=URL_SAFE) + (
            f"?{quote(parts.query, safe=URL_SAFE + '?')}" if parts.query else ""
        )
        phase = "did not accept a connection in time"
        try:
            conn.connect()
            phase = "did not answer in time"
            sock = conn.sock
            sock.settimeout(max(0.05, deadline - time.monotonic()))
            conn.request(
                "GET",
                path,
                headers={"User-Agent": user_agent, "Accept": "*/*", "Accept-Encoding": "identity"},
            )
            resp = conn.getresponse()
            if resp.status in (301, 302, 303, 307, 308):
                loc = resp.getheader("Location") or ""
                if not loc:
                    raise FetchError(f"{current}: a redirect with no Location")
                current = urljoin(current, loc)
                continue
            if resp.status != 200:
                raise FetchError(f"{current} answered HTTP {resp.status}")
            phase = f"not downloaded within {timeout_s:g} s"
            declared = int(resp.getheader("Content-Length") or 0)
            if declared > max_bytes:
                raise FetchError(too_large(current, declared, max_bytes))
            chunks, total = [], 0
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise FetchError(f"{current}: not downloaded within {timeout_s:g} s")
                if sock.fileno() != -1:
                    sock.settimeout(max(0.05, left))
                chunk = resp.read1(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise FetchError(too_large(current, total, max_bytes, at_least=True))
                chunks.append(chunk)
            ctype = (resp.getheader("Content-Type") or "").split(";")[0].strip().lower()
            return Download(url, current, resp.status, ctype, b"".join(chunks))
        except TimeoutError:
            raise FetchError(f"{current}: {phase}") from None
        except ssl.SSLError as e:
            raise FetchError(f"{current}: TLS failed ({type(e).__name__})") from None
        except (OSError, http.client.HTTPException, ValueError) as e:
            raise FetchError(f"{current}: {type(e).__name__}: {e}") from None
        finally:
            conn.close()
    raise FetchError(f"{url}: more than {MAX_REDIRECTS} redirects")


# -- the upload -----------------------------------------------------------------------------------


def upload(
    platform: str,
    key: str,
    workspace: str,
    got: Download,
    save_as: str,
    extract: Any = None,
) -> dict[str, Any]:
    """Store ``got`` in the workspace through the platform's upload route; its answer.
    ``extract`` (:func:`extract_of`): a web page is answered as its text without the site around
    it. A platform older than the argument ignores it and answers as it always did."""
    body: dict[str, Any] = {
        "url": got.final_url,
        "save_as": save_as,
        "data_base64": base64.b64encode(got.data).decode("ascii"),
        "retrieved": time.strftime("%Y-%m-%d", time.gmtime()),
        "content_type": got.content_type,
    }
    if extract is not None:
        body["extract"] = extract
    req = urllib.request.Request(  # noqa: S310 -- the operator's own platform URL (http/https checked)
        f"{platform.rstrip('/')}/api/agent/workspaces/{quote(workspace, safe='')}/upload",
        data=json.dumps(body).encode(),
        method="POST",
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=UPLOAD_TIMEOUT_S) as r:  # noqa: S310
            out = json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read() or b"{}").get("error") or ""
        except ValueError:
            msg = ""
        raise FetchError(f"the platform refused the upload (HTTP {e.code}): {msg}") from None
    except (OSError, ValueError) as e:
        raise FetchError(f"the platform did not take the upload: {type(e).__name__}") from None
    return out if isinstance(out, dict) else {"answer": out}


def stored(
    platform: str, key: str, workspace: str, url: str, save_as: str, extract: Any = None
) -> dict[str, Any] | None:
    """The platform's stored copy of ``url``, put in the workspace as a fetch stores it, and its
    answer; None when it holds none. Asked before a download: a document another job already
    fetched is not downloaded and uploaded again, and no fetch of the workspace's budget is spent
    on it. None as well for a platform older than the route, one that does not answer in time, or
    any refusal: the document is then downloaded as before, and a real refusal (a spent budget,
    a closed workspace) is said by the upload. ``extract``: as :func:`upload`."""
    body: dict[str, Any] = {"url": url, "save_as": save_as}
    if extract is not None:
        body["extract"] = extract
    req = urllib.request.Request(  # noqa: S310 -- the operator's own platform URL (http/https checked)
        f"{platform.rstrip('/')}/api/agent/workspaces/{quote(workspace, safe='')}/stored",
        data=json.dumps(body).encode(),
        method="POST",
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=STORED_TIMEOUT_S) as r:  # noqa: S310
            out = json.loads(r.read() or b"{}")
    except (OSError, ValueError):  # an HTTPError (404: none held) is an OSError
        return None
    return out if isinstance(out, dict) and out.get("path") else None


def extract_of(find: object) -> Any:
    """What the platform is asked of a web page: its text without the site around it (menus,
    scripts, cookie notices), in parts; with ``find``, only the passages about those words."""
    words = find.strip()[:200] if isinstance(find, str) else ""
    return {"find": words} if words else True


def askable(url: str, resolver: Resolver | None = None) -> bool:
    """Whether ``url`` may be named to the platform before it is downloaded: what `download`
    would try first, an http(s) url without credentials whose host is a public address. Anything
    else is left to `download`, which refuses it and says why."""
    try:
        parts = urlsplit(url.strip())
        port = parts.port or (443 if parts.scheme == "https" else 80)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return False
        if parts.username or parts.password:
            return False
        if resolver:
            resolver(parts.hostname, port)
        else:
            public_addresses(parts.hostname, port)
    except (FetchError, ValueError, OSError):
        return False
    return True


# -- the MCP server -------------------------------------------------------------------------------

MANY = 6
"""Documents one call may ask for: downloaded side by side, stored one after the other."""

TOOL_SCHEMA: dict[str, Any] = {
    "name": TOOL,
    "title": "Fetch a document from this builder's own connection",
    "description": (
        "Download a document (a maker's product page, a datasheet, a drawing, a standard's "
        "page, a product's 3D model as STEP, STL or 3MF, or a zip holding one) from THIS "
        "builder's own internet connection and store it in the Watt workspace's "
        "assets/<save_as>, exactly as `fetch` stores one. Many sites that block the hosted "
        "`fetch` answer this one. A document the platform already holds a stored copy of is "
        "stored from that copy at once (the answer says so, with its date), with no download and "
        "no fetch counted. "
        "Answers the stored path, sha256, size, type and date for the `source` record (add "
        'fetched_by = "builder"), and the text of an HTML or text page; a stored PDF is read with '
        "read_file (by pages; a page with no text: view_image with page). Public http(s) "
        "addresses only, 15 MB at most, 20 s. One fetch of the workspace's budget, as `fetch`. "
        "A web page is answered as its text without the site around it (menus, scripts and "
        "notices left out): its first part, and how many parts it has. Give `find` (the words "
        "you are after: a part number, 'hole spacing') to get only the passages about them. "
        "Read the rest of a stored page with read_file and `part` or `find`, never by line "
        "offsets of its HTML. Several documents at once: `documents` (up to "
        f"{MANY}) in place of url and save_as; they are downloaded side by side and each is "
        "answered as one fetch, numbered in the order asked."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "workspace": {"type": "string", "description": "the job's workspace id (ag-...)"},
            "url": {"type": "string", "description": "the http(s) address of the document"},
            "save_as": {"type": "string", "description": "a file name, e.g. ds_magnet.pdf"},
            "find": {
                "type": "string",
                "description": "words you are after in a web page: only the passages about them",
            },
            "documents": {
                "type": "array",
                "minItems": 1,
                "maxItems": MANY,
                "description": "several documents in one call, in place of url and save_as",
                "items": {
                    "type": "object",
                    "properties": {
                        "url": {"type": "string"},
                        "save_as": {"type": "string"},
                        "find": {"type": "string"},
                    },
                    "required": ["url", "save_as"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["workspace"],
        "additionalProperties": False,
    },
    "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
}


TIME_SCHEMA: dict[str, Any] = {
    "name": TIME_TOOL,
    "description": (
        "How much time this job has left, from its deadline: minutes left and the deadline "
        "(UTC). You cannot feel time pass: call this whenever you judge how much time you have, "
        "and never stop or hand over early because you think time is up."
    ),
    "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
}


SOURCES_SCHEMA: dict[str, Any] = {
    "name": SOURCES_TOOL,
    "description": (
        "List the workspace's research as it stands: each stored source with the number of spec "
        "values that cite it, the stored files no source declares, and the sizes of the client's "
        "things that are estimates. Call it before your first build and reconcile: each source "
        "cited by a value or named unused with the reason, each estimate a fit hangs on sourced "
        "or the spread such things come in."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "workspace": {"type": "string", "description": "the job's workspace id (ag-...)"},
        },
        "required": ["workspace"],
        "additionalProperties": False,
    },
    "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
}


def time_left(deadline_file: Path | None, now: float | None = None) -> dict[str, Any]:
    """The job's time left, from the deadline (epoch ms) the miner wrote; none if it wrote none."""
    try:
        deadline_ms = int(
            (deadline_file.read_text(encoding="utf-8") if deadline_file else "").strip() or 0
        )
    except (OSError, ValueError):
        deadline_ms = 0
    if not deadline_ms:
        return {"deadline": None, "note": "no deadline is set for this job"}
    left_s = deadline_ms / 1000 - (time.time() if now is None else now)
    return {
        "minutes_left": max(0, int(left_s // 60)),
        "deadline_utc": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(deadline_ms / 1000)),
        "past_deadline": left_s < 0,
    }


def said(out: dict[str, Any]) -> str:
    """What the agent reads of an upload: the platform's ``answer`` (Watt's short text: where it
    is stored, its sha256 and what to cite, the research line, the page's text), with the url
    this tool was asked for when it was redirected. A platform that gives no ``answer`` is older
    than this tool: a FetchError that says so, and what was stored."""
    answer = out.get("answer")
    if not isinstance(answer, str):
        raise FetchError(
            f"the platform stored {out.get('path')} (sha256 {out.get('sha256')}) but answered no"
            " text (`answer`): it is older than this tool; its operator updates it"
        )
    return answer + (
        f"\nREDIRECTED: you asked for {out['asked']}; the stored page is the one above. Check it is"
        " the product you meant before citing it."
        if out.get("asked")
        else ""
    )


class Server:
    """One stdio session: JSON-RPC 2.0 messages, one per line."""

    def __init__(
        self,
        platform: str,
        key: str,
        *,
        resolver: Resolver | None = None,
        connect_s: float = CONNECT_S,
        timeout_s: float = TIMEOUT_S,
        max_bytes: int = MAX_BYTES,
        user_agent: str = USER_AGENT,
        deadline_file: Path | None = None,
    ) -> None:
        self.platform, self.key = platform, key
        self.deadline_file = deadline_file
        self.fences: dict[str, Any] = {
            "resolver": resolver,
            "connect_s": connect_s,
            "timeout_s": timeout_s,
            "max_bytes": max_bytes,
            "user_agent": user_agent,
        }

    def fetch_to_workspace(self, args: dict[str, Any]) -> dict[str, Any]:
        ws, url, save_as = args.get("workspace"), args.get("url"), args.get("save_as")
        if not all(isinstance(x, str) and x for x in (ws, url, save_as)):
            raise FetchError(f"{TOOL} takes workspace, url and save_as (strings)")
        extract = extract_of(args.get("find"))
        if askable(str(url), self.fences["resolver"]):
            held = stored(self.platform, self.key, str(ws), str(url), str(save_as), extract)
            if held is not None:
                return held
        return self._uploaded(str(ws), str(save_as), download(str(url), **self.fences), extract)

    def _uploaded(self, ws: str, save_as: str, got: Download, extract: Any) -> dict[str, Any]:
        out = upload(self.platform, self.key, ws, got, save_as, extract)
        if got.final_url != got.url:
            out.setdefault("asked", got.url)
        return out

    def fetch_many(self, args: dict[str, Any]) -> str:
        """``documents``: each as :meth:`fetch_to_workspace` would fetch it alone. The platform's
        stored copies are asked for first, the others are downloaded side by side (the slow
        part), then stored one after the other (the platform runs one command of a key at a
        time). The answers, numbered in the order asked; one document's refusal is said in its
        place and never fails the others."""
        ws, docs = args.get("workspace"), args.get("documents")
        if (
            not isinstance(ws, str)
            or not ws
            or not isinstance(docs, list)
            or not 1 <= len(docs) <= MANY
            or not all(
                isinstance(d, dict)
                and all(isinstance(d.get(k), str) and d.get(k) for k in ("url", "save_as"))
                for d in docs
            )
        ):
            raise FetchError(
                f"{TOOL} with documents takes workspace and 1 to {MANY} documents, each with"
                " url and save_as (strings)"
            )
        answers: list[str | None] = [None] * len(docs)
        missing: list[int] = []
        for i, d in enumerate(docs):
            held = None
            if askable(d["url"], self.fences["resolver"]):
                held = stored(
                    self.platform, self.key, ws, d["url"], d["save_as"], extract_of(d.get("find"))
                )
            if held is None:
                missing.append(i)
                continue
            try:
                answers[i] = said(held)
            except FetchError as e:
                answers[i] = f"not fetched: {d['url']}: {e}"

        def get(i: int) -> Download | FetchError:
            try:
                return download(docs[i]["url"], **self.fences)
            except FetchError as e:
                return e

        if missing:
            with ThreadPoolExecutor(max_workers=len(missing)) as pool:
                downloads = list(pool.map(get, missing))
            for i, got in zip(missing, downloads, strict=True):
                d = docs[i]
                try:
                    if isinstance(got, FetchError):
                        raise got
                    out = self._uploaded(ws, d["save_as"], got, extract_of(d.get("find")))
                    answers[i] = said(out)
                except FetchError as e:
                    answers[i] = f"not fetched: {d['url']}: {e}"
        return "\n\n".join(f"[{i}] {a}" for i, a in enumerate(answers, 1))

    def research_sources(self, args: dict[str, Any]) -> str:
        ws = args.get("workspace")
        if not isinstance(ws, str) or not ws or "/" in ws or "?" in ws:
            raise FetchError(f"{SOURCES_TOOL} takes workspace (the job's workspace id)")
        try:
            data = final_pass.workspace_export(self.platform, self.key, quote(ws, safe=""))
            return final_pass.sources_text(final_pass.sources_of(*final_pass.project_files(data)))
        except (OSError, ValueError, zipfile.BadZipFile) as e:
            raise FetchError(f"the workspace could not be read: {type(e).__name__}") from None

    def handle(self, msg: Any) -> dict[str, Any] | None:
        """The answer to one message; None for a notification."""
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return _error(None, -32600, "not a JSON-RPC 2.0 request")
        ident, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
        if ident is None:
            return None  # notifications (initialized, cancelled) need no answer
        if method == "initialize":
            asked = params.get("protocolVersion") if isinstance(params, dict) else None
            return _result(
                ident,
                {
                    "protocolVersion": asked if asked in PROTOCOLS else PROTOCOLS[0],
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": SERVER_NAME, "version": __version__},
                },
            )
        if method == "ping":
            return _result(ident, {})
        if method == "tools/list":
            return _result(ident, {"tools": [TOOL_SCHEMA, TIME_SCHEMA, SOURCES_SCHEMA]})
        if method == "tools/call":
            if isinstance(params, dict) and params.get("name") == TIME_TOOL:
                return _result(
                    ident, {"content": [_text(json.dumps(time_left(self.deadline_file)))]}
                )
            if isinstance(params, dict) and params.get("name") == SOURCES_TOOL:
                args = params.get("arguments") or {}
                try:
                    text = self.research_sources(args if isinstance(args, dict) else {})
                except FetchError as e:
                    return _result(ident, {"content": [_text(str(e))], "isError": True})
                return _result(ident, {"content": [_text(text)]})
            if not isinstance(params, dict) or params.get("name") != TOOL:
                return _error(
                    ident,
                    -32602,
                    f"no tool {params.get('name')!r}; the tools are {TOOL}, {TIME_TOOL} and "
                    f"{SOURCES_TOOL}",
                )
            args = params.get("arguments") or {}
            args = args if isinstance(args, dict) else {}
            try:
                if args.get("documents") is not None:
                    text = self.fetch_many(args)
                else:
                    text = said(self.fetch_to_workspace(args))
            except FetchError as e:
                return _result(ident, {"content": [_text(str(e))], "isError": True})
            return _result(ident, {"content": [_text(text)]})
        return _error(ident, -32601, f"no method {method!r}")

    def serve(self, stdin: IO[str], stdout: IO[str]) -> None:
        for line in stdin:
            if not line.strip():
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                answer: dict[str, Any] | None = _error(None, -32700, "not JSON")
            else:
                answer = self.handle(msg)
            if answer is not None:
                stdout.write(json.dumps(answer, ensure_ascii=False) + "\n")
                stdout.flush()


def _text(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def _result(ident: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": ident, "result": result}


def _error(ident: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": ident, "error": {"code": code, "message": message}}


def server_config(
    platform: str, key_file: Path, deadline_file: Path | None = None
) -> dict[str, Any]:
    """This server as an ``mcpServers`` entry (stdio): the same Python that runs the miner.
    ``deadline_file``: where the miner writes each job's deadline (epoch ms) for `time_left`."""
    extra = ["--deadline-file", str(deadline_file)] if deadline_file else []
    return {
        "type": "stdio",
        "command": sys.executable,
        "args": [
            "-m",
            "cadmind_einstein.fetch_mcp",
            "--platform",
            platform,
            "--key-file",
            str(key_file),
            *extra,
        ],
    }


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="cadmind-einstein-fetch-mcp", description=__doc__.split("\n")[0]
    )
    ap.add_argument("--platform", required=True, help="the CADmind platform's base URL")
    ap.add_argument("--key-file", type=Path, required=True, help="the miner's agent key (0600)")
    ap.add_argument("--connect-s", type=float, default=CONNECT_S, help="seconds to connect")
    ap.add_argument("--timeout-s", type=float, default=TIMEOUT_S, help="seconds for a download")
    ap.add_argument("--user-agent", default=USER_AGENT, help="the User-Agent the download sends")
    ap.add_argument(
        "--deadline-file",
        type=Path,
        default=None,
        help="where the miner writes the job's deadline (epoch ms)",
    )
    return ap


def main(argv: list[str] | None = None) -> int:
    a = parser().parse_args(argv)
    if urlsplit(a.platform).scheme not in ("http", "https"):
        print("--platform: an http(s) URL", file=sys.stderr)  # noqa: T201
        return 2
    key = a.key_file.read_text(encoding="utf-8").strip()
    if not key:
        print(f"{a.key_file}: no agent key", file=sys.stderr)  # noqa: T201
        return 2
    Server(
        a.platform,
        key,
        connect_s=a.connect_s,
        timeout_s=a.timeout_s,
        user_agent=a.user_agent,
        deadline_file=a.deadline_file,
    ).serve(sys.stdin, sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
