"""The final pass is removed: its flags still parse and are ignored with one line in the log, and
after the builder's ``DONE`` the miner goes straight to its other rounds and the submit."""

from __future__ import annotations

import time
import unittest
from typing import Any

import tests.test_agent_miner as tam
from cadmind_einstein import agent_miner

NEED = ["--validator", "https://v", "--validator-hotkey", "5x", "--platform", "https://p"]
NEED += ["--state", "/s"]


class TestTheOldFlags(unittest.TestCase):
    def test_every_old_form_still_parses(self) -> None:
        for extra in (
            ["--final-pass", "on"],
            ["--final-pass", "off"],
            ["--final-pass=off"],
            ["--final-review", "on"],
            ["--final-review", "off"],
            ["--final-pass-minutes", "45"],
            ["--final-pass", "on", "--final-review", "off", "--final-pass-minutes", "30"],
        ):
            with self.subTest(extra=extra):
                a = agent_miner.parser().parse_args([*NEED, *extra])
                given = agent_miner.removed_given(a)
                named = [x.split("=", 1)[0] for x in extra]
                self.assertEqual(given, [f for f in agent_miner.REMOVED_FLAGS if f in named])
                self.assertTrue(given)

    def test_without_them_nothing_is_said(self) -> None:
        self.assertEqual(agent_miner.removed_given(agent_miner.parser().parse_args(NEED)), [])

    def test_no_pass_setting_is_left(self) -> None:
        a = agent_miner.parser().parse_args([*NEED, "--final-pass", "on"])
        for gone in ("final_pass", "final_review", "final_pass_minutes"):
            self.assertFalse(hasattr(a, gone))


class TestInTheMiner(unittest.TestCase):
    """In the miner's job: after the build come the self-review, the answers check and the
    deliverable check; the builder is told the job's own deadline; old flags are logged once."""

    run_miner = tam.TestImprovementJob.run_miner
    Got = tam.TestImprovementJob.Got

    def setUp(self) -> None:
        self.accepted: set[str] = set()

    def go(self, *extra: str) -> tuple[list[str], dict[str, int], str]:
        order: list[str] = []
        told: dict[str, int] = {}
        deadline_ms = int(time.time() * 1000) + 120 * 60 * 1000
        state = {"open": True}

        def work() -> dict[str, Any]:
            if not state["open"]:
                return {"job": None}
            return {
                "job": "j1",
                "workspace": "ws-j1",
                "brief": "a holder",
                "accepted": "j1" in self.accepted,
                "deadline_ms": deadline_ms,
                "no_questions": True,
            }

        def build(_cmd: list[str], **kw: Any) -> Any:
            told["told"], told["real"] = int(kw["deadline_ms"]), deadline_ms
            state["open"] = False
            return self.Got()

        def step(name: str, out: Any = None) -> Any:
            def run(*_a: Any, **_k: Any) -> Any:
                order.append(name)
                return out

            return run

        rounds = {
            "start_self_review": step("self_review"),
            "answers_round": step("answers", False),
            "deliverable_round": step("deliverable", 0),
        }
        code, _, said = self.run_miner(
            work, build, extra=("--max-jobs", "1", *extra), rounds=rounds
        )
        self.assertEqual(code, 0)
        return order, told, said

    def test_after_the_build_the_other_rounds_run_with_nothing_reserved(self) -> None:
        order, told, said = self.go()
        self.assertEqual(order, ["self_review", "answers", "deliverable"])
        self.assertEqual(told["real"], told["told"])
        self.assertNotIn("kept for", said)
        self.assertNotIn(agent_miner.REMOVED_NOTE, said)

    def test_old_flags_are_ignored_with_one_line(self) -> None:
        order, told, said = self.go(
            "--final-pass", "on", "--final-review", "on", "--final-pass-minutes", "45"
        )
        self.assertEqual(order, ["self_review", "answers", "deliverable"])
        self.assertEqual(told["real"], told["told"])
        self.assertEqual(said.count(agent_miner.REMOVED_NOTE), 1)
        self.assertIn(
            "final pass removed in 0.6.59; flag ignored: --final-pass, --final-review, "
            "--final-pass-minutes",
            said,
        )


if __name__ == "__main__":
    unittest.main()
