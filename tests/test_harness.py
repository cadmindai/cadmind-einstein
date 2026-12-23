"""The builder's session as the miner sets it up: the built-in tool it names."""

from __future__ import annotations

import argparse
import json
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from cadmind_einstein import agent_miner as am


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
        self.assertEqual(argv_of(a), ["my-agent", "--mcp", "/s/m"])


class TestThePrompt(unittest.TestCase):
    def test_the_prompt_in_one_piece_is_the_rules_and_the_job(self) -> None:
        self.assertEqual(am.PROMPT, am.RULES + am.JOB)
        self.assertNotIn("{brief}", am.RULES)
        self.assertIn("{brief}", am.JOB)

    def test_the_rules_sweep_a_part_moved_by_hand(self) -> None:
        # owner 2026-12-16: a lid or a leg checked only at its ends gets two buttons, not a slider
        rules = " ".join(am.RULES.split())
        self.assertIn("`Sweeps()` role", rules)
        self.assertIn("moves by hand", rules)

    def test_the_plan_is_written_first_where_watt_asks_for_it(self) -> None:
        # Watt language 0.33: a checked plan before the first build (W0281);
        # older projects are not asked
        rules = " ".join(am.RULES.split())
        plan = rules.index("0. Where Watt asks for the plan (W0281")
        self.assertLess(plan, rules.index("1. First write DESIGN-NOTES.md"))
        for said in (
            "write spec/plan.toml first, before any other file",
            "brief/useless-if.toml when that file is there",
            "`declined` with the reason the client will read",
            "`[unknown.<id>]`",
            "`[budget.<id>]`",
            "never the figures",
            "one ask per need (W0280)",
        ):
            self.assertIn(said, rules)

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


if __name__ == "__main__":
    unittest.main()
