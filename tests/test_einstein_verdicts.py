"""The verdict reaches the miner: a submit starts the validator's judging, and the verdict -- passed
or failed with the gate's why, its points -- comes on the miner's next ``work`` polls until it
acknowledges it (``ack``), across a restart of either side, and on ``POST /v1/jobs/verdict {job}``
signed by the miner (its own attempt only). The reference miner logs each verdict, records it and
acks it."""

from __future__ import annotations

import json
import random
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, ClassVar
from unittest import mock

import bittensor.http_auth as btauth
from bittensor.sp_core import Keypair

from cadmind_einstein import desk as desk_module
from cadmind_einstein.agent_miner import Verdicts, verdict_line
from cadmind_einstein.desk import VERDICTS_MAX, Desk, DeskError
from cadmind_einstein.fake_miner import signed
from cadmind_einstein.scoring import Ledger
from cadmind_einstein.service import serve
from cadmind_einstein.store import Store
from tests.test_einstein import GOOD, A, B, Clock, FakePlatform

VALIDATOR = Keypair.create_from_uri("//Validator")
KEYS = {A: Keypair.create_from_uri("//Alice"), B: Keypair.create_from_uri("//Bob")}
TOKEN = "t" * 32


class _Case(unittest.TestCase):
    """Two admitted miners over an in-memory platform; the desk on a store in a temp dir."""

    def setUp(self) -> None:
        self.p, self.clock = FakePlatform(), Clock()
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "s.sqlite3"
        self.store: Store | None = None
        self.desk = self.boot()
        for hk in (A, B):
            self.desk.agent_key(hk)
            self.desk.miners[hk].admitted = True
            self.desk.work(hk)

    def boot(self) -> Desk:
        self.store = Store(self.path)
        desk = Desk(
            self.p,
            Ledger(store=self.store),
            registered=lambda: [A, B],
            clock=self.clock,
            rng=random.Random(2),  # noqa: S311 -- a test's seed
            store=self.store,
        )
        self.addCleanup(desk.stop)
        return desk

    def restart(self) -> Desk:
        assert self.store is not None
        self.desk.wait_idle()
        self.desk.stop()
        self.store.close()
        self.desk = self.boot()
        return self.desk

    def tick(self) -> None:
        self.desk.tick()
        self.assertTrue(self.desk.wait_idle())

    def holder(self, job: str) -> str:
        return next(h for h in (A, B) if self.desk.work(h)["job"] == job)

    def run_job(self, job: str, *, good: bool) -> str:
        """``job`` claimed, accepted, built (deliverable or not) and submitted; judged."""
        self.p.queue.append({"job": job, "brief": "A hook."})
        self.tick()
        hk = self.holder(job)
        w = self.desk.work(hk)
        self.desk.accept(hk, job)
        self.p.work(w["workspace"], GOOD, deliverable=good)
        self.assertEqual(
            self.desk.submit(hk, job, w["workspace"], ""), {"job": job, "state": "judging"}
        )
        self.assertTrue(self.desk.wait_idle())
        self.tick()
        return hk


class TestVerdictsOnWork(_Case):
    def test_a_gate_failure_is_told_with_the_receipts_why_until_acknowledged(self) -> None:
        hk = self.run_job("j1", good=False)
        w = self.desk.work(hk)
        [v] = w["verdicts"]
        self.assertEqual(
            {k: v[k] for k in ("id", "job", "kind", "state", "verdict", "passed")},
            {
                "id": "j1/gate",
                "job": "j1",
                "kind": "client",
                "state": "failed",
                "verdict": "gate",
                "passed": False,
            },
        )
        self.assertEqual(v["why"], self.desk.failures(hk)[-1]["why"])  # the receipt's words
        self.assertIn("did not pass the Watt gate", v["why"])
        self.assertEqual(v["points"], 0.0)
        self.assertGreater(v["submitted_ms"], 0)
        self.assertEqual(self.desk.work(hk)["verdicts"], [v])  # told again until acknowledged
        other = B if hk == A else A
        self.assertNotIn("verdicts", self.desk.work(other))  # never another miner's
        self.assertNotIn("verdicts", self.desk.work(hk, ["j1/gate"]))
        self.assertNotIn("verdicts", self.desk.work(hk))

    def test_a_pass_is_told_with_its_points_and_a_bare_job_id_acknowledges_it(self) -> None:
        hk = self.run_job("j1", good=True)
        [v] = self.desk.work(hk)["verdicts"]
        self.assertEqual((v["state"], v["passed"], v["verdict"]), ("passed", True, "pass"))
        self.assertNotIn("why", v)
        jobs, _, _ = self.desk.ledger.snapshot(self.desk.now_ms())
        mine = next(o for o in jobs if o.job == "j1")
        self.assertEqual(v["points"], round(mine.w, 4))
        self.assertGreater(v["points"], 0)
        self.assertNotIn("verdicts", self.desk.work(hk, ["j1"]))

    def test_an_unknown_or_foreign_ack_records_nothing(self) -> None:
        hk = self.run_job("j1", good=False)
        other = B if hk == A else A
        self.desk.work(other, ["j1/gate", "j1", "nope/x"])
        self.assertEqual(self.desk.miners[other].acked, [])
        self.assertEqual(len(self.desk.work(hk, ["nope"])["verdicts"]), 1)

    def test_a_verdict_that_changes_is_told_again(self) -> None:
        hk = self.run_job("j1", good=False)
        self.desk.work(hk, ["j1/gate"])
        self.desk.void("j1", "the network's fault", "gate")
        [v] = self.desk.work(hk)["verdicts"]
        self.assertEqual((v["id"], v["state"], v["points"]), ("j1/gate/void", "void", 0.0))
        self.assertIn("the network's fault", v["void"])

    def test_the_list_is_capped_oldest_first(self) -> None:
        self.assertEqual(VERDICTS_MAX, 10)
        for i in range(6):
            self.clock.t += 1
            self.run_job(f"j{i:02d}", good=False)
        with mock.patch.object(desk_module, "VERDICTS_MAX", 2):
            told = {hk: self.desk.work(hk).get("verdicts", []) for hk in (A, B)}
            hk = next(h for h in (A, B) if len(told[h]) == 2)
            mine = [v["id"] for v in self.desk._attempt_views(hk, submitted=True)]
            self.assertGreater(len(mine), 2)
            first = told[hk]
            self.assertEqual([v["id"] for v in first], mine[:2])  # the oldest
            rest = self.desk.work(hk, [v["id"] for v in first]).get("verdicts", [])
        self.assertEqual([v["id"] for v in rest], mine[2:4])

    def test_acknowledgements_and_verdicts_survive_a_validator_restart(self) -> None:
        a = self.run_job("j1", good=False)
        self.restart()
        self.assertEqual(self.desk.work(a)["verdicts"][0]["id"], "j1/gate")  # not acked yet
        self.desk.work(a, ["j1/gate"])
        self.restart()
        self.assertNotIn("verdicts", self.desk.work(a))

    def test_a_state_from_before_the_verdicts_tells_none_of_its_old_ones(self) -> None:
        a = self.run_job("j1", good=False)
        assert self.store is not None
        self.store.delete("meta", "verdicts")  # as an older release left it
        self.clock.t += 5
        self.restart()
        self.assertGreater(self.desk.verdicts_from_ms, 0)
        self.assertNotIn("verdicts", self.desk.work(a))
        self.assertEqual(self.desk.failures(a)[-1]["job"], "j1")  # still on the receipt


class TestTheMinersOwnJob(_Case):
    def test_its_own_attempt_and_nothing_of_another_miners(self) -> None:
        self.p.queue.append({"job": "j1", "brief": "A hook."})
        self.tick()
        hk = self.holder("j1")
        other = B if hk == A else A
        self.assertEqual(self.desk.mine(hk, "j1")["state"], "assigned")
        w = self.desk.work(hk)
        self.desk.accept(hk, "j1")
        self.assertEqual(self.desk.mine(hk, "j1")["state"], "working")
        for who, job in ((other, "j1"), (hk, "nope")):
            with self.assertRaises(DeskError) as e:
                self.desk.mine(who, job)
            self.assertEqual((e.exception.status, str(e.exception)), (404, "no such job"))
        self.p.work(w["workspace"], GOOD, deliverable=False)
        self.desk.submit(hk, "j1", w["workspace"], "")
        self.assertTrue(self.desk.wait_idle())
        got = self.desk.mine(hk, "j1")
        self.assertEqual((got["state"], got["passed"]), ("failed", False))
        self.assertIn("did not pass the Watt gate", got["why"])
        self.assertFalse({"brief", "attempts", "result", "workspace"} & set(got))

    def test_a_job_the_client_cancelled_is_void_not_failed(self) -> None:
        """2026-12-07: a cancelled job showed as failed in the miner's own list, while it scores
        nothing (no outcome in the ledger)."""
        self.p.queue.append({"job": "j1", "brief": "A hook."})
        self.tick()
        hk = self.holder("j1")
        self.desk.work(hk)
        self.desk.accept(hk, "j1")
        self.desk.cancel("j1")
        got = self.desk.mine(hk, "j1")
        self.assertEqual((got["state"], got["passed"], got["points"]), ("void", False, None))
        self.assertEqual(got["why"], "cancelled by the client")
        self.assertNotIn("j1", self.desk.ledger.latest_of(hk))


class TestService(_Case):
    def setUp(self) -> None:
        super().setUp()
        self.server = serve(
            self.desk,
            "127.0.0.1",
            0,
            token=TOKEN,
            validator_hotkey=VALIDATOR.ss58_address,
            verify=btauth.verify,
            close_hour=lambda: None,
            signer=VALIDATOR,
        )
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def call(self, hk: str, path: str, body: dict[str, Any], method: str = "POST") -> Any:
        return signed(KEYS[hk], self.base, path, body, VALIDATOR.ss58_address, method=method)

    def bearer(self, path: str, token: str = TOKEN) -> tuple[int, Any]:
        req = urllib.request.Request(  # noqa: S310 -- loopback
            self.base + path, headers={"Authorization": f"Bearer {token}"} if token else {}
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as r:  # noqa: S310 -- loopback
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def test_work_tells_and_acks_and_verdict_reads_the_miners_own_attempt(self) -> None:
        hk = self.run_job("j1", good=False)
        other = B if hk == A else A
        code, w = self.call(hk, "/v1/jobs/work", {})
        self.assertEqual((code, w["verdicts"][0]["id"]), (200, "j1/gate"))
        code, w = self.call(hk, "/v1/jobs/work", {"ack": ["j1/gate", 7, None]})
        self.assertEqual((code, "verdicts" in w), (200, False))
        code, w = self.call(hk, "/v1/jobs/work", {"ack": "j1/gate"})  # not a list: ignored
        self.assertEqual(code, 200)
        # POST /v1/jobs/verdict: the miner's own attempt, its answer signed (``signed`` checks it)
        code, got = self.call(hk, "/v1/jobs/verdict", {"job": "j1"})
        self.assertEqual((code, got["state"], got["passed"]), (200, "failed", False))
        self.assertIn("did not pass the Watt gate", got["why"])
        # another miner's job, an unknown one and no job at all: the same 404
        gone = (404, {"error": "no such job"})
        self.assertEqual(self.call(other, "/v1/jobs/verdict", {"job": "j1"}), gone)
        self.assertEqual(self.call(hk, "/v1/jobs/verdict", {"job": "nope"}), gone)
        self.assertEqual(self.call(hk, "/v1/jobs/verdict", {})[0], 404)
        # the miner reads nothing on GET /v1/jobs/{job}: that is the platform's Bearer view only
        self.assertEqual(self.call(hk, "/v1/jobs/j1", {}, method="GET")[0], 401)
        # the platform's Bearer view is as it was; without either credential, refused
        code, full = self.bearer("/v1/jobs/j1")
        self.assertEqual((code, full["job"], len(full["attempts"])), (200, "j1", 1))
        self.assertEqual(self.bearer("/v1/jobs/j1", token="")[0], 401)
        self.assertEqual(self.bearer("/v1/jobs/j1", token="wrong")[0], 401)  # noqa: S106 -- a wrong token

    def test_a_forged_verdict_request_is_refused(self) -> None:
        hk = self.run_job("j1", good=False)
        auth = btauth.sign(
            KEYS[hk], method="POST", path="/v1/jobs/verdict", body=b'{"job": "other"}',
            receiver_ss58=VALIDATOR.ss58_address,
        )  # fmt: skip
        req = urllib.request.Request(  # noqa: S310 -- loopback
            self.base + "/v1/jobs/verdict", data=b'{"job": "j1"}', headers=auth, method="POST"
        )
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req, timeout=10)  # noqa: S310 -- loopback
        self.assertEqual(e.exception.code, 401)


class TestTheReferenceMiner(unittest.TestCase):
    V: ClassVar[dict[str, Any]] = {
        "id": "j1/gate",
        "job": "j1",
        "kind": "client",
        "state": "failed",
        "verdict": "gate",
        "passed": False,
        "points": 0.0,
        "stage": "guard",
        "why": "did not pass the Watt gate: a client answer is left unrecorded",
    }

    def test_each_verdict_is_logged_recorded_and_acknowledged_once_answered(self) -> None:
        said: list[str] = []
        bodies: list[dict[str, Any]] = []
        answers = [
            (200, {"job": None, "verdicts": [self.V]}),
            (0, {"error": "validator unreachable"}),  # the ack is sent again
            (200, {"job": None}),
            (200, {"job": None}),
        ]

        def call(path: str, body: dict[str, Any]) -> tuple[int, Any]:
            self.assertEqual(path, "/v1/jobs/work")
            bodies.append(body)
            return answers.pop(0)

        with tempfile.TemporaryDirectory() as d:
            inbox = Verdicts(Path(d), said.append)
            for _ in range(4):
                inbox.poll(call)
            record = json.loads((Path(d) / "j1.verdict.json").read_text())
        self.assertEqual([b["ack"] for b in bodies], [[], ["j1/gate"], ["j1/gate"], []])
        self.assertEqual(len(said), 1)
        self.assertEqual(
            said[0],
            "verdict j1 (client): FAILED [gate], points 0.0, stage guard: did not pass the Watt"
            " gate: a client answer is left unrecorded",
        )
        self.assertEqual(record["why"], self.V["why"])
        self.assertIn("received_ms", record)

    def test_a_late_answer_that_tells_an_acknowledged_verdict_again_logs_no_second_line(
        self,
    ) -> None:
        said: list[str] = []
        bodies: list[list[str]] = []
        answers = [
            (200, {"verdicts": [self.V]}),
            (200, {}),
            (200, {"verdicts": [self.V]}),  # answered before the ack landed (another thread)
            (200, {}),
        ]

        def call(_path: str, body: dict[str, Any]) -> tuple[int, Any]:
            bodies.append(body["ack"])
            return answers.pop(0)

        with tempfile.TemporaryDirectory() as d:
            inbox = Verdicts(Path(d), said.append)
            for _ in range(4):
                inbox.poll(call)
        self.assertEqual(bodies, [[], ["j1/gate"], [], ["j1/gate"]])
        self.assertEqual(len(said), 1)

    def test_the_line_of_a_pass(self) -> None:
        v = {"id": "j2/pass", "job": "j2", "state": "passed", "passed": True, "points": 0.5}
        self.assertEqual(verdict_line(v), "verdict j2 (client): PASSED, points 0.5")


if __name__ == "__main__":
    unittest.main()
