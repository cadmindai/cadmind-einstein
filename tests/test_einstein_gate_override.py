"""The operator's gate override (docs/GATE-OVERRIDE.md): one failed job whose builder did sound
work, verified on today's Watt by the platform, judged by the normal vote and recorded as a pass
worth the judge's value; with ``deliver`` handed to the client at the operator's price.

- without ``deliver``: verified, judged, recorded; the gate failure void; nothing delivered;
- with ``deliver``: delivered after the pass is recorded, at the price asked (``none``, ``meter``);
- refused: a job that passed, no reason, no gate failure, no judge, a price without a delivery;
- the operator's token only; idempotent; published in the hourly report and recomputed from it;
- the points are the judge's value of the version (a weak one earns less), until its client speaks;
- ``force``: verified past failing checks, judged and recorded as usual, published ``forced`` with
  the error codes; never delivered (with ``deliver``, or a later ``deliver``).
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from unittest import mock

import bittensor.http_auth as btauth

from cadmind_einstein import onboarding
from cadmind_einstein.desk import DeskError
from cadmind_einstein.judge import V_MAP
from cadmind_einstein.platform import PlatformError
from cadmind_einstein.scoring import (
    HOUR_MS,
    OVERRIDE_VALUES,
    JobOutcome,
    Ledger,
    recompute,
)
from cadmind_einstein.service import serve
from tests.test_einstein import VALIDATOR, A, B
from tests.test_einstein_decline_scoring import TOKEN, _outcome, _Rig

ARGS = ("--charge", "meter")
REASON = "a Watt fault killed its builds and the guard could not finish in the job's time"
VERIFIED = {
    "state": "verified",
    "digest": "sha256:" + "ab" * 32,
    "commit": "c0mmit000001",
    "release": "rel-fixed",
    "workspace": "ag-" + "0" * 20,
    "tests": {"passed": 14, "total": 14},
}


class FakeReviewer:
    """The reviewer as the desk sees it: a queue, and the votes it recorded."""

    def __init__(self) -> None:
        self.active = True
        self.queued: list[tuple[str, str]] = []
        self.votes: dict[str, list[dict[str, Any]]] = {}
        self.kv = mock.Mock()
        self.rows: dict[str, dict[str, Any]] = {}
        self.kv.get.side_effect = lambda ns, k: self.rows.get(k) if ns == "review" else None

    def enqueue(self, job: str, hotkey: str) -> None:
        self.queued.append((job, hotkey))

    def votes_of(self, job: str) -> list[dict[str, Any]]:
        return list(self.votes.get(job, []))

    def vote(self, job: str, score: int) -> None:
        self.votes.setdefault(job, []).append(
            {
                "value": V_MAP[score],
                "samples": [{"score": score}],
                "judge": "d" * 64,
                "judge_version": "1.3f",
                "at_ms": 1,
            }
        )


class _OverrideRig(_Rig):
    def setUp(self) -> None:
        super().setUp()
        self.answers: dict[str, list[Any]] = {"verify": [], "deliver": []}
        self.calls: list[tuple[str, dict[str, Any]]] = []

        def override(job: str, body: dict[str, Any]) -> dict[str, Any]:
            self.calls.append((job, dict(body)))
            queue = self.answers[str(body["action"])]
            got = queue.pop(0) if len(queue) > 1 else queue[0]
            if isinstance(got, Exception):
                raise got
            return dict(got)

        self.p.override = override  # type: ignore[attr-defined]
        self.reviewer = FakeReviewer()
        self.desk.reviewer = self.reviewer

    def restart(self):  # type: ignore[no-untyped-def]
        desk = super().restart()
        desk.reviewer = self.reviewer
        return desk

    def failed_job(self, job: str = "a1b2c3d4e5f6", hk: str = A, kind: str = "gate") -> None:
        """A client round its builder worked and that ended failed at the gate."""
        now = self.desk.now_ms()
        self.ledger.add(_outcome(job, hk, now - HOUR_MS, kind))
        if kind == "gate":
            self.desk.failed[hk] = self.desk.failed.get(hk, 0) + 1
        self.desk.not_finished[hk] = self.desk.not_finished.get(hk, 0) + 1

    def step(self) -> dict[str, Any]:
        """One override pass, due now."""
        for rec in self.desk.overrides.values():
            rec["next_ms"] = 0
        self.tick()
        return {k: dict(v) for k, v in self.desk.overrides.items()}

    def run_to(self, job: str, state: str, steps: int = 6) -> dict[str, Any]:
        for _ in range(steps):
            rec = self.step()[job]
            if rec["state"] == state:
                return rec
        self.fail(f"override of {job} stayed {rec['state']}: {rec.get('why')}")
        return None

    def passes(self, job: str) -> list[JobOutcome]:
        return [o for o in self.ledger.outcomes if o.job == job and o.kind == "pass"]


class TestWithoutDelivery(_OverrideRig):
    def test_verified_judged_and_recorded_as_a_pass_worth_the_judges_value(self) -> None:
        self.failed_job()
        self.answers["verify"] = [{"state": "verifying"}, VERIFIED]
        out = self.desk.override("a1b2c3d4e5f6", REASON)
        self.assertEqual((out["state"], out["hotkey"], out["deliver"]), ("verify", A, False))
        self.assertEqual(self.step()["a1b2c3d4e5f6"]["state"], "verify", "still verifying")
        rec = self.step()["a1b2c3d4e5f6"]
        self.assertEqual(rec["state"], "judging")
        self.assertEqual((rec["digest"], rec["release"]), (VERIFIED["digest"], "rel-fixed"))
        self.assertEqual(self.reviewer.queued, [("a1b2c3d4e5f6", A)], "the normal vote")
        self.assertEqual(self.step()["a1b2c3d4e5f6"]["state"], "judging", "no vote yet")
        self.assertEqual(self.passes("a1b2c3d4e5f6"), [])
        self.reviewer.vote("a1b2c3d4e5f6", 2)
        rec = self.run_to("a1b2c3d4e5f6", "done")
        (o,) = self.passes("a1b2c3d4e5f6")
        self.assertEqual((o.hotkey, o.stage, o.passed), (A, "override", True))
        self.assertEqual((o.s, o.w, o.parts["event"]), (0.65, 0.65, "override"))
        self.assertEqual(
            {k: o.override[k] for k in ("reason", "score", "value", "digest", "commit", "deliver")},
            {
                "reason": REASON,
                "score": 2,
                "value": 0.65,
                "digest": VERIFIED["digest"],
                "commit": "c0mmit000001",
                "deliver": False,
            },
        )
        gate = next(o for o in self.ledger.outcomes if o.job == "a1b2c3d4e5f6" and o.kind == "gate")
        self.assertEqual(gate.void, f"operator override: {REASON}")
        self.assertEqual((gate.s, gate.w), (0.0, 0.0))
        self.assertNotIn(A, self.desk.failed, "its gate failure count is back to 0")
        self.assertNotIn(A, self.desk.not_finished)
        self.assertEqual(self.desk.delivered[A], 1)
        self.assertEqual((rec["score"], rec["points"], rec["voided"]), (2, 0.65, 1))
        self.assertNotIn("deliver", [c[1]["action"] for c in self.calls], "nothing delivered")
        self.assertTrue(any("gate override recorded" in x for x in self.logs))

    def test_a_timeout_of_the_builder_is_voided_too(self) -> None:
        self.failed_job(kind="timeout")
        self.answers["verify"] = [VERIFIED]
        self.desk.override("a1b2c3d4e5f6", REASON)
        self.step()
        self.reviewer.vote("a1b2c3d4e5f6", 3)
        self.run_to("a1b2c3d4e5f6", "done")
        timeout = next(o for o in self.ledger.outcomes if o.kind == "timeout")
        self.assertEqual(timeout.void, f"operator override: {REASON}")
        (o,) = self.passes("a1b2c3d4e5f6")
        self.assertEqual((o.s, o.w), (1.0, 1.0), "a sound design is paid fully")

    def test_a_refused_verification_records_nothing(self) -> None:
        self.failed_job()
        self.answers["verify"] = [{"state": "refused", "why": "2 of 14 tests failed"}]
        self.desk.override("a1b2c3d4e5f6", REASON)
        rec = self.step()["a1b2c3d4e5f6"]
        self.assertEqual((rec["state"], rec["why"]), ("refused", "2 of 14 tests failed"))
        self.assertEqual(self.passes("a1b2c3d4e5f6"), [])
        self.assertEqual(self.reviewer.queued, [])
        gate = next(o for o in self.ledger.outcomes if o.kind == "gate")
        self.assertEqual(gate.void, "", "the failure stands")
        self.assertTrue(any("ALERT" in x and "refused" in x for x in self.logs))

    def test_a_final_platform_refusal_ends_it_and_a_blip_is_retried(self) -> None:
        self.failed_job()
        self.answers["verify"] = [PlatformError("unreachable"), VERIFIED]
        self.desk.override("a1b2c3d4e5f6", REASON)
        rec = self.step()["a1b2c3d4e5f6"]
        self.assertEqual((rec["state"], rec["tries"]), ("verify", 1))
        self.assertEqual(self.step()["a1b2c3d4e5f6"]["state"], "judging")
        self.failed_job("other", B)
        self.answers["verify"] = [PlatformError("delivered already", 409, "already_delivered")]
        self.desk.override("other", REASON)
        self.assertEqual(self.step()["other"]["state"], "refused")

    def test_a_verification_failing_on_the_platforms_side_is_asked_again_then_given_up(
        self,
    ) -> None:
        self.failed_job()
        self.answers["verify"] = [{"state": "error", "why": "Watt unreachable"}, VERIFIED]
        self.desk.override("a1b2c3d4e5f6", REASON)
        rec = self.step()["a1b2c3d4e5f6"]
        self.assertEqual((rec["state"], rec["tries"]), ("verify", 1))
        self.assertEqual(self.step()["a1b2c3d4e5f6"]["state"], "judging")
        self.failed_job("other", B)
        self.answers["verify"] = [{"state": "error", "why": "Watt unreachable"}]
        self.desk.override("other", REASON)
        rec = self.run_to("other", "refused", steps=8)
        self.assertIn("Watt unreachable", rec["why"])

    def test_a_vote_the_reviewer_dropped_ends_it_refused(self) -> None:
        self.failed_job()
        self.answers["verify"] = [VERIFIED]
        self.desk.override("a1b2c3d4e5f6", REASON)
        self.step()
        self.reviewer.rows["a1b2c3d4e5f6"] = {"state": "failed", "why": "bundle failed"}
        rec = self.step()["a1b2c3d4e5f6"]
        self.assertEqual(rec["state"], "refused")
        self.assertIn("bundle failed", rec["why"])
        self.assertEqual(self.passes("a1b2c3d4e5f6"), [])

    def test_it_survives_a_restart(self) -> None:
        self.failed_job()
        self.answers["verify"] = [VERIFIED]
        self.desk.override("a1b2c3d4e5f6", REASON)
        self.step()
        self.restart()
        self.assertEqual(self.desk.overrides["a1b2c3d4e5f6"]["state"], "judging")
        self.reviewer.vote("a1b2c3d4e5f6", 1)
        self.run_to("a1b2c3d4e5f6", "done")
        (o,) = self.passes("a1b2c3d4e5f6")
        self.assertEqual(o.s, 0.3, "a weak design earns less")


class TestWithDelivery(_OverrideRig):
    def test_delivered_after_the_pass_at_no_price_by_default(self) -> None:
        self.failed_job()
        self.answers["verify"] = [VERIFIED]
        self.answers["deliver"] = [{"state": "delivered", "charged": 0}]
        self.desk.override("a1b2c3d4e5f6", REASON, deliver=True)
        self.step()
        self.reviewer.vote("a1b2c3d4e5f6", 3)
        rec = self.run_to("a1b2c3d4e5f6", "done")
        delivered = [c for c in self.calls if c[1]["action"] == "deliver"]
        self.assertEqual(len(delivered), 1)
        self.assertEqual(
            {k: delivered[0][1][k] for k in ("charge", "reason", "digest")},
            {"charge": "none", "reason": REASON, "digest": VERIFIED["digest"]},
        )
        self.assertEqual(rec["charged"], 0)
        (o,) = self.passes("a1b2c3d4e5f6")
        self.assertTrue(o.override["deliver"])

    def test_the_meter_price_is_passed_on(self) -> None:
        self.failed_job()
        self.answers["verify"] = [VERIFIED]
        self.answers["deliver"] = [{"state": "delivered", "charged": 332}]
        self.desk.override("a1b2c3d4e5f6", REASON, deliver=True, charge="meter")
        self.step()
        self.reviewer.vote("a1b2c3d4e5f6", 3)
        rec = self.run_to("a1b2c3d4e5f6", "done")
        self.assertEqual(rec["charged"], 332)
        self.assertEqual(
            [c[1]["charge"] for c in self.calls if c[1]["action"] == "deliver"], ["meter"]
        )

    def test_a_refused_delivery_keeps_the_pass(self) -> None:
        self.failed_job()
        self.answers["verify"] = [VERIFIED]
        self.answers["deliver"] = [PlatformError("not verified", 409, "override_not_verified")]
        self.desk.override("a1b2c3d4e5f6", REASON, deliver=True)
        self.step()
        self.reviewer.vote("a1b2c3d4e5f6", 2)
        rec = self.run_to("a1b2c3d4e5f6", "deliver-refused")
        self.assertIn("override_not_verified", rec["why"])
        self.assertEqual(len(self.passes("a1b2c3d4e5f6")), 1)
        # asked again (at another price, say): delivered then, the pass recorded once
        self.answers["deliver"] = [{"state": "delivered", "charged": 0}]
        out = self.desk.override("a1b2c3d4e5f6", REASON, deliver=True, charge="none")
        self.assertEqual(out["state"], "deliver")
        self.run_to("a1b2c3d4e5f6", "done")
        self.assertEqual(len(self.passes("a1b2c3d4e5f6")), 1)

    def test_the_clients_verdict_decides_once_it_was_delivered(self) -> None:
        self.failed_job()
        self.answers["verify"] = [VERIFIED]
        self.answers["deliver"] = [{"state": "delivered", "charged": 0}]
        self.desk.override("a1b2c3d4e5f6", REASON, deliver=True)
        self.step()
        self.reviewer.vote("a1b2c3d4e5f6", 1)
        self.run_to("a1b2c3d4e5f6", "done")
        self.assertEqual(self.passes("a1b2c3d4e5f6")[0].s, 0.3)
        self.desk.signal("a1b2c3d4e5f6", {"kind": "stars", "stars": 5})
        (o,) = self.passes("a1b2c3d4e5f6")
        self.assertEqual((o.s, o.parts["event"]), (1.0, "approved"))


class TestRefusalsAndIdempotency(_OverrideRig):
    def test_a_job_that_passed_is_refused(self) -> None:
        now = self.desk.now_ms()
        self.ledger.add(_outcome("p1", A, now - HOUR_MS, "gate"))
        self.ledger.add(_outcome("p1", B, now, "pass"))
        with self.assertRaises(DeskError) as e:
            self.desk.override("p1", REASON)
        self.assertEqual((e.exception.status, e.exception.code), (409, "already_passed"))
        self.assertEqual(self.desk.overrides, {})

    def test_the_other_refusals(self) -> None:
        self.failed_job()
        for kw, status in (
            ({"reason": ""}, 400),
            ({"reason": REASON, "charge": "meter"}, 400),
            ({"reason": REASON, "deliver": True, "charge": "half"}, 400),
        ):
            with self.assertRaises(DeskError) as e:
                self.desk.override("a1b2c3d4e5f6", **kw)
            self.assertEqual(e.exception.status, status, kw)
        with self.assertRaises(DeskError) as e:
            self.desk.override("nothing-here", REASON)
        self.assertEqual(e.exception.status, 404)
        self.ledger.add(_outcome("rej", A, self.desk.now_ms(), "reject"))
        with self.assertRaises(DeskError) as e:
            self.desk.override("rej", REASON)
        self.assertEqual(e.exception.status, 404, "a rejection is no gate failure")
        self.reviewer.active = False
        with self.assertRaises(DeskError) as e:
            self.desk.override("a1b2c3d4e5f6", REASON)
        self.assertEqual((e.exception.status, e.exception.code), (409, "no_judge"))
        self.assertEqual(self.desk.overrides, {})

    def test_asked_again_it_answers_the_same_record_and_records_once(self) -> None:
        self.failed_job()
        self.answers["verify"] = [VERIFIED]
        self.answers["deliver"] = [{"state": "delivered", "charged": 0}]
        first = self.desk.override("a1b2c3d4e5f6", REASON)
        again = self.desk.override("a1b2c3d4e5f6", "another reason")
        self.assertTrue(again["again"])
        self.assertEqual((again["reason"], again["asked_ms"]), (REASON, first["asked_ms"]))
        self.step()
        self.reviewer.vote("a1b2c3d4e5f6", 2)
        self.run_to("a1b2c3d4e5f6", "done")
        self.desk.override("a1b2c3d4e5f6", REASON)
        self.step()
        self.assertEqual(len(self.passes("a1b2c3d4e5f6")), 1)
        self.assertEqual(self.desk.delivered[A], 1)
        # a delivery asked later is handed over then, priced once
        out = self.desk.override("a1b2c3d4e5f6", REASON, deliver=True)
        self.assertEqual(out["state"], "deliver")
        self.run_to("a1b2c3d4e5f6", "done")
        self.assertEqual([c[1]["action"] for c in self.calls].count("deliver"), 1)
        with self.assertRaises(DeskError) as e:
            self.desk.override("a1b2c3d4e5f6", REASON, deliver=True, charge="meter")
        self.assertEqual(e.exception.status, 409)
        self.assertEqual(len(self.passes("a1b2c3d4e5f6")), 1)

    def test_the_route_takes_the_operators_token_only(self) -> None:
        self.failed_job()
        self.answers["verify"] = [{"state": "verifying"}]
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
        url = f"http://127.0.0.1:{server.server_address[1]}/v1/operator/override"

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

        body = {"job": "a1b2c3d4e5f6", "reason": REASON}
        self.assertEqual(post(body, None)[0], 401)
        self.assertEqual(post(body, "x" * 32)[0], 401)
        self.assertEqual(self.desk.overrides, {}, "a refused caller changed nothing")
        self.assertEqual(post({**body, "deliver": "yes"}, TOKEN)[0], 400)
        code, out = post({**body, "deliver": True}, TOKEN)
        self.assertEqual((code, out["state"], out["deliver"]), (200, "verify", True))

    def test_the_operator_cli(self) -> None:
        tok = Path(self.tmp.name) / "token"
        tok.write_text(TOKEN)
        tok.chmod(0o600)
        with mock.patch.object(onboarding, "call", return_value=(200, {"state": "verify"})) as call:
            code = onboarding.main(
                ["--token-file", str(tok), "override", "a1b2c3d4e5f6", "--reason", REASON]
            )
        self.assertEqual(code, 0)
        self.assertEqual(
            call.call_args.args[2:],
            (
                "POST",
                "/v1/operator/override",
                {"job": "a1b2c3d4e5f6", "reason": REASON, "deliver": False, "charge": "none"},
            ),
        )
        with mock.patch.object(onboarding, "call", return_value=(200, {})) as call:
            onboarding.main(
                [
                    *("--token-file", str(tok), "override", "j"),
                    *("--reason", "r", "--deliver"),
                    *ARGS,
                ]
            )
        self.assertEqual(call.call_args.args[4]["charge"], "meter")
        with self.assertRaises(SystemExit):
            onboarding.main(
                ["--token-file", str(tok), "override", "j", "--reason", "r", "--charge", "meter"]
            )


FORCED = {**VERIFIED, "forced": True, "errors": ["W0812", "W0746", "W0812"]}


class TestForced(_OverrideRig):
    def test_forced_it_is_verified_past_its_errors_judged_and_recorded_as_forced(self) -> None:
        self.failed_job()
        self.answers["verify"] = [FORCED]
        out = self.desk.override("a1b2c3d4e5f6", REASON, force=True)
        self.assertEqual((out["state"], out["force"], out["deliver"]), ("verify", True, False))
        rec = self.step()["a1b2c3d4e5f6"]
        self.assertEqual(self.calls[-1][1]["force"], True, "the platform is asked to force it")
        self.assertEqual((rec["state"], rec["forced"]), ("judging", True))
        self.assertEqual(rec["errors"], ["W0746", "W0812"])
        self.assertEqual(self.reviewer.queued, [("a1b2c3d4e5f6", A)], "the normal vote")
        self.reviewer.vote("a1b2c3d4e5f6", 2)
        rec = self.run_to("a1b2c3d4e5f6", "done")
        (o,) = self.passes("a1b2c3d4e5f6")
        self.assertEqual((o.s, o.w, o.parts["event"]), (0.65, 0.65, "override"))
        self.assertEqual(
            {k: o.override[k] for k in ("forced", "errors", "score", "value", "deliver")},
            {
                "forced": True,
                "errors": ["W0746", "W0812"],
                "score": 2,
                "value": 0.65,
                "deliver": False,
            },
        )
        gate = next(o for o in self.ledger.outcomes if o.job == "a1b2c3d4e5f6" and o.kind == "gate")
        self.assertEqual(gate.void, f"operator override: {REASON}")
        self.assertNotIn("deliver", [c[1]["action"] for c in self.calls])
        self.assertTrue(any('"forced":true' in x for x in self.logs))
        # a later delivery of it is refused: never handed to a client
        with self.assertRaises(DeskError) as e:
            self.desk.override("a1b2c3d4e5f6", REASON, deliver=True)
        self.assertEqual((e.exception.status, e.exception.code), (409, "forced"))
        self.assertEqual(self.desk.overrides["a1b2c3d4e5f6"]["state"], "done")
        self.assertFalse(self.desk.overrides["a1b2c3d4e5f6"]["deliver"])
        self.step()
        self.assertNotIn("deliver", [c[1]["action"] for c in self.calls])
        self.assertEqual(len(self.passes("a1b2c3d4e5f6")), 1)

    def test_forced_with_only_failing_tests_never_reads_clean(self) -> None:
        self.failed_job()
        only_tests = {
            **VERIFIED,
            "forced": True,
            "errors": [],
            "tests": {"passed": 12, "total": 14, "failed": ["t_b", "t_a"]},
        }
        self.answers["verify"] = [only_tests]
        self.desk.override("a1b2c3d4e5f6", REASON, force=True)
        rec = self.step()["a1b2c3d4e5f6"]
        self.assertEqual((rec["errors"], rec["failed_tests"]), ([], ["t_a", "t_b"]))
        self.reviewer.vote("a1b2c3d4e5f6", 1)
        self.run_to("a1b2c3d4e5f6", "done")
        (o,) = self.passes("a1b2c3d4e5f6")
        self.assertEqual(
            {k: o.override[k] for k in ("forced", "errors", "failed_tests")},
            {"forced": True, "errors": [], "failed_tests": ["t_a", "t_b"]},
        )

    def test_force_with_deliver_is_refused(self) -> None:
        self.failed_job()
        for charge in ("none", "meter"):
            with self.assertRaises(DeskError) as e:
                self.desk.override("a1b2c3d4e5f6", REASON, deliver=True, charge=charge, force=True)
            self.assertEqual(e.exception.status, 400)
            self.assertIn("never delivered", str(e.exception))
        with self.assertRaises(DeskError):
            self.desk.override("a1b2c3d4e5f6", "", force=True)
        self.assertEqual(self.desk.overrides, {})

    def test_a_later_deliver_while_it_is_judged_is_refused_too(self) -> None:
        self.failed_job()
        self.answers["verify"] = [FORCED]
        self.desk.override("a1b2c3d4e5f6", REASON, force=True)
        self.step()
        with self.assertRaises(DeskError) as e:
            self.desk.override("a1b2c3d4e5f6", REASON, deliver=True)
        self.assertEqual(e.exception.status, 409)
        self.reviewer.vote("a1b2c3d4e5f6", 3)
        self.assertEqual(self.run_to("a1b2c3d4e5f6", "done")["deliver"], False)

    def test_forced_over_an_unforced_refusal_it_is_verified_again(self) -> None:
        self.failed_job()
        self.answers["verify"] = [{"state": "refused", "why": "the report found errors: W0746"}]
        self.desk.override("a1b2c3d4e5f6", REASON)
        self.assertEqual(self.step()["a1b2c3d4e5f6"]["state"], "refused")
        self.assertNotIn("force", self.calls[-1][1], "an unforced ask is not forced")
        again = self.desk.override("a1b2c3d4e5f6", REASON)
        self.assertEqual(again["state"], "refused", "unforced, a refusal stands")
        self.answers["verify"] = [FORCED]
        out = self.desk.override("a1b2c3d4e5f6", "paid past W0746 and W0812", force=True)
        self.assertEqual((out["state"], out["force"]), ("verify", True))
        self.assertEqual(out["reason"], "paid past W0746 and W0812")
        rec = self.step()["a1b2c3d4e5f6"]
        self.assertEqual((rec["state"], self.calls[-1][1]["force"]), ("judging", True))
        self.reviewer.vote("a1b2c3d4e5f6", 1)
        self.run_to("a1b2c3d4e5f6", "done")
        (o,) = self.passes("a1b2c3d4e5f6")
        self.assertEqual((o.s, o.override["forced"]), (0.3, True))
        self.assertEqual(o.override["reason"], "paid past W0746 and W0812")

    def test_forced_nothing_built_is_refused_and_records_nothing(self) -> None:
        self.failed_job()
        self.answers["verify"] = [
            {"state": "refused", "why": "nothing built for the judge: watt build did not finish"}
        ]
        self.desk.override("a1b2c3d4e5f6", REASON, force=True)
        rec = self.step()["a1b2c3d4e5f6"]
        self.assertEqual(rec["state"], "refused")
        self.assertIn("nothing built", rec["why"])
        self.assertEqual(self.passes("a1b2c3d4e5f6"), [])
        self.assertEqual(self.desk.override("a1b2c3d4e5f6", REASON, force=True)["state"], "refused")

    def test_unforced_it_is_never_paid_as_forced(self) -> None:
        self.failed_job()
        self.answers["verify"] = [FORCED]
        self.desk.override("a1b2c3d4e5f6", REASON)
        rec = self.step()["a1b2c3d4e5f6"]
        self.assertEqual(rec["state"], "refused")
        self.assertEqual(self.reviewer.queued, [])
        self.failed_job("other", B)
        self.answers["verify"] = [VERIFIED]
        self.desk.override("other", REASON)
        self.step()
        self.reviewer.vote("other", 3)
        self.run_to("other", "done")
        (o,) = self.passes("other")
        self.assertNotIn("forced", o.override)
        self.assertNotIn("errors", o.override)
        # forced, but verified clean: nothing was paid past
        self.failed_job("clean", B)
        self.desk.override("clean", REASON, force=True)
        self.step()
        self.reviewer.vote("clean", 3)
        self.run_to("clean", "done")
        (o,) = self.passes("clean")
        self.assertNotIn("forced", o.override)

    def test_the_cli_and_the_route_carry_force(self) -> None:
        tok = Path(self.tmp.name) / "token"
        tok.write_text(TOKEN)
        tok.chmod(0o600)
        with mock.patch.object(onboarding, "call", return_value=(200, {})) as call:
            onboarding.main(["--token-file", str(tok), "override", "j", "--reason", "r", "--force"])
        self.assertEqual(
            call.call_args.args[4],
            {"job": "j", "reason": "r", "deliver": False, "charge": "none", "force": True},
        )
        with mock.patch.object(onboarding, "call") as call, self.assertRaises(SystemExit):
            onboarding.main(
                [
                    *("--token-file", str(tok), "override", "j"),
                    *("--reason", "r", "--force", "--deliver"),
                ]
            )
        call.assert_not_called()
        self.failed_job()
        self.answers["verify"] = [{"state": "verifying"}]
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
        url = f"http://127.0.0.1:{server.server_address[1]}/v1/operator/override"

        def post(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            req = urllib.request.Request(
                url,
                data=json.dumps(body).encode(),
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {TOKEN}"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=10) as r:  # noqa: S310
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read() or b"{}")

        body = {"job": "a1b2c3d4e5f6", "reason": REASON}
        self.assertEqual(post({**body, "force": "yes"})[0], 400)
        self.assertEqual(post({**body, "force": True, "deliver": True})[0], 400)
        self.assertEqual(self.desk.overrides, {})
        code, out = post({**body, "force": True})
        self.assertEqual((code, out["state"], out["force"]), (200, "verify", True))


class TestPublished(_OverrideRig):
    def test_the_report_publishes_it_and_recompute_agrees(self) -> None:
        self.failed_job()
        self.answers["verify"] = [VERIFIED]
        self.desk.override("a1b2c3d4e5f6", REASON)
        self.step()
        self.reviewer.vote("a1b2c3d4e5f6", 1)
        self.run_to("a1b2c3d4e5f6", "done")
        tmp = Path(self.tmp.name) / "reports"
        ledger = Ledger(report_dir=tmp)
        for o in self.ledger.outcomes:
            ledger.add(
                JobOutcome(**{k: v for k, v in o.__dict__.items() if k not in ("s", "w", "parts")})
            )
        now = self.desk.now_ms()
        rep = ledger.report(now, {A: 1}, owner_hotkey=B, admitted=[A], reachable=[A], eligible=[A])
        rows = [r for r in rep["jobs"] if r["job"] == "a1b2c3d4e5f6"]
        passed = next(r for r in rows if r["kind"] == "pass")
        failed = next(r for r in rows if r["kind"] == "gate")
        self.assertEqual((passed["stage"], passed["override"]["reason"]), ("override", REASON))
        self.assertEqual((passed["override"]["score"], passed["s"], passed["w"]), (1, 0.3, 0.3))
        self.assertEqual(failed["void"], f"operator override: {REASON}")
        self.assertEqual(rep["constants"]["override"], {"0": 0.0, "1": 0.3, "2": 0.65, "3": 1.0})
        self.assertTrue(any(c["event"] == "override" for c in rep["changes"]))
        again = recompute(json.loads((tmp / f"hour-{rep['hour']}.json").read_text()))
        self.assertEqual((again["mismatches"], again["differences"]), ([], []))
        self.assertTrue(again["matches_published"])
        # a published row whose score is changed recomputes to other points: caught
        tampered = json.loads((tmp / f"hour-{rep['hour']}.json").read_text())
        row = next(r for r in tampered["jobs"] if r["kind"] == "pass")
        row["override"]["score"] = 3
        self.assertNotEqual(recompute(tampered)["mismatches"], [])
        self.assertTrue(any('"event":"override"' in x for x in self.logs))

    def test_a_forced_pass_is_published_as_forced_and_recomputes(self) -> None:
        self.failed_job()
        self.answers["verify"] = [FORCED]
        self.desk.override("a1b2c3d4e5f6", REASON, force=True)
        self.step()
        self.reviewer.vote("a1b2c3d4e5f6", 2)
        self.run_to("a1b2c3d4e5f6", "done")
        tmp = Path(self.tmp.name) / "reports"
        ledger = Ledger(report_dir=tmp)
        for o in self.ledger.outcomes:
            ledger.add(
                JobOutcome(**{k: v for k, v in o.__dict__.items() if k not in ("s", "w", "parts")})
            )
        rep = ledger.report(
            self.desk.now_ms(), {A: 1}, owner_hotkey=B, admitted=[A], reachable=[A], eligible=[A]
        )
        passed = next(r for r in rep["jobs"] if r["job"] == "a1b2c3d4e5f6" and r["kind"] == "pass")
        self.assertEqual(
            (passed["override"]["forced"], passed["override"]["errors"], passed["s"]),
            (True, ["W0746", "W0812"], 0.65),
        )
        again = recompute(json.loads((tmp / f"hour-{rep['hour']}.json").read_text()))
        self.assertEqual((again["mismatches"], again["differences"]), ([], []))

    def test_the_points_follow_the_judges_scale(self) -> None:
        self.assertEqual(OVERRIDE_VALUES, V_MAP)
        for score, want in ((0, 0.0), (1, 0.3), (2, 0.65), (3, 1.0)):
            o = JobOutcome(
                job="j",
                hotkey=A,
                ended_ms=HOUR_MS,
                kind="pass",
                deliverable=True,
                stage="override",
                override={"score": score},
            )
            Ledger().add(o)
            self.assertEqual((o.s, o.w), (want, want))
        o = JobOutcome(
            job="j",
            hotkey=A,
            ended_ms=HOUR_MS,
            kind="pass",
            deliverable=True,
            override={"score": "3"},
        )
        Ledger().add(o)
        self.assertEqual(o.s, 0.0, "never more than the judge gave")
