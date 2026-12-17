"""The builder's session as the miner sets it up: the built-in tool it names, and the final pass's
independent review."""

from __future__ import annotations

import argparse
import json
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from cadmind_einstein import agent_miner as am
from cadmind_einstein import final_pass as fp


def ns(**kw: object) -> argparse.Namespace:
    base: dict[str, object] = {
        "agent_command": "",
        "agent_cli": "claude",
        "model": "",
        "agent_arg": [],
    }
    base.update(kw)
    return argparse.Namespace(**base)


def argv_of(a: argparse.Namespace, **kw: Any) -> list[str]:
    return am.agent_argv(
        a, prompt="P", prompt_file=Path("/s/p"), mcp_file=Path("/s/m"), ws="w", job="j", **kw
    )


def value(argv: list[str], flag: str) -> str:
    return argv[argv.index(flag) + 1]


class TestTheBuiltinTools(unittest.TestCase):
    def test_only_the_named_builtin_tool_is_loaded(self) -> None:
        argv = argv_of(ns())
        self.assertEqual(value(argv, "--tools"), "WebSearch")
        self.assertNotIn("--agents", argv)
        denied = value(argv, "--disallowedTools").split(",")
        self.assertIn("Task", denied)
        self.assertIn("Bash", denied)
        self.assertEqual(json.loads(value(argv, "--settings")), am.ISOLATION_SETTINGS)

    def test_a_cli_without_the_flag_runs_on_the_deny_list_alone(self) -> None:
        argv = argv_of(ns(cli_without_tools=True))
        self.assertNotIn("--tools", argv)
        self.assertIn("Bash", value(argv, "--disallowedTools").split(","))

    def test_the_flag_is_looked_for_in_the_clis_own_help(self) -> None:
        def helps(text: str, code: int = 0) -> Any:
            return mock.patch.object(
                am.subprocess, "run", return_value=mock.Mock(stdout=text, returncode=code)
            )

        with helps("  --allowedTools <tools...>  x\n  --tools <tools...>  y\n"):
            self.assertFalse(am.cli_without_tools("claude"))
        with helps("  --allowedTools <tools...>  x\n"):
            self.assertTrue(am.cli_without_tools("claude"))
        with helps("usage: something else\n"):
            self.assertFalse(am.cli_without_tools("claude"))
        with mock.patch.object(am.subprocess, "run", side_effect=OSError("no such file")):
            self.assertFalse(am.cli_without_tools("claude"))

    def test_an_agent_command_is_left_as_it_is(self) -> None:
        a = ns(agent_command="my-agent --mcp {mcp_config}")
        self.assertEqual(argv_of(a, system_file=Path("/s/sys")), ["my-agent", "--mcp", "/s/m"])


class TestTheReviewersGuide(unittest.TestCase):
    def test_the_prompt_in_one_piece_is_the_rules_and_the_job(self) -> None:
        self.assertEqual(am.PROMPT, am.RULES + am.JOB)
        self.assertNotIn("{brief}", am.RULES)
        self.assertIn("{brief}", am.JOB)

    def test_the_rules_sweep_a_part_moved_by_hand(self) -> None:
        # owner 2026-12-16: a lid or a leg checked only at its ends gets two buttons, not a slider
        rules = " ".join(am.RULES.split())
        self.assertIn("`Sweeps()` role", rules)
        self.assertIn("moves by hand", rules)

    def test_the_intent_brief_starts_from_the_devices_job(self) -> None:
        # owner 2026-12-17: 0.27 intent lines were on handling only,
        # and their musts narrower than the line
        rules = " ".join(am.RULES.split())
        self.assertIn("first that it does its job as they will judge it", rules)
        self.assertIn("the must covers the whole line", rules)
        self.assertIn("never sized to pass", rules)

    def test_a_resume_keeps_the_tools(self) -> None:
        again = am.ClaudeSession("sid").resume(argv_of(ns()), "go on")
        self.assertEqual(value(again, "--tools"), "WebSearch")

    def test_a_guide_that_cannot_be_read_is_left_out(self) -> None:
        with mock.patch.object(am, "Mcp", side_effect=OSError("down")):
            self.assertEqual(am.core_guide("https://p", "k", "ws"), "")

    def test_the_guide_is_read_with_the_agents_own_tool(self) -> None:
        text = "=== watt_guide brief ===\n" + "x" * 3000
        client = mock.Mock()
        client._rpc.return_value = {"content": [{"type": "text", "text": text}]}
        with mock.patch.object(am, "Mcp", return_value=client):
            self.assertEqual(am.core_guide("https://p", "k", "ws-9"), text)
        (method, params), _ = client._rpc.call_args
        self.assertEqual(method, "tools/call")
        self.assertEqual(
            params["arguments"], {"names": ["brief", "primer", "scope"], "workspace": "ws-9"}
        )


class TestTheReviewersSession(unittest.TestCase):
    def test_it_has_no_builtin_tool_no_subagent_and_only_reading_watt_tools(self) -> None:
        argv = argv_of(ns(), role="review")
        self.assertEqual(value(argv, "--tools"), "")
        self.assertNotIn("--agents", argv)
        allowed = value(argv, "--allowedTools").split(",")
        self.assertIn("mcp__cadmind-watt__read_file", allowed)
        self.assertIn("mcp__cadmind-watt__view_image", allowed)
        for gone in ("edit_file", "delete_file", "fetch", "workspace_delete", "upload_source"):
            self.assertNotIn(f"mcp__cadmind-watt__{gone}", allowed)
        self.assertNotIn("mcp__cadmind-watt", allowed)  # never the whole server
        self.assertNotIn("WebSearch", allowed)
        self.assertEqual(json.loads(value(argv, "--settings")), am.ISOLATION_SETTINGS)
        self.assertIn("Task", value(argv, "--disallowedTools").split(","))

    def test_an_agent_command_has_no_reviewer(self) -> None:
        got = am.Build("", "", timed_out=False, cancelled=False)
        made = am.reviewer(
            ns(agent_command="x"),
            got,
            mcp_file=Path("/s/m"),
            work_dir=Path("/s"),
            system_file=None,
            ws="w",
            job="j",
            brief="b",
            watch=lambda _r: None,
        )
        self.assertIsNone(made)

    def test_the_review_is_a_new_session_told_the_brief_and_its_time(self) -> None:
        got = am.Build("", "", timed_out=False, cancelled=False)
        seen: dict[str, Any] = {}

        class Run:
            def __init__(self, argv: list[str], **kw: Any) -> None:
                seen["argv"] = argv
                self.stopped = mock.Mock(is_set=lambda: False)
                self.proc = mock.Mock(returncode=0)

            def wait(self, timeout: float) -> tuple[str, str, bool]:
                seen["timeout"] = timeout
                return "FINDING 1 | a | b | c | fails\nREVIEW DONE\n", "", False

        review = am.reviewer(
            ns(),
            got,
            mcp_file=Path("/s/m"),
            work_dir=Path("/s"),
            system_file=Path("/s/review-system-prompt.md"),
            ws="ag-1",
            job="j1",
            brief="A hook for {my} coat.",
            watch=lambda _r: None,
        )
        assert review is not None
        with mock.patch.object(am, "AgentRun", Run):
            said, stopped = review(600.0, 3_600_000)
        self.assertFalse(stopped)
        self.assertIn("FINDING 1", said)
        argv = seen["argv"]
        self.assertEqual(argv[1], "--session-id")
        self.assertNotIn("--resume", argv)
        prompt = value(argv, "-p")
        self.assertIn("A hook for {my} coat.", prompt)
        self.assertIn("`ag-1`", prompt)
        self.assertIn("10 minutes, until 01:00 UTC", prompt)
        self.assertEqual(value(argv, "--append-system-prompt-file"), "/s/review-system-prompt.md")
        self.assertIn("--- REVIEW (10 min) ---", got.record)


class Clock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


class TestTheReviewInThePass(unittest.TestCase):
    def make(self, review_says: str, *, left_min: float = 90.0) -> tuple[fp.FinalPass, dict]:
        clock = Clock()
        seen: dict[str, Any] = {"messages": [], "budgets": [], "reviews": [], "logs": []}

        def review(budget: float, end_ms: int) -> tuple[str, bool]:
            seen["reviews"].append((budget, end_ms))
            clock.t += 6 * 60
            return review_says, False

        def correct(message: str, budget: float) -> tuple[str, bool]:
            seen["messages"].append(message)
            seen["budgets"].append(budget)
            clock.t += 10 * 60
            return "fixed\nDONE sha256:bb\n", False

        rnd = fp.FinalPass(
            job="j1",
            built_text="built\nDONE sha256:aa\n",
            deadline_ms=int((clock.t + left_min * 60) * 1000),
            correct=correct,
            export=lambda: None,
            status=lambda: None,
            log=seen["logs"].append,
            cancelled=lambda: False,
            clock=clock,
            review=review,
        )
        return rnd, seen

    def test_findings_go_to_the_builder_to_check_and_fix(self) -> None:
        rnd, seen = self.make(
            "notes\nFINDING 1 | about 3 cm | a 32 mm leg does not enter | world.toml leg 29..31"
            " | fails\nFINDING 2 | take it out | no finger hole | view-+z.png | unshown\n"
            "REVIEW DONE\n"
        )
        rnd.run()
        self.assertEqual(seen["reviews"][0][0], fp.REVIEW_MAX_S)  # 35% of 45 min, capped
        (msg,) = seen["messages"]
        self.assertIn("independent reviewer", msg)
        self.assertIn("is not declared while this time remains", msg)
        self.assertIn("FINDING 1 | about 3 cm", msg)
        self.assertIn("FINDING 2 | take it out", msg)
        self.assertNotIn("notes", msg.split("FINDING 1")[0][-20:])
        self.assertIn("`## Final pass`", msg)
        self.assertNotIn("{findings}", msg)
        r = rnd.summary()
        self.assertEqual(r["review"], {"minutes": 6.0, "findings": 2, "ended": "done"})
        self.assertEqual((r["changed"], r["digest_after"]), (True, "sha256:bb"))
        self.assertIn("review 6.0 min, 2 finding(s)", rnd.line())
        # the builder's budget is what is left after the review
        self.assertEqual(seen["budgets"], [45 * 60])

    def test_no_findings_ends_the_pass_without_the_builder(self) -> None:
        rnd, seen = self.make("NO FINDINGS\nREVIEW DONE\n")
        rnd.run()
        self.assertEqual(seen["messages"], [])
        r = rnd.summary()
        self.assertEqual((r["ended"], r["changed"]), ("the review found nothing", False))
        self.assertEqual(rnd.text, "")
        self.assertIn("found nothing", rnd.line())

    def test_an_unusable_review_falls_back_to_the_builders_reread(self) -> None:
        rnd, seen = self.make("API Error: 529")
        rnd.run()
        (msg,) = seen["messages"]
        self.assertIn("Reread the brief", msg)
        self.assertEqual(rnd.summary()["review"]["ended"], "no usable answer")

    def test_too_little_time_for_a_review_goes_straight_to_the_reread(self) -> None:
        rnd, seen = self.make("FINDING 1 | a | b | c | fails", left_min=18.0)  # a 10-minute pass
        rnd.run()
        self.assertEqual(seen["reviews"], [])
        self.assertIn("Reread the brief", seen["messages"][0])
        self.assertEqual(rnd.summary()["review"]["ended"], "no time")

    def test_findings_are_bounded(self) -> None:
        many = "\n".join(f"FINDING {i} | w | f | {'e' * 2000} | fails" for i in range(1, 12))
        got = fp.findings_of(many)
        assert got is not None
        self.assertEqual(len(got), fp.MAX_FINDINGS)
        self.assertTrue(all(len(x) <= fp.MAX_FINDING_CHARS for x in got))
        self.assertEqual(fp.findings_of("NO FINDINGS\nREVIEW DONE"), [])
        self.assertIsNone(fp.findings_of("I could not open the workspace."))

    def test_the_review_can_be_turned_off(self) -> None:
        need = ["--validator", "https://v", "--validator-hotkey", "5x", "--platform", "https://p"]
        need += ["--state", "/s"]
        a = am.parser().parse_args([*need, "--final-review", "off"])
        self.assertEqual(a.final_review, "off")
        self.assertEqual(am.parser().parse_args(need).final_review, "on")


if __name__ == "__main__":
    unittest.main()
