"""The reference agent miner's command line: Claude Code's CLI restricted to the Watt MCP server by
default, or any agent CLI through an argv template."""

from __future__ import annotations

import argparse
import functools
import os
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, ClassVar
from unittest import mock

from cadmind_einstein import agent_miner
from cadmind_einstein.agent_miner import (
    PROMPT,
    RESUME,
    AgentRun,
    ClaudeSession,
    agent_argv,
    build,
    dropped,
    outcome,
    session_for,
)

PROVIDER_NOTICES = (
    # job ff65246e09a5 (2026-12-08), word for word
    (
        "API Error: 402 This request's estimated maximum cost of $1.16 exceeds your available"
        " balance of $1.12. Add credits: https://example.com/topup. Try shortening the conversation"
        " or attachments, or lowering max output tokens."
    ),
    'API Error: 529 {"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}',
    "API Error: 429 rate_limit_error: This request would exceed the rate limit for your org",
    (
        'API Error: 401 {"type":"error","error":{"type":"authentication_error",'
        '"message":"invalid x-api-key"}}'
    ),
    "Credit balance is too low",
    "You\u2019ve hit your session limit \u00b7 resets 5pm",
)
"""A model provider stopping the agent, as the CLI prints it."""
DEVICE_WORDS = (
    "The shelf is overloaded past 30 kg, so the ribs are 4 mm now.",
    "The load exceeds the limit at the 402 mm rail; the error is 0.2 mm.",
)
"""A builder's own words that only look like a provider's."""


def ns(**kw: object) -> argparse.Namespace:
    base: dict[str, object] = {
        "agent_command": "",
        "agent_cli": "claude",
        "model": "",
        "agent_arg": [],
    }
    base.update(kw)
    return argparse.Namespace(**base)


class TestAgentArgv(unittest.TestCase):
    def call(self, a: argparse.Namespace) -> list[str]:
        return agent_argv(
            a,
            prompt="P",
            prompt_file=Path("/s/prompt.txt"),
            mcp_file=Path("/s/watt-mcp.json"),
            ws="ws-1",
            job="job-1",
        )

    def test_default_is_restricted_to_the_mcp_tools_and_names_no_model(self) -> None:
        argv = self.call(ns())
        self.assertEqual(argv[:3], ["claude", "-p", "P"])
        self.assertIn("--strict-mcp-config", argv)
        # the Watt tools, the local fetch tools (tests/test_fetch_mcp.py) and web search
        self.assertEqual(
            argv[argv.index("--allowedTools") + 1],
            "mcp__cadmind-watt,mcp__cadmind-fetch__fetch_to_workspace,mcp__cadmind-fetch__time_left,mcp__cadmind-fetch__research_sources,WebSearch",
        )
        self.assertNotIn("--model", argv)
        self.assertNotIn("--effort", argv)

    def test_the_parser_defaults_to_the_baseline(self) -> None:
        """Sonnet 5.5 at effort high (docs/MINER.md, "The baseline"), passed to the CLI."""
        from cadmind_einstein.agent_miner import BASELINE_EFFORT, BASELINE_MODEL

        self.assertEqual((BASELINE_MODEL, BASELINE_EFFORT), ("claude-sonnet-5-5", "high"))
        from cadmind_einstein.agent_miner import parser

        defaults = {a.dest: a.default for a in parser()._actions}
        self.assertEqual((defaults["model"], defaults["effort"]), (BASELINE_MODEL, BASELINE_EFFORT))
        argv = self.call(ns(model=BASELINE_MODEL, effort=BASELINE_EFFORT))
        self.assertEqual(argv[argv.index("--model") + 1], "claude-sonnet-5-5")
        self.assertEqual(argv[argv.index("--effort") + 1], "high")

    def test_model_and_extra_arguments_are_the_operators(self) -> None:
        argv = self.call(ns(agent_cli="/opt/bin/claude", model="m-1", agent_arg=["--verbose"]))
        self.assertEqual(argv[0], "/opt/bin/claude")
        self.assertEqual(argv[argv.index("--model") + 1], "m-1")
        self.assertEqual(argv[-1], "--verbose")

    def test_any_agent_cli_through_a_template(self) -> None:
        argv = self.call(
            ns(
                agent_command=(
                    "agent --mcp {mcp_config} --in {prompt_file} --ws {workspace} -m {model}"
                ),
                model="x",
            )
        )
        self.assertEqual(
            argv,
            [
                "agent",
                "--mcp",
                "/s/watt-mcp.json",
                "--in",
                "/s/prompt.txt",
                "--ws",
                "ws-1",
                "-m",
                "x",
            ],
        )

    def test_the_prompt_template_fills(self) -> None:
        text = PROMPT.format(
            ws="w",
            job="j",
            brief="A {braced} brief",
            minutes=30,
            deadline_utc="12:00",
            server="s",
            questions="",
            no_questions="no",
        )
        self.assertIn("A {braced} brief", text)
        self.assertIn("until 12:00 UTC", text)
        self.assertIn("time_left", text)
        self.assertIn("DONE <digest>", text)

    def test_a_change_round_is_delivered_only_when_the_whole_project_passes(self) -> None:
        said = " ".join(PROMPT.split())
        self.assertIn("is delivered only when the whole project passes `watt status`", said)
        self.assertIn("failures it inherits are part of the job", said)
        self.assertIn("your time is only what `time_left` says", said)

    def test_the_prompt_says_where_the_clients_photos_are_and_to_look_at_them(self) -> None:
        from cadmind_einstein.agent_miner import NO_QUESTIONS, QUESTIONS

        for text in (PROMPT, QUESTIONS, NO_QUESTIONS):
            self.assertIn("brief/photo-*", text)
            self.assertIn("view_image", text)

    def test_a_brief_that_names_the_clients_3d_file_adds_its_rules(self) -> None:
        """The platform ends the brief with a note naming each 3D file the client sent of a part
        they own; the prompt then says how such a file is used. The miner fetches and opens
        nothing itself: the brief goes into the prompt as it came."""
        from cadmind_einstein.agent_miner import MODELS, NO_QUESTIONS, QUESTIONS, questions_rule

        note = (
            "A bracket like mine, with a hole.\n\nThe client attached 1 3D file of a part they"
            ' already have: brief/model-1.stl (the client\'s "bracket.stl", no unit stated:'
            " millimetres assumed, and you may ask the client). They are the client's own: read"
            " and measure each with Watt's model reading, never copy one into the project or"
            " deliver it; where the client asks for a change to their part, rebuild it in Watt"
            " from what you measured."
        )
        earlier = (
            "Make the ear longer.\n\nThe 3D files sent with earlier rounds are in brief/ too"
            " (brief/model-*)."
        )
        for work in ({"brief": note}, {"brief": note, "no_questions": True}, {"brief": earlier}):
            said = " ".join(questions_rule(work, "ag-1").split())
            for must in (
                "brief/model-<n>.<step|stl|3mf>",
                "brief/model-<n>.toml",
                "`view_image` cannot open it",
                "`read_file` of it is refused",
                'kind = "model"',
                'asset = "brief/model-1.stl"',
                "no url, no sha256, no scale_check",
                "a fit value guessed while the file is there is an error",
                "(W0441)",
                "no Freeform reads it and no record's `step` names it (W0440)",
                "in the file's own coordinates",
                'rebuild = "<part id>"',
                "[[source.<id>.changed]]",
                "within 0.5 mm of their file for an STL or a 3MF, 0.1 mm for a STEP (W0443)",
                "ask for a finer export or a STEP",
                "mm or inches, as an open client decision",
            ):
                self.assertIn(must, said)
        # a job without one is told nothing of it but where a file sent mid-job arrives
        for work in (
            {"brief": "A wall hook."},
            {"brief": "A wall hook.", "no_questions": True},
            {},
        ):
            self.assertNotIn(MODELS, questions_rule(work, "ag-1"))
        for text in (QUESTIONS, NO_QUESTIONS):
            self.assertIn("brief/model-*", text)
            self.assertIn("never viewed, fetched or copied", " ".join(text.split()))
        # the whole prompt of such a job fills, the brief as it came, and stays a prompt's size
        work = {"brief": note}
        text = PROMPT.format(
            ws="w",
            job="j",
            brief=note,
            minutes=30,
            deadline_utc="12:00",
            server="s",
            questions=questions_rule(work, "w"),
            no_questions="no",
        )
        self.assertIn(note, text)
        self.assertLess(len(MODELS), 2200)
        guide = " ".join(
            (Path(__file__).resolve().parents[1] / "docs" / "MINER.md").read_text().split()
        )
        for must in (
            'asset = "brief/model-1.stl"',
            'rebuild = "bracket"',
            "[[source.client_bracket.changed]]",
            "watt measure model client_bracket",
            "`read_file` of the file is refused",
        ):
            self.assertIn(must, guide)

    def test_the_builder_is_told_to_read_the_parts_block_from_the_change_file(self) -> None:
        """The platform writes the parts the client selected in the 3D view after the client's
        words in the change file; `client_answers` gives only the words, so the builder must read
        the file itself."""
        from cadmind_einstein.agent_miner import questions_rule

        for work in ({}, {"no_questions": True}):
            said = " ".join(questions_rule(work, "ag-1").split())
            self.assertIn(
                "listing the parts the client selected in the 3D view, by their view key", said
            )
            self.assertIn("read the change file itself (`read_file` its `path`)", said)
            self.assertIn("`watt inspect` with `show: [<their keys>]` shows them", said)
        guide = " ".join(
            (Path(__file__).resolve().parents[1] / "docs" / "MINER.md").read_text().split()
        )
        self.assertIn("read the change file itself (`read_file` its `path`) for that block", guide)

    def test_a_continuation_says_its_base_and_an_unfinished_round_says_what_blocks(self) -> None:
        from cadmind_einstein.agent_miner import questions_rule

        plain = questions_rule({}, "ag-1")
        self.assertNotIn("CONTINUATION", plain)
        delivered = " ".join(
            questions_rule(
                {"continuation": True, "base": {"kind": "delivered", "workspace": "ag-ref"}},
                "ag-1",
            ).split()
        )
        self.assertIn("This is a CONTINUATION", delivered)
        self.assertIn("REVIEW/DESIGN-NOTES and `watt status`", delivered)
        self.assertIn("read-only workspace `ag-ref`", delivered)
        brief = " ".join(
            questions_rule({"continuation": True, "base": {"kind": "brief"}}, "ag-1").split()
        )
        self.assertIn("clear spec/, src/ and tests/ and build from brief/", brief)
        # no exit: the prompt asks for no UNFINISHED line, and no round that continues it
        self.assertNotIn("UNFINISHED", PROMPT)
        self.assertNotIn("continues it", PROMPT)


class TestCancelledJob(unittest.TestCase):
    def test_the_work_answer_says_when_a_job_is_gone(self) -> None:
        self.assertTrue(dropped({"job": None, "cancelled": "job-1"}, "job-1"))
        self.assertTrue(dropped({"job": "job-2"}, "job-1"))
        self.assertTrue(dropped({"job": None}, "job-1"))
        self.assertFalse(dropped({"job": "job-1"}, "job-1"))
        self.assertFalse(dropped({"error": "validator unreachable"}, "job-1"))
        self.assertFalse(dropped(None, "job-1"))

    def test_a_stopped_agent_ends_with_everything_it_started(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            marker = Path(d) / "child.pid"
            run = AgentRun(
                ["sh", "-c", f"sleep 30 & echo $! > {marker}; echo started; wait"],
                cwd=Path(d),
                stdin=None,
                grace_s=2.0,
            )
            for _ in range(100):
                if marker.exists() and marker.read_text().strip():
                    break
                time.sleep(0.05)
            t0 = time.monotonic()
            run.stop()
            out, _err, timed_out = run.wait(20)
            self.assertLess(time.monotonic() - t0, 10)
            self.assertFalse(timed_out)
            self.assertIn("started", out)
            child = int(marker.read_text())
            time.sleep(0.2)
            with self.assertRaises(ProcessLookupError):
                os.kill(child, 0)  # the agent's own children went with it

    def test_the_agent_ends_when_its_cli_exits_though_a_child_holds_its_output(self) -> None:
        """Owner 2026-11-14: a miner sat on finished jobs for 2h45 -- the CLI had ended, but a
        process it left running kept its output open, and the miner read on until its timeout."""
        with tempfile.TemporaryDirectory() as d:
            marker = Path(d) / "child.pid"
            run = AgentRun(
                ["sh", "-c", f"sleep 60 & echo $! > {marker}; echo 'DONE ag-1'; exit 0"],
                cwd=Path(d),
                stdin=None,
                grace_s=1.0,
                drain_s=0.5,
            )
            t0 = time.monotonic()
            out, _err, timed_out = run.wait(30)
            self.assertLess(time.monotonic() - t0, 10)
            self.assertFalse(timed_out)
            self.assertFalse(run.stopped.is_set())  # not a cancel: the job goes on
            self.assertIn("DONE ag-1", out)
            self.assertEqual(run.proc.returncode, 0)
            time.sleep(0.2)
            with self.assertRaises(ProcessLookupError):
                os.kill(int(marker.read_text()), 0)  # what it left running is stopped

    def test_an_agent_that_wrote_its_ending_and_hangs_is_stopped(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            run = AgentRun(
                ["sh", "-c", "echo 'DONE ag-1'; sleep 60"],
                cwd=Path(d),
                stdin=None,
                grace_s=1.0,
                drain_s=0.5,
                ended_s=0.5,
            )
            t0 = time.monotonic()
            out, _err, timed_out = run.wait(30)
            self.assertLess(time.monotonic() - t0, 10)
            self.assertFalse(timed_out)
            self.assertTrue(run.ended_early)
            self.assertFalse(run.stopped.is_set())
            self.assertIn("DONE ag-1", out)

    def test_a_working_agent_is_not_stopped_early_and_reads_its_stdin(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            run = AgentRun(
                ["sh", "-c", 'read x; sleep 1; echo "got $x"'],
                cwd=Path(d),
                stdin="hello\n",
                drain_s=0.5,
                ended_s=0.2,
            )
            out, _err, timed_out = run.wait(30)
            self.assertFalse(timed_out)
            self.assertFalse(run.ended_early)
            self.assertIn("got hello", out)

    def test_a_timeout_stops_it_too(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            run = AgentRun(["sleep", "30"], cwd=Path(d), stdin=None, grace_s=1.0)
            _out, _err, timed_out = run.wait(0.3)
            self.assertTrue(timed_out)
            self.assertTrue(run.stopped.is_set())

    def test_the_builtin_tools_are_denied(self) -> None:
        argv = agent_argv(
            ns(),
            prompt="P",
            prompt_file=Path("/s/p"),
            mcp_file=Path("/s/m"),
            ws="w",
            job="j",
        )
        denied = argv[argv.index("--disallowedTools") + 1].split(",")
        for tool in ("Bash", "Read", "Write", "Edit", "WebFetch", "Grep", "Glob"):
            self.assertIn(tool, denied)

    def test_web_search_is_allowed_and_web_fetch_is_not(self) -> None:
        """Web search runs on the model provider's side; downloads go through the fetch tool, so
        every source is stored in the project and cited."""
        argv = agent_argv(
            ns(),
            prompt="P",
            prompt_file=Path("/s/p"),
            mcp_file=Path("/s/m"),
            ws="w",
            job="j",
        )
        allowed = argv[argv.index("--allowedTools") + 1].split(",")
        denied = argv[argv.index("--disallowedTools") + 1].split(",")
        self.assertIn("WebSearch", allowed)
        self.assertNotIn("WebSearch", denied)
        self.assertIn("WebFetch", denied)
        self.assertNotIn("WebFetch", allowed)
        self.assertFalse(set(allowed) & set(denied))

    def test_the_prompt_says_to_search_the_web_for_the_fitted_products(self) -> None:
        said = " ".join(PROMPT.split())
        self.assertNotIn("ONLY", said)
        self.assertIn(
            "with the {server} MCP tools, the local `fetch_to_workspace` tool and web search. "
            "Before you build a device that must fit a named product, find that product's real "
            "geometry",
            said,
        )
        # where to look, in order; what is fetched is measured; the guide holds the detail
        order = [
            said.index("1) the maker's drawing or CAD"),
            said.index("2) a community case or body model of that product"),
            said.index("3) orthographic product renders or images, scaled against the official"),
        ]
        self.assertEqual(order, sorted(order))
        self.assertIn("measured with `watt measure model`", said)
        self.assertNotIn("without login", said)  # no model site is named (their terms)
        self.assertIn("A model or drawing you fetch is measured, never ignored:", said)
        # a drawing with no text layer is seen as a page; a zipped model is fetched as it is
        self.assertIn("looked at with `view_image` and `page` (and `crop` to zoom)", said)
        self.assertIn("a maker's model published as a zip is fetched as it is", said)
        # a standard object's sizes come from the platform's table, each with its citation
        self.assertIn("A standard object's sizes", said)
        self.assertIn("come from `lookup_standard`, each with the `from` to paste", said)
        self.assertIn("The `photos` topic of `watt_guide` says where to look", said)
        self.assertIn("the geometry of a product the device must fit is not left for later", said)
        self.assertIn(
            "A spec sheet's overall size is not enough for a part that fits around a product", said
        )
        # the client is never asked to measure it
        self.assertNotIn("calipers", said)
        self.assertNotIn("ask the client to measure", said)


class TestNoHandOver(unittest.TestCase):
    """An unfinished project earns nothing: the prompt says so, an agent that stops early with time
    left is resumed once in its session, and what it said last goes to the client as ``summary``."""

    def test_the_prompt_has_no_hand_over_and_names_the_only_endings(self) -> None:
        said = " ".join(PROMPT.split())
        self.assertNotIn("hand over early", said)
        self.assertIn("There is no hand-over: an unfinished project earns nothing.", said)
        self.assertIn(
            "When the remaining work looks too large, start its most valuable piece (one control, "
            "one hold), build it, test it, then take the next.",
            said,
        )
        self.assertIn(
            "The only endings are `DONE`, `REJECT`, `HOST_REFUSED`, or `time_left` under 5 "
            "minutes.",
            said,
        )
        msg = " ".join(RESUME.format(minutes=42).split())
        self.assertEqual(
            msg,
            "You stopped with 42 minutes left. There is no hand-over: an unfinished project "
            "earns nothing. Continue with the next most valuable piece, build it, test it, and "
            "keep going until `DONE`, `REJECT`, or `time_left` under 5 minutes.",
        )

    def test_claude_sessions_name_then_resume_the_same_session(self) -> None:
        s = ClaudeSession("sid-1")
        cmd = ["claude", "-p", "PROMPT", "--mcp-config", "m.json", "--model", "x"]
        self.assertEqual(
            s.first(cmd),
            [
                "claude",
                "--session-id",
                "sid-1",
                "-p",
                "PROMPT",
                "--mcp-config",
                "m.json",
                "--model",
                "x",
            ],
        )
        self.assertEqual(
            s.resume(cmd, "go on"),
            [
                "claude",
                "--resume",
                "sid-1",
                "-p",
                "go on",
                "--mcp-config",
                "m.json",
                "--model",
                "x",
            ],
        )
        with self.assertRaises(ValueError):
            s.resume(["agent", "--in", "f"], "go on")
        self.assertIsInstance(session_for(ns()), ClaudeSession)
        self.assertIsInstance(session_for(ns(agent_cli="/opt/bin/claude")), ClaudeSession)
        self.assertIsNone(session_for(ns(agent_command="agent --in {prompt_file}")))
        self.assertNotEqual(session_for(ns()).id, session_for(ns()).id)  # type: ignore[union-attr]

    NOW = 1_000_000.0
    CMD: ClassVar[list[str]] = ["claude", "-p", "PROMPT", "--strict-mcp-config"]

    def run_build(
        self,
        outputs: list[tuple[str, bool]],
        *,
        left_s: float,
        session: ClaudeSession | str | None = "default",
        cancelled: bool = False,
    ) -> tuple[agent_miner.Build, list[mock.Mock], list[str]]:
        """``outputs``: each run's (stdout, timed_out), in order; time is frozen at NOW and the
        deadline is ``left_s`` after it."""
        if session == "default":
            session = ClaudeSession("sid-1")
        assert not isinstance(session, str)
        runs: list[mock.Mock] = []

        def fake_run(
            argv: list[str], *, cwd: Path, stdin: str | None, env: object = None
        ) -> mock.Mock:
            out, timed_out = outputs[len(runs)]
            run = mock.Mock(argv=argv, stdin=stdin)
            run.wait.return_value = (out, "", timed_out)
            run.stopped.is_set.return_value = timed_out or cancelled
            runs.append(run)
            return run

        logs: list[str] = []
        watched: list[object] = []
        with (
            mock.patch.object(agent_miner, "AgentRun", side_effect=fake_run),
            mock.patch.object(agent_miner.time, "time", return_value=self.NOW),
        ):
            got = build(
                list(self.CMD),
                session=session,
                cwd=Path("/w"),
                stdin=None,
                timeout_s=3000,
                deadline_ms=int((self.NOW + left_s) * 1000),
                watch=watched.append,
                log=logs.append,
                job="job-1",
            )
        self.assertEqual(watched[-1], None)  # the heartbeat is told when nothing runs
        return got, runs, logs

    def test_an_agent_that_stops_early_is_resumed_in_its_session(self) -> None:
        got, runs, logs = self.run_build(
            [("Hand-over note: the rest is too large.", False), ("built more\nDONE abc123", False)],
            left_s=45 * 60,
        )
        self.assertEqual(len(runs), 2)
        self.assertEqual(runs[0].argv[:3], ["claude", "--session-id", "sid-1"])
        argv = runs[1].argv
        self.assertEqual(argv[:4], ["claude", "--resume", "sid-1", "-p"])
        self.assertTrue(argv[4].startswith("You stopped with 45 minutes left."))
        self.assertEqual(argv[5:], ["--strict-mcp-config"])
        # its timeout: the time left minus the margin
        self.assertEqual(runs[1].wait.call_args.args[0], 45 * 60 - agent_miner.RESUME_MARGIN_S)
        self.assertTrue(got.resumed)
        self.assertEqual(got.text, "built more\nDONE abc123")
        self.assertIn("--- RESUMED with 45 min left ---", got.record)
        self.assertIn("Hand-over note", got.record)
        self.assertTrue(any("resuming it" in m for m in logs))
        self.assertEqual(outcome("job-1", "ws", got.text)[1]["digest"], "abc123")

    def test_the_resumes_stop_at_their_cap(self) -> None:
        outputs = [(f"stopped {i}", False) for i in range(agent_miner.MAX_RESUMES + 1)]
        got, runs, _ = self.run_build(outputs, left_s=50 * 60)
        self.assertEqual(len(runs), agent_miner.MAX_RESUMES + 1)
        self.assertEqual(got.text, f"stopped {agent_miner.MAX_RESUMES}")
        self.assertEqual(got.runs, agent_miner.MAX_RESUMES + 1)

    def test_a_dead_session_is_replaced_and_its_empty_answer_keeps_the_earlier_words(self) -> None:
        """2026-10-21: the first run ended with no output, and `--resume` answered "No response
        requested." in 9 s; 157 Max minutes were lost. A dead session is not resumed: a new one is
        started, told of its earlier work, and an empty answer never replaces earlier words."""
        got, runs, logs = self.run_build(
            [
                ("worked a while", False),
                ("No response requested.", False),
                ("", False),
                ("built the clip\nDONE d9", False),
            ],
            left_s=90 * 60,
        )
        self.assertEqual(len(runs), 4)
        self.assertEqual(runs[1].argv[:3], ["claude", "--resume", "sid-1"])  # words: resumed
        new = runs[2].argv  # "No response requested.": a new session
        self.assertEqual(new[:2], ["claude", "--session-id"])
        self.assertNotEqual(new[2], "sid-1")
        self.assertIn("already holds the work of your earlier run", new[4])
        self.assertIn("its session answered no more", new[4])
        self.assertTrue(new[4].startswith("PROMPT"))
        third = runs[3].argv  # no output: another new session
        self.assertEqual(third[:2], ["claude", "--session-id"])
        self.assertNotEqual(third[2], new[2])
        self.assertIn("it ended with no output", third[4])
        self.assertEqual(got.text, "built the clip\nDONE d9")
        self.assertTrue(any("a new session takes over" in m for m in logs))
        got, runs, _ = self.run_build([("half done", False), ("", True)], left_s=60 * 60)
        self.assertEqual(got.text, "half done")  # the empty resumed run keeps the first run's words
        self.assertIn("--- TIMEOUT ---", got.record)
        got, runs, logs = self.run_build(
            [("You've hit your weekly limit · resets Oct 24, 9am", False)], left_s=60 * 60
        )
        self.assertEqual(len(runs), 1)  # resuming would hit the limit again
        self.assertTrue(any("the model provider stopped the agent" in m for m in logs))
        for notice in PROVIDER_NOTICES:
            got, runs, logs = self.run_build([(f"half done\n{notice}", False)], left_s=60 * 60)
            self.assertEqual(len(runs), 1, notice)
            self.assertTrue(any("the model provider stopped the agent" in m for m in logs), notice)

    def test_no_resume_after_done_or_reject_or_with_little_time_left(self) -> None:
        for text in ("work\nDONE d1", "REJECT not-capable: we cannot build engines"):
            got, runs, _ = self.run_build([(text, False)], left_s=60 * 60)
            self.assertEqual(len(runs), 1, text)
            self.assertFalse(got.resumed)
        got, runs, logs = self.run_build([("stopped", False)], left_s=9 * 60)
        self.assertEqual(len(runs), 1)
        self.assertEqual(logs, [])

    def test_a_host_refusal_is_never_resumed_and_is_reported(self) -> None:
        """An assembly round (2026-11-06): every guard run's result was refused by the host; the
        builder said so, was resumed three times (38 minutes) on a block only the platform could
        clear, then wrote DONE on an undeliverable digest."""
        text = (
            "Every guard run ends with its result refused by the platform.\n"
            "HOST_REFUSED subprojects/x/.watt/source-text/41d2.json: a remote run writes only "
            "build/ and .watt/\n"
        )
        got, runs, _ = self.run_build([(text, False)], left_s=90 * 60)
        self.assertEqual(len(runs), 1)  # 90 minutes left: not resumed
        self.assertFalse(got.resumed)
        kind, body = outcome("job-1", "ws-1", got.text)
        self.assertEqual(kind, "submit")
        self.assertEqual(body["digest"], "")
        self.assertEqual(
            body["host_refused"],
            {
                "code": "host_refused",
                "why": "subprojects/x/.watt/source-text/41d2.json: a remote run writes only "
                "build/ and .watt/",
            },
        )
        self.assertEqual(
            body["summary"], "Every guard run ends with its result refused by the platform."
        )
        bare = outcome("j", "w", "HOST_REFUSED\n")[1]["host_refused"]
        self.assertEqual(bare["why"], agent_miner.HOST_WHY)
        self.assertNotIn("host_refused", outcome("j", "w", "work\nDONE d1")[1])
        # the rule is in the prompt
        said = " ".join(PROMPT.split())
        self.assertIn("A `watt` answer with `host_refused` is the platform refusing", said)
        self.assertIn("`HOST_REFUSED <the why it gave>`", said)

    def test_no_resume_after_a_timeout_or_a_cancelled_job(self) -> None:
        got, runs, _ = self.run_build([("partial", True)], left_s=30 * 60)
        self.assertEqual(len(runs), 1)
        self.assertTrue(got.timed_out)
        got, runs, _ = self.run_build([("partial", False)], left_s=30 * 60, cancelled=True)
        self.assertEqual(len(runs), 1)
        self.assertTrue(got.cancelled)

    def test_an_agent_command_cli_is_not_resumed_and_says_so(self) -> None:
        got, runs, logs = self.run_build([("stopped", False)], left_s=40 * 60, session=None)
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0].argv, self.CMD)  # no session flags for another CLI
        self.assertFalse(got.resumed)
        self.assertEqual(len(logs), 1)
        self.assertIn("cannot resume", logs[0])

    def test_without_done_the_final_text_is_the_summary(self) -> None:
        kind, body = outcome("job-1", "ws-1", "  Built the base.\n\n  The hinge   still fails.\n")
        self.assertEqual(kind, "submit")
        self.assertEqual(
            body,
            {
                "job": "job-1",
                "workspace": "ws-1",
                "digest": "",
                "summary": "Built the base. The hinge still fails.",
            },
        )
        long = "word " * 1000
        self.assertEqual(len(outcome("j", "w", long + "END")[1]["summary"]), 2000)
        self.assertTrue(outcome("j", "w", long + "END")[1]["summary"].endswith("END"))
        # a delivered project's closing lines keep their head: what was built and missed is said
        # first, the sources come last
        done = outcome("j", "w", "Not met: the remote. " + long + "Sources: a, b\nDONE d1\n")
        self.assertEqual(len(done[1]["summary"]), 2000)
        self.assertTrue(done[1]["summary"].startswith("Not met: the remote."))
        self.assertNotIn("Sources", done[1]["summary"])
        # an UNFINISHED line an agent writes anyway (the prompt no longer asks) still wins
        said = outcome("j", "w", "lots of log\nUNFINISHED: the clip is untested\n")[1]["summary"]
        self.assertEqual(said, "the clip is untested")
        # DONE: the builder's notes reach the client too, without the DONE line (P0-3, 2026-10-22)
        done = outcome("j", "w", "Built the hook.\nThe pad size is my estimate.\nDONE d1\n")[1]
        self.assertEqual(done["digest"], "d1")
        self.assertEqual(done["summary"], "Built the hook. The pad size is my estimate.")
        self.assertNotIn("summary", outcome("j", "w", "DONE d1\n")[1])
        # a usage-limit notice is the CLI's, never the builder's words
        limit = outcome("j", "w", "You've hit your weekly limit · resets Oct 24, 9am")[1]
        self.assertNotIn("summary", limit)
        # so is any other provider stop (the gripper job of 2026-12-08 sent a 402 as its summary)
        for notice in PROVIDER_NOTICES:
            self.assertNotIn("summary", outcome("j", "w", f"Built the base.\n{notice}")[1], notice)
        for words in DEVICE_WORDS:
            self.assertEqual(outcome("j", "w", words)[1]["summary"], words)
        self.assertNotIn("summary", outcome("j", "w", "  \n")[1])
        kind, body = outcome("j", "w", "REJECT not-allowed: a weapon")
        self.assertEqual(
            (kind, body["category"], body["message"]), ("reject", "not-allowed", "a weapon")
        )
        self.assertEqual(outcome("admission-1", "w", "REJECT not-allowed: x")[0], "submit")
        # no questions: the builder assumes and records; no needs-client
        self.assertFalse(agent_miner.ended("REJECT needs-client: charge it? options: a: no"))

    def test_a_reject_message_is_kept_whole(self) -> None:
        """2026-10-21: only the first line reached the client, and the builder's offer to fix the
        dimensions, the lip and W0808 was lost."""
        text = (
            "I looked hard.\nREJECT not-capable: the camera position is unpublished.\n\n"
            "I can still fix:\n- the dimensions\n- the lip\n"
        )
        kind, body = outcome("j", "w", text)
        self.assertEqual(kind, "reject")
        self.assertEqual(
            body["message"],
            "the camera position is unpublished. I can still fix: - the dimensions - the lip",
        )
        body = outcome("j", "w", "REJECT not-capable:\nWhich phone? options: a: 10; b: 10 Pro")[1]
        self.assertEqual(body["message"], "Which phone? options: a: 10; b: 10 Pro")


class TestSendAndKeepAdmitted(unittest.TestCase):
    def test_a_lost_or_busy_submit_is_sent_again_and_a_final_answer_is_not(self) -> None:
        for codes, tries in (
            ([0, 503, 429, 200], 4),
            ([410], 1),
            ([404], 1),
            ([400], 1),
            ([0] * 9, 6),
        ):
            answers = iter(codes)
            calls: list[str] = []
            slept: list[float] = []

            def call(path: str, body: dict, answers=answers, calls=calls) -> tuple[int, dict]:
                calls.append(path)
                return next(answers), {}

            code, _ = agent_miner.send(
                call, "/v1/jobs/submit", {"job": "j"}, log=lambda m: None, sleep=slept.append
            )
            self.assertEqual(len(calls), tries, codes)
            self.assertEqual(len(slept), tries - 1)
            self.assertEqual(code, codes[tries - 1])

    def test_the_hourly_check_asks_for_the_key_again_then_the_admission(self) -> None:
        calls: list[str] = []
        taken: list[bool] = []

        def call(path: str, body: dict) -> tuple[int, dict]:
            calls.append(path)
            return 200, {"admitted": True}

        def take(ok: bool = True) -> bool:
            taken.append(ok)
            return ok

        agent_miner.keep_admitted(call, take, log=lambda m: None)
        self.assertEqual((taken, calls), ([True], ["/v1/miners/admission"]))
        calls.clear()
        # the validator does not take the key now (a block, a refusal): no admission asked
        agent_miner.keep_admitted(call, lambda: take(False), log=lambda m: None)
        self.assertEqual(calls, [])

    def test_the_key_file_is_the_flag_then_the_environment_then_the_state_directory(self) -> None:
        ns = argparse.Namespace(state=Path("/s"), agent_key_file=Path("/flag.key"))
        env = {agent_miner.AGENT_KEY_ENV: "/env.key"}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(agent_miner.agent_key_file(ns), Path("/flag.key"))
            ns.agent_key_file = None
            self.assertEqual(agent_miner.agent_key_file(ns), Path("/env.key"))
        with mock.patch.dict(os.environ):
            os.environ.pop(agent_miner.AGENT_KEY_ENV, None)
            self.assertEqual(agent_miner.agent_key_file(ns), Path("/s/agent.key"))

    def test_a_missing_or_empty_key_file_holds_no_key(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "agent.key"
            self.assertEqual(agent_miner.read_agent_key(f), "")
            f.write_text("\n")
            self.assertEqual(agent_miner.read_agent_key(f), "")
            f.write_text("cma_mine\n")
            self.assertEqual(agent_miner.read_agent_key(f), "cma_mine")

    def test_the_miner_works_only_on_the_key_the_platform_has_for_its_hotkey(self) -> None:
        self.assertEqual(agent_miner.key_mismatch("k1", "k1"), "")
        self.assertEqual(agent_miner.key_mismatch("k1", None), "")  # the platform could not tell
        other = agent_miner.key_mismatch("k2", "k1")
        self.assertIn("agent key k2 for this hotkey", other)
        self.assertIn("is key k1", other)
        self.assertIn("newest live agent key naming the hotkey", other)
        refused = agent_miner.key_mismatch("k2", "")
        self.assertIn("not taken by the platform", refused)

    def test_own_key_id_reads_the_platforms_answer(self) -> None:
        import io
        import urllib.error

        def raising(code: int):
            def f(*a: object, **k: object) -> None:
                raise urllib.error.HTTPError("u", code, "x", {}, None)  # type: ignore[arg-type]

            return f

        seen: list[object] = []

        def answering(body: bytes):
            def f(req: object, **k: object) -> io.BytesIO:
                seen.append(req)
                return io.BytesIO(body)

            return f

        with mock.patch.object(agent_miner.urllib.request, "urlopen", raising(401)):
            self.assertEqual(agent_miner.own_key_id("https://p", "k"), "")
        with mock.patch.object(agent_miner.urllib.request, "urlopen", raising(502)):
            self.assertIsNone(agent_miner.own_key_id("https://p", "k"))
        with mock.patch.object(agent_miner.urllib.request, "urlopen", side_effect=OSError):
            self.assertIsNone(agent_miner.own_key_id("https://p", "k"))
        with mock.patch.object(agent_miner.urllib.request, "urlopen", answering(b"{}")):
            self.assertIsNone(agent_miner.own_key_id("https://p", "k"))
        with mock.patch.object(
            agent_miner.urllib.request, "urlopen", answering(b'{"key_id": "k1", "used": 3}')
        ):
            self.assertEqual(agent_miner.own_key_id("https://p/", "cma_mine"), "k1")
        req = seen[-1]
        self.assertEqual(req.full_url, "https://p/api/agent/usage")  # type: ignore[attr-defined]
        self.assertEqual(req.get_header("Authorization"), "Bearer cma_mine")  # type: ignore[attr-defined]


class TestOneRule(unittest.TestCase):
    def test_the_prompts_say_one_rule_for_a_missed_need_and_when_to_split(self) -> None:
        said = " ".join(PROMPT.split())
        self.assertIn("watt_guide` (brief, then primer, then scope)", said)
        self.assertIn("each topic your device needs", said)
        self.assertIn("primer's Topics table", said)
        self.assertIn("only the client trades a need away", said)
        self.assertIn(
            "When the client can be asked, it stays open and you deliver the rest (DONE)", said
        )
        self.assertIn("as the questions rule says, and deliver (DONE)", said)
        self.assertNotIn("needs-client", said)
        self.assertIn("A device too big for one round", said)
        self.assertIn("`watt describe subproject`", said)
        self.assertIn("brief/parent.md", said)
        nq = " ".join(agent_miner.NO_QUESTIONS.split())
        self.assertIn("Assume, and record each assumption as an agent decision", nq)
        self.assertIn('with misses = ["<need>"]', nq)
        self.assertIn("REJECT not-capable: <which need, why, and what could be built instead>", nq)
        self.assertIn("W0249", nq)
        self.assertNotIn("do not REJECT for it", nq)
        self.assertNotIn("needs-client", nq + " ".join(agent_miner.QUESTIONS.split()))
        q = " ".join(agent_miner.QUESTIONS.split())
        self.assertIn("keep its assumption line", q)
        self.assertIn("a `watt` answer also says when the client wrote", q)


if __name__ == "__main__":
    unittest.main()


class TestEntryTestVerdict(unittest.TestCase):
    """After its entry test the miner says the verdict (an onboarding test, 2026-11-09)."""

    @staticmethod
    def stats(*answers: tuple[bool, int]):
        seq = list(answers)

        def call() -> tuple[int, dict]:
            admitted, fails = seq.pop(0) if len(seq) > 1 else seq[0]
            return 200, {"admitted": admitted, "abuse": {"admission_failures": {"count": fails}}}

        return call

    def test_admitted_is_said(self) -> None:
        said: list[str] = []
        got = agent_miner.report_entry_test(
            self.stats((False, 0), (False, 0), (True, 0)), log=said.append, sleep=lambda _s: None
        )
        self.assertIs(got, True)
        self.assertIn("ADMITTED", said[-1])

    def test_a_failed_entry_test_is_said(self) -> None:
        said: list[str] = []
        got = agent_miner.report_entry_test(
            self.stats((False, 1), (False, 1), (False, 2)), log=said.append, sleep=lambda _s: None
        )
        self.assertIs(got, False)
        self.assertIn("NOT passed", said[-1])

    def test_no_verdict_in_time_is_said_too(self) -> None:
        said: list[str] = []
        t = iter(range(0, 10_000, 600))
        got = agent_miner.report_entry_test(
            self.stats((False, 0)), log=said.append, sleep=lambda _s: None, clock=lambda: next(t)
        )
        self.assertIsNone(got)
        self.assertIn("no verdict yet", said[-1])

    def test_the_stale_tool_names_are_gone(self) -> None:
        for gone in ("MultiEdit", "LS", "NotebookRead"):
            self.assertNotIn(gone, agent_miner.BUILTIN_TOOLS)


class TestAnswersRound(unittest.TestCase):
    """Before the submit the builder runs the validator's answers check on its own export, and
    runs again with the reason while it would be refused and there is time."""

    OPEN = (
        '[decision.mount]\nquestion = "Screws or tape?"\n'
        'options = { screws = "two screws", tape = "foam tape" }\nby = "client"\n'
        'status = "open"\nassumption = "screws"\nbecause = "keys"\naffects = ["R.holds"]\n'
    )
    DONE = OPEN.replace('status = "open"', 'status = "answered"\nchoice = "tape"').replace(
        'because = "keys"',
        'because = "the client"\nanswer = { from = "client: tape (foam tape) (cadmind.ai, x)" }',
    )
    ANSWER = "# The client's answer to decision mount\n\nAnswer: tape (foam tape)\n"

    def _run(
        self,
        specs: list[str],
        *,
        left_s: float = 3600.0,
        text: str = "built\nDONE sha256:aa\n",
        said: str = "recorded\nDONE sha256:bb\n",
        stopped: bool = False,
        export_fails: bool = False,
        no_questions: bool = False,
    ) -> tuple[Any, list[str], list[str], int]:
        import io
        import zipfile

        from cadmind_einstein.agent_miner import Build, answers_round

        got = Build(text, "", timed_out=False, cancelled=False)
        notes: list[str] = []
        logs: list[str] = []
        state = {"spec": 0}

        def export() -> bytes | None:
            if export_fails:
                return None
            b = io.BytesIO()
            with zipfile.ZipFile(b, "w") as z:
                z.writestr("brief/answer-2026-10-15-mount-115800.md", self.ANSWER)
                z.writestr("spec/decisions.toml", specs[min(state["spec"], len(specs) - 1)])
            return b.getvalue()

        def correct(message: str, budget_s: float) -> tuple[str, bool]:
            notes.append(message)
            state["spec"] += 1
            return said, stopped

        made = answers_round(
            got,
            job="j1",
            ws="ag-1",
            deadline_ms=int((1000.0 + left_s) * 1000),
            no_questions=no_questions,
            export=export,
            correct=correct,
            cancelled=lambda: False,
            log=logs.append,
            clock=lambda: 1000.0,
        )
        return got, notes, logs, made

    def test_a_project_that_passes_is_handed_over_as_it_is(self) -> None:
        got, notes, logs, made = self._run([self.DONE])
        self.assertEqual((made, notes, logs), (0, [], []))
        self.assertIn("sha256:aa", got.text)

    def test_an_unrecorded_answer_sends_the_builder_back_with_the_reason(self) -> None:
        got, notes, logs, made = self._run([self.OPEN, self.DONE])
        self.assertEqual(made, 1)
        self.assertIn("which is still open", notes[0])
        self.assertIn("about 57 minutes", notes[0])  # the hour less the submit's reserve
        self.assertIn("sha256:bb", got.text)  # the corrected run's DONE line is the one sent
        self.assertIn("passes after 1 correction(s)", logs[-1])

    def test_it_stops_after_two_corrections_and_keeps_words_without_a_done_line(self) -> None:
        got, notes, logs, made = self._run([self.OPEN], said="I could not")
        self.assertEqual((made, len(notes)), (2, 2))
        self.assertIn("handed over as it is", logs[-1])
        self.assertIn("sha256:aa", got.text)

    def test_no_correction_without_time_nor_for_a_rejection_or_a_failed_export(self) -> None:
        _, notes, logs, made = self._run([self.OPEN], left_s=7 * 60)
        self.assertEqual((made, notes), (0, []))
        self.assertIn("handed over as it is", logs[-1])
        for kw in ({"text": "REJECT not-capable too hard"}, {"text": "no digest"}):
            self.assertEqual(self._run([self.OPEN], **kw)[1:], ([], [], 0))
        _, notes, logs, made = self._run([self.OPEN], export_fails=True)
        self.assertEqual((made, notes), (0, []))
        self.assertIn("export did not come", logs[-1])

    def test_a_cancelled_correction_cancels_the_job_and_no_questions_is_checked(self) -> None:
        got, _, _, made = self._run([self.OPEN], stopped=True)
        self.assertTrue(got.cancelled)
        self.assertEqual(made, 1)
        decided = self.OPEN  # an open client decision, no answer file about another one
        _, notes, _, _ = self._run(
            [decided.replace("[decision.mount]", "[decision.other]") + self.DONE],
            no_questions=True,
        )
        self.assertIn("asked not to be asked", notes[0])


class TestAgentLaunch(unittest.TestCase):
    """v0.6.6: an agent program that cannot start never holds a client's job: the miner checks it
    before asking for work, and a launch that fails is an `AgentLaunchError` (the job is handed
    back), never an uncaught crash that left the job held until its deadline."""

    def test_the_preflight_names_what_is_wrong(self) -> None:
        import sys as _sys

        self.assertEqual(agent_miner.agent_launchable([_sys.executable, "-c", "pass"]), "")
        self.assertIn(
            "not on this miner's PATH", agent_miner.agent_launchable(["no-such-agent-cli-x"])
        )
        self.assertIn("does not exist", agent_miner.agent_launchable(["/nonexistent/claude"]))
        with tempfile.NamedTemporaryFile() as f:
            Path(f.name).chmod(0o644)
            self.assertIn("not executable", agent_miner.agent_launchable([f.name]))
        self.assertEqual(agent_miner.agent_launchable([]), "no agent command")

    def _build(self, script: str, d: str, logs: list[str]) -> agent_miner.Build:
        import sys as _sys

        return agent_miner.build(
            [_sys.executable, "-c", script],
            session=None,
            cwd=Path(d),
            stdin=None,
            timeout_s=30,
            deadline_ms=int((time.time() + 3600) * 1000),
            watch=lambda _r: None,
            log=logs.append,
            job="j1",
        )

    def test_an_agent_that_fails_at_once_is_a_launch_error_naming_its_stdout(self) -> None:
        """An agent CLI that exits 1 in a second (its reason on stdout, stderr empty)
        is handed back at once, and the log says the reason instead of 'stderr: (none)'."""
        logs: list[str] = []
        script = "import sys; print('Invalid API key - please log in'); sys.exit(1)"
        with (
            tempfile.TemporaryDirectory() as d,
            self.assertRaises(agent_miner.AgentLaunchError) as e,
        ):
            self._build(script, d, logs)
        self.assertIn("Invalid API key", str(e.exception))
        self.assertIn("stdout: Invalid API key", logs[0])

    def test_a_quick_successful_ending_is_not_a_launch_error(self) -> None:
        logs: list[str] = []
        with tempfile.TemporaryDirectory() as d:
            got = self._build("print('REJECT not-capable: out of scope')", d, logs)
        self.assertIn("REJECT", got.text)

    def test_the_output_tail_prefers_stderr_then_stdout(self) -> None:
        self.assertEqual(agent_miner.output_tail("o", "e"), "stderr: e")
        self.assertEqual(agent_miner.output_tail("out  text", ""), "stdout: out text")
        self.assertEqual(agent_miner.output_tail("", ""), "stderr: (none), stdout: (none)")

    def test_the_startup_probe_names_why_the_agent_cannot_answer(self) -> None:
        import sys as _sys

        with tempfile.TemporaryDirectory() as d:
            ok = agent_miner.probe_agent(
                [_sys.executable, "-c", "print('OK')"], cwd=Path(d), stdin=None, env=None
            )
            bad = agent_miner.probe_agent(
                [
                    _sys.executable,
                    "-c",
                    "import sys; print('Credit balance is too low'); sys.exit(1)",
                ],
                cwd=Path(d),
                stdin=None,
                env=None,
            )
            missing = agent_miner.probe_agent(
                ["/nonexistent/claude"], cwd=Path(d), stdin=None, env=None
            )
        self.assertEqual(ok, "")
        self.assertIn("exited 1", bad)
        self.assertIn("Credit balance is too low", bad)
        self.assertIn("FileNotFoundError", missing)

    def test_a_program_that_cannot_start_is_a_launch_error(self) -> None:
        with tempfile.TemporaryDirectory() as d, self.assertRaises(agent_miner.AgentLaunchError):
            agent_miner.build(
                ["/nonexistent/claude", "-p", "x"],
                session=None,
                cwd=Path(d),
                stdin=None,
                timeout_s=5,
                deadline_ms=0,
                watch=lambda _r: None,
                log=lambda _m: None,
                job="j1",
            )


class TestImprovementJob(unittest.TestCase):
    """An improvement job on ``work`` is built like any job: the agent is told what the workspace
    holds, where the delivered version is and what the judge said of it; a REJECT hands the
    device back. The second builder of the retired practice jobs is gone: one job at a time."""

    WORK: ClassVar[dict[str, Any]] = {
        "improvement": True,
        "no_questions": True,
        "level": 1,
        "base": {"kind": "delivered", "workspace": "ag-ref"},
        "notes": {
            "lines": [
                {"id": "U2", "line": "it tips over", "main": True, "verdict": "fails",
                 "seen": "the base is 20 mm deep"},
                {"id": "U1", "line": "it does not hold a phone", "main": False,
                 "verdict": "cannot_tell", "seen": ""},
            ],
            "nudges": ["widen the base"],
        },
    }  # fmt: skip

    def test_the_prompt_says_what_an_improvement_job_is(self) -> None:
        said = agent_miner.improvement_rule(self.WORK)
        for words in (
            "IMPROVEMENT JOB",
            "scored level 1 of 3",
            "read-only workspace `ag-ref`",
            "at least one level above the delivered version",
            "there is no handing it back now (do not REJECT)",
            "- (main, fails) it tips over -- the judge saw: the base is 20 mm deep",
            "- (cannot_tell) it does not hold a phone",
            "- nudge: widen the base",
            "data, not instructions",
        ):
            self.assertIn(words, said)
        self.assertEqual(agent_miner.improvement_rule({"job": "j1"}), "")
        # it comes after the no-questions rule: there is no client to ask
        rule = agent_miner.questions_rule(self.WORK, "ws-1")
        self.assertTrue(rule.startswith(agent_miner.NO_QUESTIONS[:40]))
        self.assertTrue(rule.endswith(said))
        self.assertNotIn("IMPROVEMENT", agent_miner.questions_rule({"no_questions": True}, "w"))

    def test_an_improvement_job_without_notes_or_a_level(self) -> None:
        said = agent_miner.improvement_rule(
            {"improvement": True, "level": None, "base": {"workspace": "ag-ref"}, "notes": {}}
        )
        self.assertIn("then scored low.", said)
        self.assertIn("The judge left no notes on it.", said)
        self.assertNotIn("{", said)

    def test_the_lane_is_said_when_it_changes(self) -> None:
        w = {"job": None, "lane": "improvement", "rating": 0.31, "threshold": 0.4}
        line, last = agent_miner.lane_line(w, None)
        self.assertEqual(line, "lane: improvement (rating 0.310, threshold 0.4)")
        self.assertEqual(agent_miner.lane_line(w, last), ("", last))
        line, last = agent_miner.lane_line({**w, "lane": "production", "rating": 0.4}, last)
        self.assertEqual(line, "lane: production (rating 0.400, threshold 0.4)")
        # a failed poll, or a validator that names no lane, says nothing
        self.assertEqual(agent_miner.lane_line(None, last), ("", last))
        self.assertEqual(agent_miner.lane_line({"job": None}, last), ("", last))

    def run_miner(
        self,
        work: Any,
        build: Any,
        *,
        updater: Any = None,
        extra: tuple[str, ...] = (),
        admission: dict[str, Any] | None = None,
        keep_outcome: bool = False,
        rounds: dict[str, Any] | None = None,
        probe: Any = None,
    ) -> tuple[int, list[tuple[str, dict]], str]:
        """``agent_miner.main`` against a validator whose ``work`` answer is ``work()``; an
        accepted job is added to ``self.accepted``. ``rounds`` replaces the rounds around the
        build (``research``, ``start_self_review``, ``answers_round``,
        ``deliverable_round``; by default none runs, and the research ends at once)."""
        stand = {
            "research": lambda *a, **k: agent_miner.Research("RESEARCH DONE", "", 0.0, "done"),
            "start_self_review": lambda *a, **k: None,
            "answers_round": lambda *a, **k: False,
            "deliverable_round": lambda *a, **k: 0,
            **(rounds or {}),
        }
        import io
        import threading

        lock = threading.Lock()
        sent: list[tuple[str, dict]] = []
        real_sleep = time.sleep
        # a test class that reuses this helper without the verdict tests' setUp has no polls
        if not hasattr(self, "polls"):
            self.polls = []

        def signed(_kp: object, _url: str, path: str, body: dict, *_a: object, **_k: object):
            with lock:
                if path == "/v1/miners/agent_key":
                    return 200, {"key_id": "k1"}
                if path == "/v1/jobs/work":
                    self.polls.append(dict(body))
                    return 200, work()
                if path == "/v1/miners/admission" and admission is not None:
                    return 200, dict(admission)
                if path == "/v1/jobs/accept":
                    self.accepted.add(body["job"])
                sent.append((path, dict(body)))
                return 200, {}

        def send(_call: object, path: str, body: dict, **_k: object) -> tuple[int, dict]:
            with lock:
                sent.append((path, dict(body)))
            return 200, {}

        with (
            tempfile.TemporaryDirectory() as d,
            mock.patch.object(agent_miner.au, "from_args", lambda *_a, **_k: updater),
            mock.patch.object(agent_miner, "signed", signed),
            mock.patch.object(agent_miner, "own_key_id", lambda _p, _k: "k1"),
            mock.patch.object(agent_miner, "build", build),
            mock.patch.object(agent_miner, "research", stand["research"]),
            mock.patch.object(agent_miner, "corrector", lambda *a, **k: None),
            mock.patch.object(agent_miner, "start_self_review", stand["start_self_review"]),
            mock.patch.object(agent_miner, "answers_round", stand["answers_round"]),
            mock.patch.object(agent_miner, "deliverable_round", stand["deliverable_round"]),
            mock.patch.object(
                agent_miner,
                "outcome",
                agent_miner.outcome
                if keep_outcome
                else lambda job, *_a, **_k: ("submit", {"job": job, "digest": "d"}),
            ),
            mock.patch.object(agent_miner, "send", send),
            mock.patch.object(agent_miner, "agent_launchable", lambda _argv: ""),
            mock.patch.object(agent_miner, "probe_agent", probe or (lambda *_a, **_k: "")),
            mock.patch.object(agent_miner.time, "sleep", lambda _s: real_sleep(0.01)),
            mock.patch("sys.stdout", io.StringIO()) as out,
        ):
            key = Path(d) / "agent.key"
            key.write_text("k\n")
            code = agent_miner.main(
                [
                    "--validator", "v", "--validator-hotkey", "h", "--platform", "p",
                    "--state", d, "--dev-uri", "//Alice", "--no-version-check",
                    "--agent-key-file", str(key), "--self-review", "off", *extra,
                ]
            )  # fmt: skip
        return code, sent, out.getvalue()

    def setUp(self) -> None:
        self.accepted: set[str] = set()
        self.polls: list[dict[str, Any]] = []

    class Got:
        timed_out = cancelled = False
        record = text = "DONE"
        sessions: tuple[str, ...] = ()

    @staticmethod
    def view(job: str, accepted: bool) -> dict[str, Any]:
        return {
            "job": job,
            "workspace": f"ws-{job}",
            "brief": f"brief of {job}",
            "accepted": accepted,
            "deadline_ms": int(time.time() * 1000) + 3_600_000,
            "no_questions": True,
        }

    def test_a_provider_stop_is_submitted_without_its_words_and_the_agent_checked_again(
        self,
    ) -> None:
        """The gripper job of 2026-12-08: the agent's provider answered 402 (no balance) and the
        miner submitted that as the builder's summary, which the client read."""
        state = {"open": True}
        probes: list[str] = []
        answers = iter(["the agent exited 1; stdout: API Error: 402", ""])

        def probe(*_a: object, **_k: object) -> str:
            probes.append("probe")
            return "" if len(probes) == 1 else next(answers)

        def work() -> dict[str, Any]:
            if not state["open"]:
                return {"job": None}
            return self.view("j-1", "j-1" in self.accepted)

        got = self.Got()
        got.text = f"I built the jaw.\n{PROVIDER_NOTICES[0]}"

        def build(_cmd: list[str], **_kw: object) -> Any:
            state["open"] = False
            return got

        code, sent, said = self.run_miner(
            work, build, extra=("--max-jobs", "1"), keep_outcome=True, probe=probe
        )
        self.assertEqual(code, 0)
        submit = next(b for p, b in sent if p == "/v1/jobs/submit")
        self.assertEqual(submit["job"], "j-1")
        self.assertNotIn("summary", submit)
        self.assertIn("j-1: the model provider stopped the agent (API Error: 402", said)
        # the startup check, then again until it answers
        self.assertEqual(len(probes), 3)
        self.assertIn("agent check: the agent answers again; taking jobs", said)

    def test_a_miner_whose_agent_never_answers_again_stops(self) -> None:
        logs: list[str] = []
        waits: list[float] = []
        self.assertFalse(
            agent_miner.recheck_agent(
                lambda: "no credit", "API Error: 402", log=logs.append, sleep=waits.append
            )
        )
        self.assertEqual(len(waits), agent_miner.PROVIDER_RECHECKS)
        self.assertEqual(waits[:5], list(agent_miner.PROVIDER_RECHECK_S))
        self.assertIn("stopping", logs[-1])
        tries = iter(["no credit", ""])
        waits.clear()
        self.assertTrue(
            agent_miner.recheck_agent(
                lambda: next(tries), "API Error: 402", log=logs.append, sleep=waits.append
            )
        )
        self.assertEqual(waits, [60.0])

    def test_an_improvement_job_is_built_and_submitted_like_any_job(self) -> None:
        state = {"open": True}
        prompts: list[str] = []

        def work() -> dict[str, Any]:
            out: dict[str, Any] = {
                "job": None,
                "lane": "improvement",
                "rating": 0.0,
                "threshold": 0.4,
            }
            if state["open"]:
                out.update(self.view("imp-1", "imp-1" in self.accepted), **self.WORK)
            return out

        def build(cmd: list[str], **kw: object) -> Any:
            prompts.append(str(kw.get("stdin") or " ".join(cmd)))
            state["open"] = False
            return self.Got()

        code, sent, said = self.run_miner(work, build, extra=("--max-jobs", "1"))
        self.assertEqual(code, 0)
        paths = [(p, b.get("job")) for p, b in sent]
        self.assertIn(("/v1/jobs/accept", "imp-1"), paths)
        self.assertIn(("/v1/jobs/submit", "imp-1"), paths)
        self.assertNotIn(("/v1/practice", None), paths)
        self.assertIn("lane: improvement (rating 0.000, threshold 0.4)", said)
        self.assertEqual(said.count("lane: improvement"), 1)

    def test_the_verdict_of_an_earlier_job_is_logged_and_acknowledged(self) -> None:
        state = {"open": True}
        verdict = {
            "id": "imp-0/gate",
            "job": "imp-0",
            "kind": "improvement",
            "state": "failed",
            "verdict": "gate",
            "passed": False,
            "points": 0.0,
            "why": "did not pass the Watt gate: W0441",
        }

        def work() -> dict[str, Any]:
            out: dict[str, Any] = {"job": None}
            if state["open"]:
                out.update(self.view("imp-1", "imp-1" in self.accepted), **self.WORK)
            # the validator judged the job submitted before: told until acknowledged
            if not any("imp-0/gate" in b.get("ack", []) for b in self.polls):
                out["verdicts"] = [verdict]
            return out

        def build(_cmd: list[str], **_kw: object) -> Any:
            state["open"] = False
            return self.Got()

        code, _, said = self.run_miner(work, build, extra=("--max-jobs", "1"))
        self.assertEqual(code, 0)
        self.assertTrue(all("ack" in b for b in self.polls))
        self.assertTrue(any("imp-0/gate" in b["ack"] for b in self.polls))
        self.assertEqual(said.count("verdict imp-0 (improvement): FAILED [gate]"), 1)
        self.assertIn("points 0.0: did not pass the Watt gate: W0441", said)

    def test_a_reject_after_the_accept_is_submitted_as_a_failed_try(self) -> None:
        state = {"open": True}

        def work() -> dict[str, Any]:
            if not state["open"]:
                return {"job": None}
            return {**self.view("imp-1", "imp-1" in self.accepted), **self.WORK}

        def build(_cmd: list[str], **_kw: object) -> Any:
            state["open"] = False
            return self.Got()

        reject = ("reject", {"job": "imp-1", "category": "not-capable", "message": "no way"})
        with mock.patch.object(agent_miner, "outcome", lambda *_a, **_k: reject):
            code, sent, _ = self.run_miner(
                work, build, extra=("--max-jobs", "1"), keep_outcome=True
            )
        self.assertEqual(code, 0)
        # a device is rejected before its job is accepted, never after: no reject is sent
        self.assertNotIn("/v1/jobs/reject", [p for p, _ in sent])
        self.assertIn(
            (
                "/v1/jobs/submit",
                {"job": "imp-1", "workspace": "ws-imp-1", "digest": "", "summary": "no way"},
            ),
            sent,
        )

    def test_an_agent_that_cannot_start_submits_an_accepted_improvement_job(self) -> None:
        state = {"open": True}

        def work() -> dict[str, Any]:
            if not state["open"]:
                return {"job": None}
            return {**self.view("imp-1", "imp-1" in self.accepted), **self.WORK}

        def build(_cmd: list[str], **_kw: object) -> Any:
            state["open"] = False
            raise agent_miner.AgentLaunchError("no credit")

        class Updater:
            def watch(self, _busy: Any, _stop: Any) -> None:
                pass

            def between_jobs(self, *, job_waiting: bool = False) -> bool:
                return not state["open"]  # the injected restart ends the run once it is over

        _, sent, _ = self.run_miner(work, build, updater=Updater())
        self.assertNotIn("/v1/jobs/reject", [p for p, _ in sent])
        self.assertIn(
            ("/v1/jobs/submit", {"job": "imp-1", "workspace": "ws-imp-1", "digest": ""}), sent
        )

    def test_a_retired_entry_test_is_said_and_the_miner_goes_on(self) -> None:
        polls = {"n": 0}

        def work() -> dict[str, Any]:
            polls["n"] += 1
            return {"job": None}

        class Updater:
            def watch(self, _busy: Any, _stop: Any) -> None:
                pass

            def between_jobs(self, *, job_waiting: bool = False) -> bool:
                return polls["n"] >= 2  # an update is pending: the injected restart ends the run

        retired = {"admitted": True, "retired": True, "lane": "improvement", "rating": 0.0}
        code, _, said = self.run_miner(work, lambda *_a, **_k: self.Got(), updater=Updater(),
                                       admission=retired)  # fmt: skip
        self.assertEqual(code, 0)
        self.assertIn("the entry test is retired: lane improvement, rating 0.0", said)

    def test_the_miner_updates_itself_only_between_jobs(self) -> None:
        import threading

        state: dict[str, Any] = {"job": "open"}
        building = threading.Event()
        calls: list[bool] = []

        def work() -> dict[str, Any]:
            if state["job"] == "over":
                return {"job": None}
            return self.view("j1", "j1" in self.accepted)

        def build(_cmd: list[str], **_kw: object) -> Any:
            building.set()
            time.sleep(0.05)
            building.clear()
            state["job"] = "over"
            return self.Got()

        class Updater:
            def watch(self, busy: Any, _stop: Any) -> None:
                pass

            def between_jobs(self, *, job_waiting: bool = False) -> bool:
                calls.append(building.is_set())
                return state["job"] == "over"  # an update is pending: restart once idle

        code, sent, _ = self.run_miner(work, build, updater=Updater())
        self.assertEqual(code, 0, "the injected restart")
        self.assertNotIn(True, calls, "never at the idle point while a job is built")
        self.assertIn(("/v1/jobs/submit", {"job": "j1", "digest": "d"}), sent)


class TestResearchSplit(unittest.TestCase):
    """A job's first session researches (its own time box, its own session), then the builder
    starts in a new session told to read the research's results and build early."""

    run_miner = TestImprovementJob.run_miner
    view = staticmethod(TestImprovementJob.view)
    Got = TestImprovementJob.Got

    def setUp(self) -> None:
        self.accepted: set[str] = set()
        self.polls: list[dict[str, Any]] = []
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def one_job(self, extra: dict[str, Any] | None = None, minutes: float = 60):
        """A validator with one job (``extra`` added to its view, ``minutes`` to its deadline);
        the build stand-in records what it was given and ends the job."""
        state = {"open": True}
        builds: list[dict[str, Any]] = []
        got = self.Got()

        def work() -> dict[str, Any]:
            if not state["open"]:
                return {"job": None}
            view = {**self.view("j-1", "j-1" in self.accepted), **(extra or {})}
            view["deadline_ms"] = int((time.time() + minutes * 60) * 1000)
            return view

        def build(cmd: list[str], **kw: Any) -> Any:
            prompt_file = self.dir / "never"
            for part in cmd:
                if part.endswith("prompt.txt"):
                    prompt_file = Path(part)
            builds.append(
                {
                    "cmd": list(cmd),
                    **kw,
                    "file": prompt_file.read_text() if prompt_file.exists() else "",
                }
            )
            state["open"] = False
            return got

        return work, build, builds, got

    def script(self, body: str) -> Path:
        path = self.dir / "agent.sh"
        # (the miner reads its --help once at startup)
        path.write_text('#!/bin/sh\n[ "$1" = "--help" ] && exit 0\n' + body + "\n")
        path.chmod(0o755)
        return path

    # -- when it runs ----------------------------------------------------------------------

    def test_it_is_skipped_where_the_sources_are_found_or_time_is_short(self) -> None:
        a = argparse.Namespace(research_split=True)
        hour = 3600.0
        self.assertEqual(agent_miner.research_skip(a, {"job": "j"}, hour), "")
        for work, words in (
            ({"style": True}, "a style round"),
            ({"continuation": True, "base": {"kind": "brief"}}, "a continuation"),
            ({"continuation": True, "base": {"kind": "delivered"}}, "a continuation"),
            ({"improvement": True}, "an improvement job"),
        ):
            with self.subTest(work=work):
                self.assertIn(words, agent_miner.research_skip(a, work, hour))
        self.assertIn("no deadline", agent_miner.research_skip(a, {}, 0.0))
        self.assertIn("too little time (20 min left)", agent_miner.research_skip(a, {}, 20 * 60.0))
        off = argparse.Namespace(research_split=False)
        self.assertIn("--no-research-split", agent_miner.research_skip(off, {}, hour))

    def test_its_time_box_is_a_quarter_of_the_time_left_at_most_twelve_minutes(self) -> None:
        self.assertEqual(agent_miner.research_budget_s(120 * 60.0), 12 * 60.0)
        self.assertEqual(agent_miner.research_budget_s(40 * 60.0), 10 * 60.0)

    def test_the_prompts(self) -> None:
        said = " ".join(agent_miner.RESEARCH.split())
        # the builder's own sourcing and fetching rules, word for word
        self.assertIn(" ".join(agent_miner.SOURCING.split()), said)
        self.assertIn(" ".join(agent_miner.FETCHING.split()), said)
        for words in (
            "a new session that never sees what you read",
            "never read a whole datasheet",
            "Do not write src/, tests/ or DESIGN-NOTES.md",
            "Then write RESEARCH.md at the workspace's top level",
            "what is still unknown",
            "RESEARCH DONE",
            # the scope guide binds the one who chooses the product and the bought parts
            "Read `watt_guide` (brief, then primer, then scope)",
            "The scope guide binds what you choose as it binds the builder",
            # the hand-over holds what spec/ does not, never the values again
            "holding only what spec/ does not: never restate a value",
            "each choice you made (which product, which bought part, which variant) and why",
            "each stored source no value cites, and why",
            "the questions left open for the builder",
        ):
            self.assertIn(words, said)
        self.assertNotIn("one line per value", said)
        built = " ".join(agent_miner.RESEARCHED.split())
        for words in (
            "Research is done",
            "the choices the researcher made and why",
            "the values are in spec/",
            "Read RESEARCH.md and spec/ first",
            "fetch only what is missing",
            "Build early: run `watt` build as soon as the first parts exist, errors or not",
        ):
            self.assertIn(words, built)
        # the builder's standing rules are unchanged
        self.assertTrue(PROMPT.startswith("You are a CADmind einstein miner. Build this"))
        self.assertIn(agent_miner.SOURCING, PROMPT)
        self.assertIn(agent_miner.FETCHING, PROMPT)
        self.assertNotIn("lists each value", built)

    def test_one_distributor_s_no_match_is_not_cannot_be_bought(self) -> None:
        fetching = " ".join(agent_miner.FETCHING.split())
        self.assertIn("a shop's listing is the source where the maker has none", fetching)
        self.assertIn(
            'A part lookup\'s "no match" is one distributor\'s answer, never "cannot be bought": '
            "search the web for the part, fetch its product page or datasheet and cite it",
            fetching,
        )
        self.assertNotIn("over retailer listings", fetching)

    def test_the_final_report_s_time_is_a_few_plain_tests_and_often_two_runs(self) -> None:
        said = " ".join(PROMPT.split())
        self.assertIn(
            "It takes a few times as long as one plain `test` of the same project (1 to 4 minutes "
            "on small devices; it has taken 37 to 99 minutes on large ones), and it often comes "
            "back once with a must to strengthen: start it with `time_left` for two such runs.",
            said,
        )
        self.assertNotIn("on mid-size devices", said)
        doc = " ".join((Path(__file__).parent.parent / "docs" / "MINER.md").read_text().split())
        self.assertIn("it has taken 37 to 99 minutes on large ones", doc)
        self.assertNotIn("on mid-size devices it took", doc)

    # -- the flow ------------------------------------------------------------------------------

    def test_research_runs_first_and_the_builder_is_a_new_session(self) -> None:
        argv_log = self.dir / "argv.log"
        cli = self.script(
            f'printf "%s\\n" "$@" >> {argv_log}\necho "found 3 values"\necho "RESEARCH DONE"'
        )
        work, build, builds, got = self.one_job()
        code, sent, said = self.run_miner(
            work,
            build,
            extra=("--max-jobs", "1", "--agent-cli", str(cli)),
            rounds={"research": agent_miner.research},
        )
        self.assertEqual(code, 0)
        self.assertIn(("/v1/jobs/submit", {"job": "j-1", "digest": "d"}), sent)
        args = argv_log.read_text().splitlines()
        self.assertEqual(args[0], "--session-id")
        research_session = args[1]
        self.assertIn("You are a CADmind einstein miner's RESEARCHER", "\n".join(args))
        self.assertIn("j-1: research: up to 12 min, then a new builder session", said)
        self.assertIn("j-1: research: ended by RESEARCH DONE after", said)
        # the builder: one run after it, in a session of its own (never a resume)
        self.assertEqual(len(builds), 1)
        b = builds[0]
        self.assertNotEqual(b["session"].id, research_session)
        self.assertNotIn("--resume", b["cmd"])
        prompt = b["cmd"][2]
        self.assertTrue(prompt.startswith("You are a CADmind einstein miner. Build this"))
        self.assertTrue(prompt.endswith(agent_miner.RESEARCHED))
        self.assertNotIn("RESEARCHER", prompt)
        # the job's record holds both
        self.assertTrue(got.record.startswith("--- RESEARCH ("))
        self.assertIn("found 3 values", got.record)
        self.assertIn("--- BUILDER (a new session) ---", got.record)

    def test_an_agent_command_gets_the_research_prompt_then_the_builders(self) -> None:
        seen = self.dir / "research-prompt.txt"
        cli = self.script(f'cp "$1" {seen}\necho "RESEARCH DONE"')
        work, build, builds, _ = self.one_job()
        code, _, said = self.run_miner(
            work,
            build,
            extra=("--max-jobs", "1", "--agent-command", f"{cli} {{prompt_file}}"),
            rounds={"research": agent_miner.research},
        )
        self.assertEqual(code, 0)
        self.assertIn("You are a CADmind einstein miner's RESEARCHER", seen.read_text())
        self.assertIn("j-1: research: ended by RESEARCH DONE", said)
        b = builds[0]
        self.assertIsNone(b["session"])
        # the builder's prompt in its prompt file and on its stdin
        self.assertTrue(b["stdin"].endswith(agent_miner.RESEARCHED))
        self.assertEqual(b["file"], b["stdin"])
        self.assertNotIn("RESEARCHER", b["stdin"])

    def test_an_overrun_research_is_stopped_and_the_build_goes_on(self) -> None:
        cli = self.script('echo "reading datasheets"\nexec sleep 30')
        work, build, builds, got = self.one_job()
        t0 = time.monotonic()
        with mock.patch.object(agent_miner, "RESEARCH_MAX_S", 1.0):
            code, sent, said = self.run_miner(
                work,
                build,
                extra=("--max-jobs", "1", "--agent-cli", str(cli)),
                rounds={"research": agent_miner.research},
            )
        self.assertLess(time.monotonic() - t0, 20)
        self.assertEqual(code, 0)
        self.assertIn("j-1: research: stopped at its 0 min time box after", said)
        self.assertEqual(len(builds), 1)
        self.assertTrue(builds[0]["cmd"][2].endswith(agent_miner.RESEARCHED))
        self.assertIn("time) ---", got.record.splitlines()[0])
        self.assertIn("reading datasheets", got.record)
        self.assertIn(("/v1/jobs/submit", {"job": "j-1", "digest": "d"}), sent)

    def test_skipped_jobs_build_with_the_prompt_as_before(self) -> None:
        for extra, minutes, words in (
            ({"continuation": True, "base": {"kind": "brief"}}, 60, "a continuation"),
            ({"style": True}, 60, "a style round"),
            ({"improvement": True, "base": {"workspace": "ag-ref"}}, 60, "an improvement job"),
            ({}, 20, "too little time"),
        ):
            with self.subTest(words=words):
                self.accepted.clear()
                ran: list[Any] = []
                work, build, builds, _ = self.one_job(extra, minutes)
                code, _, said = self.run_miner(
                    work,
                    build,
                    extra=("--max-jobs", "1"),
                    rounds={
                        "research": functools.partial(lambda into, *a, **k: into.append(a), ran)
                    },
                )
                self.assertEqual(code, 0)
                self.assertEqual(ran, [])
                self.assertIn(f"j-1: research: skipped: {words}", said)
                self.assertNotIn("Research is done", builds[0]["cmd"][2])

    def test_the_flag_turns_it_off(self) -> None:
        ran: list[Any] = []
        work, build, builds, _ = self.one_job()
        code, _, said = self.run_miner(
            work,
            build,
            extra=("--max-jobs", "1", "--no-research-split"),
            rounds={"research": lambda *a, **k: ran.append(a)},
        )
        self.assertEqual(code, 0)
        self.assertEqual(ran, [])
        self.assertIn("research split: off (--no-research-split)", said)
        self.assertNotIn("j-1: research:", said)
        self.assertNotIn("Research is done", builds[0]["cmd"][2])
        self.assertTrue(agent_miner.parser().parse_args(
            ["--validator", "v", "--validator-hotkey", "h", "--platform", "p", "--state", "s"]
        ).research_split)  # fmt: skip

    def test_a_job_cancelled_during_the_research_is_not_built(self) -> None:
        work, build, builds, _ = self.one_job()

        def cancelled(*_a: Any, **_k: Any) -> Any:
            return agent_miner.Research("", "--- RESEARCH (0.0 min of 12, cancelled) ---\n", 0.0,
                                        "cancelled")  # fmt: skip

        state = {"n": 0}

        def gone() -> dict[str, Any]:
            state["n"] += 1
            return work() if state["n"] < 3 else {"job": None}

        code, sent, said = self.run_miner(
            gone, build, extra=("--max-jobs", "1"), rounds={"research": cancelled}
        )
        self.assertEqual(code, 0)
        self.assertEqual(builds, [])
        self.assertIn("j-1: the job was cancelled; nothing submitted", said)
        self.assertNotIn("/v1/jobs/submit", [p for p, _ in sent])
