"""The model proxy (cadmind_einstein.model_proxy) against fake upstreams on 127.0.0.1: failover,
cool-downs, sticky sessions, secondary models, header drops, the usage log, and the miner's
``--model-proxy``. No real provider is called."""

from __future__ import annotations

import http.client
import io
import json
import os
import re
import socket
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar
from unittest import mock

from cadmind_einstein import agent_miner
from cadmind_einstein import model_proxy as mp

SONNET, OPUS = "claude-sonnet-5-5", "claude-opus-5-5"
PROMPT = "design a hinged lid for the secret-prompt box"
KEY_A, KEY_B = "test-key-aaaaaaaaaaaaaaaa", "test-key-bbbbbbbbbbbbbbbb"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class Fake:
    """A fake Anthropic Messages upstream. ``plan(model, n)`` says what its n-th request (all
    models) gets: an int status (an error body), ``"ok"``, ``"sse"``, ``"break"`` (a stream cut
    mid-way), ``"drop"`` (the connection closed before an answer) or ``("sleep", s)``."""

    def __init__(self, plan: Any = None) -> None:
        self.plan = plan or (lambda _m, _n: "ok")
        self.seen: list[dict[str, Any]] = []
        fake = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_a: object) -> None:
                pass

            def do_POST(self) -> None:
                n = int(self.headers.get("content-length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                fake.seen.append({"path": self.path, "headers": dict(self.headers), "body": body})
                what = fake.plan(body.get("model", ""), len(fake.seen))
                if isinstance(what, tuple) and what[0] == "sleep":
                    time.sleep(what[1])
                    what = "ok"
                if what == "drop":
                    self.close_connection = True
                    self.connection.shutdown(socket.SHUT_RDWR)
                    return
                if isinstance(what, int):
                    err = {"type": "error", "error": {"type": f"e{what}", "message": "nope"}}
                    if what == 402:
                        err["error"] = {"type": "billing_error", "message": "insufficient credit"}
                    self._send(what, json.dumps(err).encode(), "application/json")
                    return
                if what in ("sse", "break"):
                    events = (
                        b'event: message_start\ndata: {"type":"message_start","message":'
                        b'{"usage":{"input_tokens":11,"output_tokens":1}}}\n\n'
                        b'event: message_delta\ndata: {"type":"message_delta",'
                        b'"usage":{"output_tokens":7}}\n\n'
                    )
                    self.send_response(200)
                    self.send_header("content-type", "text/event-stream")
                    self.send_header(
                        "content-length", str(len(events) + (500 if what == "break" else 0))
                    )
                    self.end_headers()
                    self.wfile.write(events)
                    self.wfile.flush()
                    if what == "break":
                        self.close_connection = True
                        self.connection.shutdown(socket.SHUT_RDWR)
                    return
                out = {
                    "model": body.get("model"),
                    "content": [{"type": "text", "text": "hi"}],
                    "usage": {"input_tokens": 5, "output_tokens": 2},
                }
                self._send(200, json.dumps(out).encode(), "application/json")

            def _send(self, status: int, data: bytes, ctype: str) -> None:
                self.send_response(status)
                self.send_header("content-type", ctype)
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def models(self) -> list[str]:
        return [s["body"].get("model", "") for s in self.seen]

    def close(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()


def toml_upstream(name: str, url: str, key_file: Path, **kw: Any) -> str:
    lines = ["[[upstream]]", f'name = "{name}"', f'base_url = "{url}"', f'key_file = "{key_file}"']
    models = kw.pop("models", None)
    for k, v in kw.items():
        lines.append(f"{k} = {json.dumps(v)}")
    if models:
        lines.append("[upstream.models]")
        lines += [f'"{k}" = {json.dumps(v)}' for k, v in models.items()]
    return "\n".join(lines) + "\n"


class ProxyCase(unittest.TestCase):
    """A proxy in this process on the given upstreams; ``ask`` sends one request through it."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        (self.dir / "a.key").write_text(KEY_A + "\n")
        (self.dir / "b.key").write_text(KEY_B + "\n")
        self.fakes: list[Fake] = []
        self.srv: Any = None

    def tearDown(self) -> None:
        if self.srv is not None:
            self.srv.shutdown()
            self.srv.server_close()
        for f in self.fakes:
            f.close()
        self.tmp.cleanup()

    def fake(self, plan: Any = None) -> Fake:
        f = Fake(plan)
        self.fakes.append(f)
        return f

    def start(self, ups: list[str], token: str = "", **top: Any) -> mp.Config:
        top = {"cool_s": 30, "usage_log": str(self.dir / "usage.jsonl"), **top}
        head = "".join(f"{k} = {json.dumps(v)}\n" for k, v in top.items())
        path = self.dir / "proxy.toml"
        path.write_text(head + "\n".join(ups))
        cfg = mp.load_config(path)
        self.out = io.StringIO()
        self.srv, self.state = mp.serve(cfg, port=0, token=token, out=self.out)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.port = self.srv.server_address[1]
        return cfg

    def ask(
        self, model: str = SONNET, session: str = "", headers: dict[str, str] | None = None
    ) -> tuple[int, bytes, dict[str, str]]:
        before = len(self.usage())
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        body = {"model": model, "max_tokens": 10, "messages": [{"role": "user", "content": PROMPT}]}
        h = {"content-type": "application/json", "x-api-key": "agent-side-key", **(headers or {})}
        if session:
            h["x-claude-code-session-id"] = session
        conn.request("POST", "/v1/messages", body=json.dumps(body), headers=h)
        resp = conn.getresponse()
        try:
            data = resp.read()
        except (http.client.HTTPException, OSError):
            data = b"<broken>"
        conn.close()
        for _ in range(100):  # the proxy logs the request once it has sent the answer
            if resp.status == 401 or len(self.usage()) > before:
                break
            time.sleep(0.02)
        return resp.status, data, {k.lower(): v for k, v in resp.getheaders()}

    def usage(self) -> list[dict[str, Any]]:
        path = self.dir / "usage.jsonl"
        return [json.loads(ln) for ln in path.read_text().splitlines()] if path.exists() else []

    def two(
        self, plan_a: Any, plan_b: Any = None, a_kw: Any = None, **top: Any
    ) -> tuple[Fake, Fake]:
        a, b = self.fake(plan_a), self.fake(plan_b)
        self.start(
            [
                toml_upstream("first", a.url, self.dir / "a.key", **(a_kw or {})),
                toml_upstream("second", b.url, self.dir / "b.key", auth="bearer"),
            ],
            **top,
        )
        return a, b


class TestFailover(ProxyCase):
    def test_no_connection_goes_to_the_next_upstream(self) -> None:
        b = self.fake()
        dead = f"http://127.0.0.1:{free_port()}"
        self.start(
            [
                toml_upstream("first", dead, self.dir / "a.key"),
                toml_upstream("second", b.url, self.dir / "b.key"),
            ]
        )
        status, _, h = self.ask()
        self.assertEqual((status, h[mp.UPSTREAM_HEADER]), (200, "second"))
        self.assertEqual(self.usage()[-1]["attempts"][0]["kind"], "unreachable")

    def test_a_5xx_before_the_first_byte_goes_to_the_next_upstream(self) -> None:
        a, _b = self.two(lambda _m, _n: 500)
        status, data, h = self.ask()
        self.assertEqual((status, h[mp.UPSTREAM_HEADER]), (200, "second"))
        self.assertEqual(json.loads(data)["content"][0]["text"], "hi")
        self.assertEqual(len(a.seen), 1)

    def test_a_429_before_the_first_byte_goes_to_the_next_upstream(self) -> None:
        _a, b = self.two(lambda _m, _n: 429)
        status, _, h = self.ask()
        self.assertEqual((status, h[mp.UPSTREAM_HEADER]), (200, "second"))
        self.assertEqual(b.models(), [SONNET])  # the same request, unchanged

    def test_no_first_byte_in_time_goes_on(self) -> None:
        _a, _b = self.two(lambda _m, _n: ("sleep", 1.5), first_byte_s=0.3)
        status, _, h = self.ask()
        self.assertEqual((status, h[mp.UPSTREAM_HEADER]), (200, "second"))
        self.assertEqual(self.usage()[-1]["attempts"][0]["kind"], "capacity")

    def test_a_dropped_connection_is_retried_on_the_same_upstream(self) -> None:
        a, b = self.two(lambda _m, n: "drop" if n == 1 else "ok")
        status, _, h = self.ask()
        self.assertEqual((status, h[mp.UPSTREAM_HEADER]), (200, "first"))
        self.assertEqual((len(a.seen), len(b.seen)), (2, 0))

    def test_cool_down_then_back_to_the_first_upstream(self) -> None:
        a, _b = self.two(lambda _m, n: 503 if n == 1 else "ok", cool_s=0.4)
        self.assertEqual(self.ask()[2][mp.UPSTREAM_HEADER], "second")
        self.assertEqual(self.ask()[2][mp.UPSTREAM_HEADER], "second")  # cooling: not asked
        self.assertEqual(len(a.seen), 1)
        time.sleep(0.5)
        self.assertEqual(self.ask(model="claude-haiku-4-5")[2][mp.UPSTREAM_HEADER], "first")

    def test_an_upstream_error_cools_the_whole_upstream(self) -> None:
        a, _b = self.two(lambda _m, n: 500 if n == 1 else "ok", cool_s=0.4)
        self.ask()
        self.assertEqual(self.ask(model=OPUS)[2][mp.UPSTREAM_HEADER], "second")
        self.assertEqual(len(a.seen), 1)
        time.sleep(0.5)
        self.assertEqual(self.ask()[2][mp.UPSTREAM_HEADER], "first")

    def test_every_upstream_failed_passes_the_last_answer_as_it_came(self) -> None:
        """So the agent CLI prints the provider's own error and the miner's provider-stop
        handling (agent_miner.provider_stop, then the recheck wait) works as without a proxy."""
        _a, _b = self.two(lambda _m, _n: 503, lambda _m, _n: 402)
        status, data, _ = self.ask()
        self.assertEqual(status, 402)
        self.assertEqual(json.loads(data)["error"]["type"], "billing_error")
        said = f"API Error: {status} {data.decode()}"
        self.assertTrue(agent_miner.provider_stop(said))

    def test_no_upstream_answering_is_a_502(self) -> None:
        dead = f"http://127.0.0.1:{free_port()}"
        self.start([toml_upstream("only", dead, self.dir / "a.key")])
        status, data, _ = self.ask()
        self.assertEqual(status, 502)
        self.assertEqual(json.loads(data)["error"]["type"], "api_error")
        self.assertTrue(agent_miner.provider_stop(f"API Error: 502 {data.decode()}"))

    def test_a_cooling_upstream_is_still_tried_last(self) -> None:
        _a, _b = self.two(lambda _m, n: 503 if n == 1 else "ok", lambda _m, _n: 500)
        status, _, _ = self.ask()  # first 503 -> second 500: the second's answer
        self.assertEqual(status, 500)
        status, _, h = self.ask()  # both cooling: tried anyway, in order
        self.assertEqual((status, h[mp.UPSTREAM_HEADER]), (200, "first"))


class TestMidStream(ProxyCase):
    def test_a_mid_stream_failure_is_not_replayed_and_cools_the_upstream_model(self) -> None:
        a, b = self.two(lambda _m, n: "break" if n == 1 else "sse", lambda _m, _n: "sse")
        status, data, h = self.ask()
        self.assertEqual((status, h[mp.UPSTREAM_HEADER]), (200, "first"))
        self.assertEqual(data, b"<broken>")  # the agent sees the answer cut, as it was
        self.assertEqual(len(b.seen), 0)  # never replayed
        self.assertEqual(self.usage()[-1]["broke"].split(".")[-1], "IncompleteRead")
        # the agent's own retry lands on the next upstream
        self.assertEqual(self.ask()[2][mp.UPSTREAM_HEADER], "second")
        self.assertEqual(len(a.seen), 1)


class TestSticky(ProxyCase):
    def test_a_session_moved_to_a_fallback_stays_there(self) -> None:
        _a, _b = self.two(lambda _m, n: 500 if n == 1 else "ok", cool_s=0.3, sticky_s=60)
        self.assertEqual(self.ask(session="s1")[2][mp.UPSTREAM_HEADER], "second")
        time.sleep(0.4)  # the first upstream's cool-down is over
        self.assertEqual(self.ask(session="s1")[2][mp.UPSTREAM_HEADER], "second")
        self.assertEqual(self.ask(session="s2")[2][mp.UPSTREAM_HEADER], "first")
        self.assertEqual(self.ask()[2][mp.UPSTREAM_HEADER], "first")

    def test_stickiness_ends_after_sticky_s(self) -> None:
        _a, _b = self.two(lambda _m, n: 500 if n == 1 else "ok", cool_s=0.2, sticky_s=0.3)
        self.ask(session="s1")
        time.sleep(0.4)
        self.assertEqual(self.ask(session="s1")[2][mp.UPSTREAM_HEADER], "first")


class TestModels(ProxyCase):
    def test_model_ids_are_mapped_per_upstream(self) -> None:
        a, b = self.fake(lambda _m, _n: 503), self.fake()
        self.start(
            [
                toml_upstream("first", a.url, self.dir / "a.key", model_ids="dashed"),
                toml_upstream("second", b.url, self.dir / "b.key", model_ids="openrouter"),
            ]
        )
        self.ask(model="anthropic/claude-sonnet-5.5")
        self.assertEqual(a.models(), [SONNET])
        self.assertEqual(b.models(), ["anthropic/claude-sonnet-5.5"])
        self.ask(model=OPUS)
        self.assertEqual(b.models()[-1], "anthropic/claude-opus-5.5")
        self.assertEqual(self.usage()[-1]["asked"], OPUS)
        self.assertEqual(self.usage()[-1]["served"]["model"], "anthropic/claude-opus-5.5")

    def test_map_model_id(self) -> None:
        self.assertEqual(mp.map_model_id("anthropic/claude-opus-5.5", "dashed"), OPUS)
        self.assertEqual(
            mp.map_model_id("claude-haiku-4-5-20251001", "openrouter"),
            "anthropic/claude-haiku-4.5-20251001",
        )
        self.assertEqual(mp.map_model_id("openai/gpt-x", "openrouter"), "openai/gpt-x")
        self.assertEqual(mp.map_model_id(SONNET, "as-is"), SONNET)

    def test_an_explicit_model_table_wins(self) -> None:
        a = self.fake()
        models = {SONNET: "vendor-sonnet-latest"}
        self.start([toml_upstream("only", a.url, self.dir / "a.key", models=models)])
        self.ask()
        self.assertEqual(a.models(), ["vendor-sonnet-latest"])


class TestHeaders(ProxyCase):
    def test_headers_and_betas_are_dropped_per_upstream_and_keys_set(self) -> None:
        drop = {"drop_betas": ["beta-x"], "drop_headers": ["x-odd"]}
        a, b = self.two(lambda _m, _n: 503, a_kw=drop)
        heads = {"anthropic-beta": "beta-x, beta-y", "x-odd": "1"}
        self.ask(headers=heads)
        got_a = {k.lower(): v for k, v in a.seen[0]["headers"].items()}
        got_b = {k.lower(): v for k, v in b.seen[0]["headers"].items()}
        self.assertEqual(got_a["anthropic-beta"], "beta-y")
        self.assertNotIn("x-odd", got_a)
        self.assertEqual(got_a["x-api-key"], KEY_A)
        self.assertNotIn("authorization", got_a)
        # the second upstream drops nothing and is sent its own key as a bearer
        self.assertEqual(got_b["anthropic-beta"], "beta-x, beta-y")
        self.assertEqual(got_b["x-odd"], "1")
        self.assertEqual(got_b["authorization"], f"Bearer {KEY_B}")
        self.assertNotIn("x-api-key", got_b)

    def test_a_header_list_left_empty_is_removed(self) -> None:
        a = self.fake()
        self.start([toml_upstream("only", a.url, self.dir / "a.key", drop_betas=["beta-x"])])
        self.ask(headers={"anthropic-beta": "beta-x"})
        self.assertNotIn("anthropic-beta", {k.lower() for k in a.seen[0]["headers"]})


class TestSecondaryModels(ProxyCase):
    """The same upstream's next model before the next upstream."""

    def ladder(self, plan_a: Any, **top: Any) -> tuple[Fake, Fake]:
        return self.two(plan_a, a_kw={"models": {SONNET: [SONNET, OPUS]}}, **top)

    def test_a_capacity_error_tries_the_secondary_model_on_the_same_upstream(self) -> None:
        a, b = self.ladder(lambda m, _n: 529 if m == SONNET else "ok")
        status, _, h = self.ask()
        self.assertEqual((status, h[mp.UPSTREAM_HEADER]), (200, "first"))
        self.assertEqual(a.models(), [SONNET, OPUS])
        self.assertEqual(len(b.seen), 0)
        last = self.usage()[-1]
        self.assertEqual((last["asked"], last["served"]["model"]), (SONNET, OPUS))
        self.assertEqual(last["attempts"][0]["status"], 529)

    def test_a_model_unavailable_answer_counts_as_capacity(self) -> None:
        self.assertEqual(
            mp.classify(400, b'{"error":{"message":"model is unavailable"}}'), "capacity"
        )
        self.assertEqual(mp.classify(429, b'{"error":{"message":"model cooling"}}'), "capacity")

    def test_the_next_upstream_once_the_list_is_exhausted(self) -> None:
        a, b = self.ladder(lambda _m, _n: 503)
        status, _, h = self.ask()
        self.assertEqual((status, h[mp.UPSTREAM_HEADER]), (200, "second"))
        self.assertEqual(a.models(), [SONNET, OPUS])
        self.assertEqual(b.models(), [SONNET])

    def test_an_auth_error_skips_the_list(self) -> None:
        a, _b = self.ladder(lambda _m, _n: 401)
        self.assertEqual(self.ask()[2][mp.UPSTREAM_HEADER], "second")
        self.assertEqual(a.models(), [SONNET])

    def test_a_payment_error_skips_the_list(self) -> None:
        a, _b = self.ladder(lambda _m, _n: 402)
        self.assertEqual(self.ask()[2][mp.UPSTREAM_HEADER], "second")
        self.assertEqual(a.models(), [SONNET])
        self.assertEqual(mp.classify(429, b"usage limit reached"), "upstream")

    def test_a_request_error_skips_the_list_and_cools_nothing(self) -> None:
        a, _b = self.ladder(lambda _m, n: 400 if n == 1 else "ok")
        self.assertEqual(self.ask()[2][mp.UPSTREAM_HEADER], "second")
        self.assertEqual(a.models(), [SONNET])
        self.assertEqual(self.ask()[2][mp.UPSTREAM_HEADER], "first")

    def test_a_session_on_the_secondary_stays_there(self) -> None:
        a, _b = self.ladder(lambda m, n: 529 if n == 1 else "ok", cool_s=0.2, degraded_s=0)
        self.ask(session="s1")
        time.sleep(0.3)  # the first model is no longer cooling
        self.ask(session="s1")
        self.assertEqual(a.models(), [SONNET, OPUS, OPUS])
        self.ask(session="s2")  # nothing degraded (degraded_s 0): a new session starts on Sonnet
        self.assertEqual(a.models()[-1], SONNET)

    def test_new_sessions_skip_a_recently_degraded_model(self) -> None:
        a, _b = self.ladder(lambda m, n: 529 if n == 1 else "ok", cool_s=0.2, degraded_s=60)
        self.ask(session="s1")
        time.sleep(0.3)
        self.ask(session="s2")
        self.assertEqual(a.models(), [SONNET, OPUS, OPUS])  # s2 started on Opus
        self.assertEqual(len(self.usage()[-1]["attempts"]), 0)


class TestUsageLogAndSafety(ProxyCase):
    def test_the_usage_log_has_no_secret_and_no_prompt(self) -> None:
        _a, _b = self.two(lambda _m, _n: 503, lambda _m, _n: "sse")
        self.ask(session="sess-123", headers={"anthropic-beta": "beta-y"})
        logged = (self.dir / "usage.jsonl").read_text() + self.out.getvalue()
        for secret in (KEY_A, KEY_B, "agent-side-key", PROMPT, "secret-prompt", "sess-123", "nope"):
            self.assertNotIn(secret, logged)
        rec = self.usage()[-1]
        self.assertEqual(rec["served"], {"upstream": "second", "model": SONNET})
        self.assertEqual(rec["asked"], SONNET)
        self.assertEqual(rec["usage"], {"input_tokens": 11, "output_tokens": 7})
        self.assertEqual(
            rec["attempts"][0],
            {
                "upstream": "first",
                "model": SONNET,
                "status": 503,
                "kind": "capacity",
                "error": "e503",
            },
        )

    def test_it_listens_on_localhost_only(self) -> None:
        a = self.fake()
        self.start([toml_upstream("only", a.url, self.dir / "a.key")])
        self.assertEqual(self.srv.server_address[0], "127.0.0.1")
        path = self.dir / "open.toml"
        path.write_text('host = "0.0.0.0"\n' + toml_upstream("only", a.url, self.dir / "a.key"))
        with self.assertRaises(mp.ConfigError):
            mp.load_config(path)

    def test_a_key_in_the_config_is_refused(self) -> None:
        path = self.dir / "bad.toml"
        path.write_text(
            '[[upstream]]\nname = "x"\nbase_url = "https://example.com"\napi_key = "k"\n'
        )
        with self.assertRaises(mp.ConfigError) as got:
            mp.load_config(path)
        self.assertNotIn('"k"', str(got.exception))

    def test_a_key_from_the_environment(self) -> None:
        path = self.dir / "env.toml"
        path.write_text(
            '[[upstream]]\nname = "x"\nbase_url = "https://example.com"\nkey_env = "K"\n'
        )
        self.assertEqual(mp.load_config(path, env={"K": "v"}).upstreams[0].key, "v")
        with self.assertRaises(mp.ConfigError):
            mp.load_config(path, env={})

    def test_the_local_token_is_required_when_set(self) -> None:
        a = self.fake()
        self.start([toml_upstream("only", a.url, self.dir / "a.key")], token="local-t")  # noqa: S106 -- a test token
        self.assertEqual(self.ask()[0], 401)
        self.assertEqual(len(a.seen), 0)
        self.assertEqual(self.ask(headers={"x-api-key": "local-t"})[0], 200)
        self.assertEqual(self.ask(headers={"authorization": "Bearer local-t"})[0], 200)


class TestMinerIntegration(unittest.TestCase):
    """``--model-proxy``: the proxy as the miner's child, the agent's environment pointed at it."""

    fake: ClassVar[Fake]

    @classmethod
    def setUpClass(cls) -> None:
        cls.fake = Fake()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.fake.close()

    def config(self, d: Path) -> Path:
        (d / "a.key").write_text(KEY_A)
        path = d / "proxy.toml"
        path.write_text("port = 0\n" + toml_upstream("only", self.fake.url, d / "a.key"))
        return path

    def test_the_agent_env_points_at_the_proxy(self) -> None:
        a = agent_miner.parser().parse_args(
            ["--validator", "v", "--validator-hotkey", "h", "--platform", "p", "--state", "/s"]
        )
        self.assertIsNone(a.model_proxy)
        a.model_proxy_env = {
            "ANTHROPIC_BASE_URL": "http://127.0.0.1:1",
            "ANTHROPIC_AUTH_TOKEN": "t",
        }
        env = agent_miner.agent_env(a, base={"ANTHROPIC_API_KEY": "real", "PATH": "/bin"})
        self.assertEqual(env["ANTHROPIC_BASE_URL"], "http://127.0.0.1:1")
        self.assertEqual(env["ANTHROPIC_AUTH_TOKEN"], "t")
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        self.assertEqual(env["CLAUDE_CODE_DISABLE_CLAUDE_MDS"], "1")  # isolation kept
        del a.model_proxy_env
        env = agent_miner.agent_env(a, base={"ANTHROPIC_API_KEY": "real"})
        self.assertEqual(env["ANTHROPIC_API_KEY"], "real")  # without the flag: unchanged
        self.assertNotIn("ANTHROPIC_BASE_URL", env)

    def test_the_flag_reads_the_environment(self) -> None:
        with mock.patch.dict(os.environ, {agent_miner.MODEL_PROXY_ENV: "/x/proxy.toml"}):
            a = agent_miner.parser().parse_args(
                ["--validator", "v", "--validator-hotkey", "h", "--platform", "p", "--state", "/s"]
            )
        self.assertEqual(a.model_proxy, Path("/x/proxy.toml"))

    def test_the_child_proxy_starts_serves_restarts_and_stops(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            p = mp.ProxyProcess(
                self.config(Path(d)), pid_file=Path(d) / "p.pid", log_file=Path(d) / "p.log",
                say=lambda _s: None,
            )  # fmt: skip
            self.assertEqual(p.start(), "")
            try:
                env = p.env()
                port = int(env["ANTHROPIC_BASE_URL"].rsplit(":", 1)[1])
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                body = json.dumps({"model": SONNET, "messages": []})
                conn.request("POST", "/v1/messages", body=body)
                self.assertEqual(conn.getresponse().status, 401)  # no local token
                conn.close()
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                conn.request(
                    "POST",
                    "/v1/messages",
                    body=body,
                    headers={"authorization": f"Bearer {env['ANTHROPIC_AUTH_TOKEN']}"},
                )
                self.assertEqual(conn.getresponse().status, 200)
                conn.close()
                first = p.proc
                first.kill()
                first.wait(5)
                self.assertEqual(p.ensure(), "")
                self.assertIsNot(p.proc, first)
                self.assertTrue(p.answers())
            finally:
                proc = p.proc
                p.stop()
            self.assertIsNotNone(proc.poll())
            self.assertFalse((Path(d) / "p.pid").exists())
            log = (Path(d) / "p.log").read_text()
            self.assertNotIn(KEY_A, log)
            self.assertNotIn(env["ANTHROPIC_AUTH_TOKEN"], log)

    def test_a_bad_config_stops_the_start(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "proxy.toml"
            path.write_text('host = "0.0.0.0"\n')
            p = mp.ProxyProcess(path, pid_file=Path(d) / "p.pid", log_file=Path(d) / "p.log")
            self.assertIn("127.0.0.1", p.start())
            self.assertIsNone(p.proc)

    def test_main_starts_the_proxy_for_the_agent_and_stops_it_on_exit(self) -> None:
        seen: dict[str, Any] = {}

        def probe(_argv: object, **k: Any) -> str:
            env = k["env"]
            seen["env"] = dict(env)
            port = int(env["ANTHROPIC_BASE_URL"].rsplit(":", 1)[1])
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request(
                "POST",
                "/v1/messages",
                body=json.dumps({"model": SONNET}),
                headers={"x-api-key": env["ANTHROPIC_AUTH_TOKEN"]},
            )
            seen["status"] = conn.getresponse().status
            conn.close()
            seen["pid"] = int((Path(d) / "model-proxy.pid").read_text())
            return "stop here"

        with (
            tempfile.TemporaryDirectory() as d,
            mock.patch.object(agent_miner.au, "from_args", lambda *_a, **_k: None),
            mock.patch.object(agent_miner, "agent_launchable", lambda _argv: ""),
            mock.patch.object(agent_miner, "probe_agent", probe),
            mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "real-key"}),
            mock.patch("sys.stdout", io.StringIO()) as out,
        ):
            key = Path(d) / "agent.key"
            key.write_text("k\n")
            code = agent_miner.main(
                [
                    "--validator", "v", "--validator-hotkey", "h", "--platform", "p",
                    "--state", d, "--dev-uri", "//Alice", "--no-version-check",
                    "--agent-key-file", str(key), "--model-proxy", str(self.config(Path(d))),
                ]
            )  # fmt: skip
            self.assertEqual(code, 2)
            self.assertEqual(seen["status"], 200)
            self.assertNotIn("ANTHROPIC_API_KEY", seen["env"])
            self.assertIn("model proxy: listening on 127.0.0.1:", out.getvalue())
            self.assertFalse((Path(d) / "model-proxy.pid").exists())
            with self.assertRaises(ProcessLookupError):
                for _ in range(50):
                    os.kill(seen["pid"], 0)
                    time.sleep(0.1)


if __name__ == "__main__":
    unittest.main()


class TestDocExamples(unittest.TestCase):
    def test_the_example_configs_in_miner_md_load(self) -> None:
        text = (Path(__file__).parent.parent / "docs" / "MINER.md").read_text()
        section = text.split("### Several model providers with automatic failover", 1)[1]
        section = section.split("\n### ", 1)[0]
        blocks = re.findall(r"```toml\n(.*?)```", section, re.DOTALL)
        self.assertEqual(len(blocks), 3)
        with tempfile.TemporaryDirectory() as d:
            for i, block in enumerate(blocks):
                (Path(d) / "k").write_text("x")
                body = re.sub(r'key_(?:file|env) = ".*"', f'key_file = "{Path(d) / "k"}"', block)
                path = Path(d) / f"ex{i}.toml"
                path.write_text(body)
                cfg = mp.load_config(path)
                self.assertTrue(cfg.upstreams)
                self.assertIn(
                    cfg.upstreams[0].ladder(SONNET)[0].split("/")[-1].replace(".", "-"), SONNET
                )
