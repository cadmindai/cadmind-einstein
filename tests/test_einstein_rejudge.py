"""The operator's rejudge (docs/REJUDGE.md): a delivered job whose vote was made on wrong inputs is
judged again. The platform forgets its review bundle (made again with today's code), the review is
taken again, and the new vote replaces the old one; the record shows old -> new.

- the desk asks the platform, then resets the review (pending, tries 0, due now) and keeps its
  ``queued_ms`` (the delivery's: what keeps it inside the scoring window);
- the new vote replaces the old one (one vote per job and validator), is sent to the platform,
  and the record ends ``done`` with the old and the new score; a review dropped ends it ``failed``
  with the old vote standing;
- refused: no reason, no judge, no vote, past the window, an override's job, the platform's refusal
  (nothing changed here); idempotent while pending;
- published in the hourly report (``votes.rejudged``), each report's votes still verify and the
  report still recomputes: the vote scores nothing;
- the operator's token only; the CLI; ``shadow`` (mainnet's mode); a restart keeps the record.
"""

from __future__ import annotations

import json
import random
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from unittest import mock

import bittensor.http_auth as btauth

from cadmind_einstein import onboarding
from cadmind_einstein.desk import Desk, DeskError
from cadmind_einstein.platform import PlatformError
from cadmind_einstein.review import verify_vote
from cadmind_einstein.scoring import HOUR_MS, WINDOW_H, Ledger, check_votes, recompute
from cadmind_einstein.service import serve
from cadmind_einstein.store import Store
from cadmind_einstein.votes import Reviewer
from tests.test_einstein import VALIDATOR, A, B, C
from tests.test_einstein_decline_scoring import TOKEN
from tests.test_einstein_votes_stats import (
    BundlePlatform,
    FakeModel,
    ReviewRig,
    derive_reply,
    look_reply,
    sample,
)

REASON = "its fact sheet was rechecked on the wrong Watt release"


class RejudgePlatform(BundlePlatform):
    """The bundle routes, plus the rejudge route and what the reviewer sends."""

    def __init__(self) -> None:
        super().__init__()
        self.rejudged: list[tuple[str, dict[str, Any]]] = []
        self.refuse: Exception | None = None
        self.votes_sent: list[tuple[str, dict[str, Any]]] = []
        self.findings: list[tuple[str, dict[str, Any]]] = []

    def rejudge(self, job: str, body: dict[str, Any]) -> dict[str, Any]:
        if self.refuse is not None:
            raise self.refuse
        self.rejudged.append((job, dict(body)))
        return {"job": job, "state": "forgotten", "bundle": True}

    def vote(self, job: str, vote: dict[str, Any]) -> dict[str, Any]:
        self.votes_sent.append((job, dict(vote)))
        return {"ok": True}

    def finding(self, job: str, finding: dict[str, Any]) -> dict[str, Any]:
        self.findings.append((job, dict(finding)))
        return {"ok": True}


class _RejudgeRig(ReviewRig):
    def setUp(self) -> None:
        super().setUp()
        self.p = RejudgePlatform()
        self.desk.platform = self.p
        self.reviewer.platform = self.p
        self.desk.reviewer = self.reviewer
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.logs: list[str] = []
        self.desk.log = self.logs.append

    def voted(self, job: str = "j1", score: int = 1) -> str:
        """A delivery, judged ``score`` (on the wrong inputs)."""
        self.model.replies = [sample(score)] * 3
        hk = self.deliver(job)
        self.assertEqual(self.reviewer.pass_once(), "voted")
        return hk

    def vote_row(self, job: str = "j1") -> dict[str, Any]:
        (row,) = self.reviewer.votes_of(job)
        return row

    def watch(self) -> dict[str, Any]:
        self.desk.tick()
        self.desk.wait_idle()
        return {k: dict(v) for k, v in self.desk.rejudges.items()}


class TestRejudge(_RejudgeRig):
    def test_the_review_is_taken_again_and_the_new_vote_replaces_the_old(self) -> None:
        self.assertEqual(self.reviewer.mode, "shadow", "mainnet's mode")
        hk = self.voted(score=1)
        old = self.vote_row()
        row = self.reviewer.kv.get("review", "j1")
        queued = row["queued_ms"]
        self.clock.t += 3600
        out = self.desk.rejudge("j1", REASON)
        self.assertEqual((out["state"], out["reason"], out["hotkey"]), ("judging", REASON, hk))
        self.assertEqual((out["old"]["score"], out["old"]["value"]), (1, 0.3))
        self.assertEqual(out["old"]["sig"], old["sig"])
        self.assertEqual(self.p.rejudged, [("j1", {"reason": REASON})], "the platform forgot it")
        row = self.reviewer.kv.get("review", "j1")
        now = self.desk.now_ms()
        self.assertEqual(
            {k: row[k] for k in ("state", "tries", "next_ms", "again_ms")},
            {"state": "pending", "tries": 0, "next_ms": now, "again_ms": now},
        )
        self.assertEqual(row["queued_ms"], queued, "the delivery's time: the window is the job's")
        self.assertNotIn("done_ms", row)
        # the old vote stands until the new one is in
        self.assertEqual(self.vote_row()["sig"], old["sig"])
        self.assertEqual(self.watch()["j1"]["state"], "judging")
        self.model.replies = [sample(3)] * 3
        self.assertEqual(self.reviewer.pass_once(), "voted")
        new = self.vote_row()
        self.assertNotEqual(new["sig"], old["sig"])
        self.assertTrue(verify_vote(new))
        self.assertEqual(self.reviewer.standing_of("j1"), {"V": 1.0, "count": 1}, "replaced")
        self.assertEqual(self.p.votes_sent[-1], ("j1", {**self.p.votes_sent[-1][1], "score": 3}))
        self.assertEqual(self.p.votes_sent[-1][1]["count"], 1)
        rec = self.watch()["j1"]
        self.assertEqual(rec["state"], "done")
        self.assertEqual(
            (rec["old"]["score"], rec["new"]["score"], rec["new"]["value"]), (1, 3, 1.0)
        )
        self.assertEqual(rec["new"]["sig"], new["sig"])
        # the vote scored nothing, before or after
        self.assertEqual(self.ledger.outcomes[-1].s, 0.5)
        self.assertTrue(any('"event":"rejudge"' in x and '"step":"asked"' in x for x in self.logs))
        self.assertTrue(any('"step":"voted"' in x for x in self.logs))
        self.assertTrue(any("rejudged 1/3 -> 3/3" in x for x in self.logs))

    def test_its_bundle_is_waited_for_from_the_rejudge_not_from_the_delivery(self) -> None:
        self.voted()
        self.clock.t += 2 * 86_400  # past BUNDLE_WAIT_S from the delivery
        self.desk.rejudge("j1", REASON)
        self.p.not_ready = 3
        for _ in range(3):
            self.assertEqual(self.reviewer.pass_once(), "pending")
            row = self.reviewer.kv.get("review", "j1")
            self.assertEqual(row["tries"], 0, "a bundle being made again is not a failed try")
            self.clock.t = row["next_ms"] / 1000
        self.assertEqual(self.reviewer.pass_once(), "voted")
        self.assertEqual(self.watch()["j1"]["state"], "done")

    def test_a_finding_of_the_old_vote_is_dropped_here(self) -> None:
        failing = (derive_reply(), look_reply(1, verdicts=("fails", "ok", "ok", "ok", "ok")))
        self.model.replies = [failing] * 3
        self.deliver()
        self.assertEqual(self.reviewer.pass_once(), "voted")
        self.assertEqual(len(self.p.findings), 1)
        self.assertIsNotNone(self.reviewer.kv.get("finding", "j1"))
        self.desk.rejudge("j1", REASON)
        self.assertIsNone(self.reviewer.kv.get("finding", "j1"), "the platform dropped its own")
        self.model.replies = [sample(2)] * 3
        self.reviewer.pass_once()
        self.assertEqual(len(self.p.findings), 1, "the new vote found nothing")

    def test_a_review_dropped_ends_it_failed_and_the_old_vote_stands(self) -> None:
        self.voted(score=1)
        old = self.vote_row()
        self.desk.rejudge("j1", REASON)
        self.p.not_ready, self.p.not_ready_state = 100, "failed"
        for _ in range(10):
            self.reviewer.pass_once()
            row = self.reviewer.kv.get("review", "j1")
            if row["state"] != "pending":
                break
            self.clock.t = row["next_ms"] / 1000
        self.assertEqual(row["state"], "failed")
        rec = self.watch()["j1"]
        self.assertEqual(rec["state"], "failed")
        self.assertIn("bundle failed", rec["why"])
        self.assertNotIn("new", rec)
        self.assertEqual(self.vote_row()["sig"], old["sig"])
        self.assertTrue(any("ALERT" in x and "rejudge failed" in x for x in self.logs))


class TestRefusalsAndIdempotency(_RejudgeRig):
    def test_asked_again_while_pending_it_answers_the_same_record(self) -> None:
        self.voted()
        first = self.desk.rejudge("j1", REASON)
        self.clock.t += 60
        again = self.desk.rejudge("j1", "another reason")
        self.assertTrue(again["again"])
        self.assertEqual((again["reason"], again["asked_ms"]), (REASON, first["asked_ms"]))
        self.assertEqual(len(self.p.rejudged), 1, "the platform is asked once")
        self.assertEqual(self.reviewer.kv.get("review", "j1")["again_ms"], first["asked_ms"])
        self.reviewer.pass_once()
        self.assertEqual(self.watch()["j1"]["state"], "done")
        self.assertEqual(self.watch()["j1"]["asked_ms"], first["asked_ms"], "recorded once")
        # ended, it may be asked again: a new record, the ended one kept
        self.clock.t += 60
        out = self.desk.rejudge("j1", "once more")
        self.assertEqual((out["state"], out["reason"]), ("judging", "once more"))
        self.assertEqual([e["state"] for e in out["earlier"]], ["done"])
        self.assertEqual(out["old"]["sig"], self.desk.rejudges["j1"]["earlier"][0]["new"]["sig"])

    def test_the_refusals_change_nothing(self) -> None:
        with self.assertRaises(DeskError) as e:
            self.desk.rejudge("j1", "")
        self.assertEqual(e.exception.status, 400)
        self.deliver()
        with self.assertRaises(DeskError) as e:
            self.desk.rejudge("j1", REASON)
        self.assertEqual((e.exception.status, e.exception.code), (404, "no_vote"))
        self.reviewer.pass_once()
        before = dict(self.reviewer.kv.get("review", "j1"))
        for exc, status, code in (
            (PlatformError("not einstein's", 409, "not_einstein"), 409, "not_einstein"),
            (PlatformError("no review", 409, "no_review"), 409, "no_review"),
            (PlatformError("unreachable", 0, ours=True), 502, "platform"),
            (PlatformError("down", 503, "down"), 502, "platform"),
        ):
            self.p.refuse = exc
            with self.assertRaises(DeskError) as e:
                self.desk.rejudge("j1", REASON)
            self.assertEqual((e.exception.status, e.exception.code), (status, code), exc)
        self.p.refuse = None
        self.assertEqual(self.reviewer.kv.get("review", "j1"), before, "the review untouched")
        self.desk.overrides["j1"] = {"job": "j1", "state": "done"}
        with self.assertRaises(DeskError) as e:
            self.desk.rejudge("j1", REASON)
        self.assertEqual((e.exception.status, e.exception.code), (409, "overridden"))
        del self.desk.overrides["j1"]
        self.reviewer.mode = "off"
        with self.assertRaises(DeskError) as e:
            self.desk.rejudge("j1", REASON)
        self.assertEqual((e.exception.status, e.exception.code), (409, "no_judge"))
        self.reviewer.mode = "shadow"
        self.assertEqual(self.desk.rejudges, {})
        self.assertEqual(self.p.rejudged, [])

    def test_a_delivery_past_the_scoring_window_is_refused(self) -> None:
        self.voted()
        self.clock.t += WINDOW_H * 3600 + 60
        with self.assertRaises(DeskError) as e:
            self.desk.rejudge("j1", REASON)
        self.assertEqual((e.exception.status, e.exception.code), (409, "not_again"))
        self.assertIn("scoring window", str(e.exception))
        self.assertEqual(self.p.rejudged, [], "the platform was not asked")


class TestPublished(_RejudgeRig):
    def report(self, at_s: float) -> dict[str, Any]:
        self.clock.t = at_s
        now = self.desk.now_ms()
        recent = [o.job for o in self.ledger.outcomes]
        votes = self.reviewer.report(recent)
        rejudged = self.desk.rejudged_report(recent)
        if rejudged:
            votes["rejudged"] = rejudged
        tmp = Path(self.tmp.name) / f"r{int(at_s)}"
        ledger = Ledger(report_dir=tmp, hour_ms=HOUR_MS)
        for o in self.ledger.outcomes:
            ledger.add(o)
        rep = ledger.report(
            now,
            {A: 1, B: 2, C: 3},
            owner_hotkey=C,
            admitted=[A, B],
            reachable=[A, B],
            eligible=[A, B],
            votes=votes,
        )
        return json.loads((tmp / f"hour-{rep['hour']}.json").read_text())

    def test_each_report_publishes_the_vote_that_stood_and_recomputes(self) -> None:
        self.voted(score=1)
        before = self.report(self.clock.t + 60)
        self.desk.rejudge("j1", REASON)
        pending = self.report(self.clock.t + 60)
        self.model.replies = [sample(3)] * 3
        self.reviewer.pass_once()
        self.watch()
        after = self.report(self.clock.t + 3600)
        old, new = before["votes"]["items"], after["votes"]["items"]
        self.assertEqual([i["job"] for i in old], ["j1"])
        self.assertEqual([i["job"] for i in new], ["j1"], "one vote per job: replaced")
        self.assertEqual((old[0]["value"], new[0]["value"]), (0.3, 1.0))
        self.assertEqual(after["votes"]["per_job"]["j1"], {"V": 1.0, "count": 1})
        self.assertNotIn("rejudged", before["votes"])
        self.assertEqual(pending["votes"]["rejudged"][0]["state"], "judging")
        self.assertEqual(pending["votes"]["items"][0]["sig"], old[0]["sig"], "the old one stands")
        (rec,) = after["votes"]["rejudged"]
        self.assertEqual((rec["job"], rec["reason"], rec["state"]), ("j1", REASON, "done"))
        self.assertEqual((rec["old"]["sig"], rec["new"]["sig"]), (old[0]["sig"], new[0]["sig"]))
        self.assertEqual((rec["old"]["score"], rec["new"]["score"]), (1, 3))
        for rep in (before, pending, after):
            again = recompute(rep)
            self.assertEqual((again["mismatches"], again["differences"]), ([], []))
            self.assertTrue(again["matches_published"])
            self.assertEqual(check_votes(rep["votes"]), [], "each vote verifies on its own")
        # the vote scores nothing: the job's points and the weights are the same before and after
        self.assertEqual(
            [(r["job"], r["s"], r["w"]) for r in before["jobs"]],
            [(r["job"], r["s"], r["w"]) for r in after["jobs"]],
        )
        self.assertEqual(before["vector"], after["vector"])


class TestRouteAndCli(_RejudgeRig):
    def test_the_route_takes_the_operators_token_only(self) -> None:
        self.voted()
        server = serve(
            self.desk,
            "127.0.0.1",
            0,
            token=TOKEN,
            validator_hotkey=VALIDATOR.ss58_address,
            verify=btauth.verify,
            close_hour=lambda: None,
        )
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_address[1]}/v1/operator/rejudge"

        def post(body: dict[str, Any], token: str | None) -> tuple[int, dict[str, Any]]:
            headers = {"Content-Type": "application/json"}
            if token:
                headers["Authorization"] = f"Bearer {token}"
            req = urllib.request.Request(
                url, data=json.dumps(body).encode(), headers=headers, method="POST"
            )
            try:
                with urllib.request.urlopen(req, timeout=10) as r:  # noqa: S310
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read() or b"{}")

        body = {"job": "j1", "reason": REASON}
        self.assertEqual(post(body, None)[0], 401)
        self.assertEqual(post(body, "x" * 32)[0], 401)
        self.assertEqual(self.desk.rejudges, {}, "a refused caller changed nothing")
        self.assertEqual(post({"job": "j1"}, TOKEN)[0], 400)
        code, out = post({"job": "nothing", "reason": REASON}, TOKEN)
        self.assertEqual((code, out.get("code")), (404, "no_vote"))
        code, out = post(body, TOKEN)
        self.assertEqual((code, out["state"], out["old"]["score"]), (200, "judging", 1))
        code, out = post(body, TOKEN)
        self.assertEqual((code, out["again"]), (200, True))

    def test_the_operator_cli(self) -> None:
        tok = Path(self.tmp.name) / "token"
        tok.write_text(TOKEN)
        tok.chmod(0o600)
        with mock.patch.object(onboarding, "call", return_value=(200, {"state": "judging"})) as c:
            code = onboarding.main(["--token-file", str(tok), "rejudge", "j1", "--reason", REASON])
        self.assertEqual(code, 0)
        self.assertEqual(
            c.call_args.args[2:], ("POST", "/v1/operator/rejudge", {"job": "j1", "reason": REASON})
        )
        answers = [(200, {"state": "judging"}), (409, {"code": "not_again"})]
        with mock.patch.object(onboarding, "call", side_effect=answers) as c:
            code = onboarding.main(
                ["--token-file", str(tok), "rejudge", "j1", "j2", "j1", "--reason", REASON]
            )
        self.assertEqual(code, 1, "one refused: said, the others still asked")
        self.assertEqual([x.args[4]["job"] for x in c.call_args_list], ["j1", "j2"])
        with self.assertRaises(SystemExit):
            onboarding.main(["--token-file", str(tok), "rejudge", "j1"])


class TestRestart(_RejudgeRig):
    def boot(self, store: Store) -> Desk:
        desk = Desk(
            self.p,
            Ledger(store=store, hour_ms=HOUR_MS),
            registered=lambda: [A, B, C],
            clock=self.clock,
            rng=random.Random(5),  # noqa: S311 -- a test's seed
            store=store,
        )
        self.addCleanup(desk.stop)
        return desk

    def test_the_record_and_the_reset_review_survive_a_restart(self) -> None:
        store = Store(Path(self.tmp.name) / "s.sqlite3")
        self.addCleanup(store.close)
        desk = self.boot(store)
        reviewer = Reviewer(
            self.p,
            FakeModel([sample(1)] * 3),
            me=VALIDATOR.ss58_address,
            signer=VALIDATOR,
            clock=self.clock,
            store=store,
        )
        desk.reviewer = reviewer
        reviewer.enqueue("j9", A)
        self.assertEqual(reviewer.pass_once(), "voted")
        desk.rejudge("j9", REASON)
        desk.stop()
        desk = self.boot(store)
        reviewer = Reviewer(
            self.p,
            FakeModel([sample(2)] * 3),
            me=VALIDATOR.ss58_address,
            signer=VALIDATOR,
            clock=self.clock,
            store=store,
        )
        desk.reviewer = reviewer
        self.assertEqual(desk.rejudges["j9"]["state"], "judging")
        self.assertEqual(reviewer.kv.get("review", "j9")["state"], "pending")
        self.assertEqual(reviewer.pass_once(), "voted")
        desk.tick()
        desk.wait_idle()
        rec = desk.rejudges["j9"]
        self.assertEqual((rec["state"], rec["old"]["score"], rec["new"]["score"]), ("done", 1, 2))
