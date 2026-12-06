"""The reference miner's final pass (``--final-pass``): its time, its order among the rounds, its
skip switch, the research list it hands the builder and the record it keeps."""

from __future__ import annotations

import argparse
import io
import json
import time
import unittest
import zipfile
from typing import Any
from unittest import mock

import tests.test_agent_miner as tam
from cadmind_einstein import agent_miner, fetch_mcp
from cadmind_einstein import final_pass as fp
from cadmind_einstein.agent_miner import Build, start_final_pass

SOURCES = """
[source.maker]
kind = "drawing"
title = "The maker's drawing"
asset = "assets/maker.pdf"

[source.spread]
kind = "web"
title = "The standard's sizes"
asset = "assets/standard.html"
"""
WORLD = """
[world.item]
kind = "component"
pins = { v = 0, from = "estimate: it has no contact" }

[[world.item.envelope]]
name = "body"
feature = "Box"
x = { v = "60 mm", from = "estimate: such things are about 60 mm wide" }
y = { v = "30 mm", from = "cite:maker 'width 30'" }
"""
HARDWARE = """
[hardware.clip]
d = { v = "5 mm", from = "cite:maker 'D5'" }
"""
NOTES = """# Notes

## Final pass
- holds the phone | slides out sideways | measure passage: 0.4 mm | fixed
- fits any bottle | the 38 mm neck does not fit | measure: 28.6 mm max | declared
- easy to clean | - | inspect: no pocket | holds
- a stray line without a verdict | x | y | maybe

## Sources
- not part of the table | a | b | holds
"""


def export_zip(top: str = "ag-1/", **extra: str) -> bytes:
    files = {
        "spec/sources.toml": SOURCES,
        "spec/world.toml": WORLD,
        "spec/hardware.toml": HARDWARE,
        "src/parts/body.py": "W = cite('maker')\n",
        "DESIGN-NOTES.md": NOTES,
        "assets/maker.pdf": "%PDF",
        "assets/standard.html": "<html>",
        "assets/orphan.html": "<html>",
        "build/view/device.stl": "solid",
        **extra,
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, text in files.items():
            z.writestr(top + name, text)
    return buf.getvalue()


class TestTime(unittest.TestCase):
    def test_the_reserve_is_the_whole_need_when_it_fits_the_share(self) -> None:
        need = fp.PASS_MIN_S + fp.HOLD_AFTER_S + fp.SUBMIT_RESERVE_S + fp.RESERVE_MARGIN_S
        self.assertEqual(fp.reserve_s((1000 + 120 * 60) * 1000, 1000.0), need)
        self.assertEqual(need, 18 * 60)
        # a short job: the need is over a fifth of it, so nothing is taken from the builder
        self.assertEqual(fp.reserve_s((1000 + 60 * 60) * 1000, 1000.0), 0.0)
        self.assertEqual(fp.reserve_s(0, 1000.0), 0.0)

    def test_the_budget_keeps_the_submit_the_deliverable_check_and_later_rounds(self) -> None:
        self.assertEqual(fp.budget_s(60 * 60, max_s=30 * 60), 30 * 60)
        self.assertEqual(fp.budget_s(30 * 60, max_s=30 * 60), 22 * 60)
        self.assertEqual(fp.budget_s(30 * 60, max_s=30 * 60, held_after_s=15 * 60), 0.0)
        self.assertEqual(fp.budget_s(16 * 60, max_s=30 * 60), 8 * 60)
        self.assertEqual(fp.budget_s(15 * 60, max_s=30 * 60), 0.0)  # under the shortest pass


class TestSources(unittest.TestCase):
    def test_each_source_is_counted_by_the_values_that_cite_it(self) -> None:
        got = fp.sources_of(*fp.project_files(export_zip()))
        by = {s["id"]: s["cited"] for s in got["sources"]}
        self.assertEqual(by, {"maker": 3, "spread": 0})
        self.assertEqual(got["uncited"], ["spread"])
        self.assertEqual(got["undeclared_assets"], ["assets/orphan.html"])
        self.assertEqual(
            [(e["at"], e["v"]) for e in got["world_estimates"]],
            [("spec/world.toml: world.item.envelope[0].x", "60 mm")],
        )  # a sized estimate only: the count of contacts is no size
        text = fp.sources_text(got)
        self.assertIn("source `spread` (web): The standard's sizes: CITED BY NO VALUE", text)
        self.assertIn("source `maker` (drawing): The maker's drawing: cited by 3 value(s)", text)
        self.assertIn("stored files no source declares (1): assets/orphan.html", text)
        self.assertIn("world.item.envelope[0].x = 60 mm (estimate: such things are about", text)

    def test_an_export_at_its_root_reads_the_same(self) -> None:
        self.assertEqual(
            fp.project_files(export_zip(top="")), fp.project_files(export_zip(top="ag-1/"))
        )

    def test_a_note_naming_a_source_is_no_citation(self) -> None:
        notes = NOTES + "\nThe spread source says 38 mm necks exist.\n'spread'\n"
        got = fp.sources_of(*fp.project_files(export_zip(**{"DESIGN-NOTES.md": notes})))
        self.assertEqual(got["uncited"], ["spread"])

    def test_the_table_is_counted(self) -> None:
        self.assertEqual(
            fp.table_of(NOTES),
            {"found": True, "lines": 4, "holds": 1, "fixed": 1, "declared": 1, "other": 1},
        )
        self.assertFalse(fp.table_of("# Notes\n")["found"])

    def test_the_local_server_lists_them_for_the_builder(self) -> None:
        server = fetch_mcp.Server("https://platform.example", "k")
        call = {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": fetch_mcp.SOURCES_TOOL, "arguments": {"workspace": "ag-1"}},
        }
        with mock.patch.object(fp, "workspace_export", lambda *_a, **_k: export_zip()) as _:
            out = server.handle(call)
        assert out is not None
        self.assertNotIn("isError", out["result"])
        self.assertIn("CITED BY NO VALUE", out["result"]["content"][0]["text"])

        def down(*_a: Any, **_k: Any) -> bytes:
            raise OSError("down")

        with mock.patch.object(fp, "workspace_export", down):
            out = server.handle(call)
        assert out is not None
        self.assertTrue(out["result"]["isError"])
        bad = dict(
            call, params={"name": fetch_mcp.SOURCES_TOOL, "arguments": {"workspace": "../x"}}
        )
        out = server.handle(bad)
        assert out is not None
        self.assertTrue(out["result"]["isError"])


class Clock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


class TestThePass(unittest.TestCase):
    def make(
        self,
        *,
        left_min: float = 60.0,
        built: str = "built it\nDONE sha256:aa\n",
        said: str = "fixed the hold\nDONE sha256:bb\n",
        stopped: bool = False,
        status: dict[str, Any] | None = None,
        export: Any = None,
        spend_min: float = 5.0,
        held_after_s: float = 0.0,
    ) -> tuple[fp.FinalPass, dict[str, Any]]:
        clock = Clock()
        seen: dict[str, Any] = {"told": [], "messages": [], "budgets": [], "logs": []}
        deadline_ms = int((clock.t + left_min * 60) * 1000)

        def correct(message: str, budget: float) -> tuple[str, bool]:
            seen["messages"].append(message)
            seen["budgets"].append(budget)
            seen["told_during"] = list(seen["told"])
            clock.t += spend_min * 60
            return said, stopped

        rnd = fp.FinalPass(
            job="j1",
            built_text=built,
            deadline_ms=deadline_ms,
            correct=correct,
            export=export or export_zip,
            status=lambda: status,
            log=seen["logs"].append,
            cancelled=lambda: False,
            tell=seen["told"].append,
            held_after_s=held_after_s,
            clock=clock,
        )
        seen["deadline_ms"] = deadline_ms
        seen["clock"] = clock
        return rnd, seen

    def test_the_builder_gets_the_reread_with_the_research_and_its_own_budget(self) -> None:
        rnd, seen = self.make(left_min=40.0)
        rnd.run()
        (msg,) = seen["messages"]
        self.assertIn("Reread the brief", msg)
        self.assertIn("CITED BY NO VALUE", msg)
        self.assertIn("`## Final pass`", msg)
        # 40 min left: 3 kept for the submit and 5 for the deliverable check
        self.assertEqual(seen["budgets"], [32 * 60 - 2 * 60])  # capped at the 30-minute default
        self.assertIn("30 minutes for this", msg)
        # the builder is told the pass's end while it runs, then the job's real deadline
        self.assertEqual(seen["told_during"], [((1000 + 30 * 60) * 1000)])
        self.assertEqual(seen["told"][-1], seen["deadline_ms"])
        r = rnd.summary()
        self.assertEqual(
            (r["ended"], r["changed"], r["delivered"]), ("done", True, "after the pass")
        )
        self.assertEqual((r["digest_before"], r["digest_after"]), ("sha256:aa", "sha256:bb"))
        self.assertEqual(r["sources"]["uncited"], ["spread"])
        self.assertEqual(r["given_min"], 30)
        self.assertEqual(r["minutes"], 5.0)
        self.assertIn("sha256:bb", rnd.text)

    def test_the_pass_never_runs_into_the_submit_or_the_deliverable_check(self) -> None:
        for left in (16.0, 20.0, 25.0, 45.0, 90.0):
            for held in (0.0, 15 * 60.0):
                rnd, seen = self.make(left_min=left, held_after_s=held)
                rnd.run()
                for b in seen["budgets"]:
                    end = 1000 + b
                    self.assertLessEqual(
                        end,
                        seen["deadline_ms"] / 1000 - fp.SUBMIT_RESERVE_S - fp.HOLD_AFTER_S - held,
                    )
                    self.assertGreaterEqual(b, fp.PASS_MIN_S)

    def test_too_little_time_skips_it_and_records_why(self) -> None:
        rnd, seen = self.make(left_min=15.0)
        rnd.run()
        self.assertEqual(seen["messages"], [])
        self.assertIn("only 15.0 min left", rnd.summary()["skipped"])
        self.assertIn("skipped (only 15.0 min left)", rnd.line())

    def test_no_delivery_no_pass(self) -> None:
        for built in ("stopped midway\n", "REJECT not-capable: no\n"):
            rnd, seen = self.make(built=built)
            rnd.run()
            self.assertEqual(seen["messages"], [])
            self.assertEqual(rnd.summary()["skipped"], "the builder did not deliver")

    def test_an_unchanged_device_keeps_the_builders_words(self) -> None:
        rnd, _ = self.make(said="all holds\nDONE sha256:aa\n")
        rnd.run()
        self.assertEqual((rnd.text, rnd.summary()["changed"]), ("", False))

    def test_no_done_takes_a_deliverable_workspaces_digest(self) -> None:
        rnd, _ = self.make(said="ran out", status={"deliverable": True, "digest": "sha256:cc"})
        rnd.run()
        self.assertEqual(rnd.summary()["ended"], "no DONE; the workspace is deliverable")
        self.assertEqual(rnd.text, "built it\nDONE sha256:cc\n")
        rnd, _ = self.make(said="ran out", status={"deliverable": False, "digest": "sha256:cc"})
        rnd.run()
        self.assertEqual(rnd.summary()["ended"], "no DONE; the workspace is not deliverable")
        self.assertEqual(rnd.text, "")  # the deliverable check after the pass takes it from here

    def test_a_failed_export_still_runs_the_pass(self) -> None:
        def down() -> bytes:
            raise OSError("down")

        rnd, seen = self.make(export=down)
        rnd.run()
        self.assertIn("could not list the workspace's research", seen["messages"][0])
        self.assertIn("OSError", rnd.summary()["sources"]["error"])

    def test_a_cancel_during_the_pass_is_recorded(self) -> None:
        rnd, _ = self.make(stopped=True)
        rnd.run()
        self.assertEqual((rnd.summary()["ended"], rnd.summary()["cancelled"]), ("cancelled", True))
        self.assertEqual(rnd.text, "")

    def test_after_the_submit_the_table_is_recorded(self) -> None:
        rnd, _ = self.make()
        rnd.run()
        rnd.record_table()
        t = rnd.summary()["table"]
        self.assertEqual((t["fixed"], t["declared"], t["holds"]), (1, 1, 1))
        self.assertIn("table: 1 hold, 1 fixed, 1 declared", rnd.line())
        json.dumps(rnd.summary())  # the record is written as JSON


def namespace(**kw: Any) -> argparse.Namespace:
    return argparse.Namespace(**{"final_pass": "on", "final_pass_minutes": 30, **kw})


class TestStart(unittest.TestCase):
    def start(self, a: argparse.Namespace, text: str, **kw: Any) -> tuple[Any, list[str]]:
        logs: list[str] = []
        got = Build(text, "", timed_out=False, cancelled=False)
        out = start_final_pass(
            a,
            got,
            job="j1",
            ws="ag-1",
            deadline_ms=kw.pop("deadline_ms", int((time.time() + 3600) * 1000)),
            style=kw.pop("style", False),
            held_after_s=0.0,
            correct=lambda m, b: ("fixed\nDONE sha256:bb\n", False),
            export=export_zip,
            status=lambda: None,
            tell=lambda _ms: None,
            cancelled=lambda: False,
            log=logs.append,
        )
        return (out, got), logs

    def test_off_never_starts_it(self) -> None:
        (out, got), logs = self.start(namespace(final_pass="off"), "x\nDONE sha256:aa\n")  # noqa: S106
        self.assertIsNone(out)
        self.assertEqual(logs, [])
        self.assertIn("sha256:aa", got.text)

    def test_a_style_round_or_no_deadline_skips_it(self) -> None:
        (out, _), logs = self.start(namespace(), "x\nDONE sha256:aa\n", style=True)
        self.assertIsNone(out)
        self.assertIn("a style round changes shapes only", logs[-1])
        (out, _), logs = self.start(namespace(), "x\nDONE sha256:aa\n", deadline_ms=0)
        self.assertIsNone(out)
        self.assertIn("no deadline", logs[-1])

    def test_on_it_runs_and_the_submit_carries_its_version(self) -> None:
        (out, got), _ = self.start(namespace(), "x\nDONE sha256:aa\n")
        self.assertIsNotNone(out)
        self.assertIn("sha256:bb", got.text)

    def test_the_flags(self) -> None:
        a = agent_miner.parser().parse_args(
            ["--validator", "v", "--validator-hotkey", "h", "--platform", "p", "--state", "s"]
        )
        self.assertEqual((a.final_pass, a.final_pass_minutes), ("on", fp.DEFAULT_MAX_MIN))


class TestInTheMiner(unittest.TestCase):
    """In the miner's job: the pass runs first after the build, before the self-review, the
    answers check and the deliverable check; the builder is told a deadline 18 minutes earlier
    on a 2-hour job; off, nothing is reserved and nothing runs."""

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

        def final(a: Any, *_a: Any, **_k: Any) -> Any:
            order.append(f"final_pass:{a.final_pass}")
            return None

        rounds = {
            "start_final_pass": final,
            "start_self_review": step("self_review"),
            "answers_round": step("answers", False),
            "deliverable_round": step("deliverable", 0),
        }
        code, _, said = self.run_miner(
            work, build, extra=("--max-jobs", "1", *extra), rounds=rounds
        )
        self.assertEqual(code, 0)
        return order, told, said

    def test_the_pass_runs_first_with_its_time_reserved(self) -> None:
        order, told, said = self.go()
        self.assertEqual(order, ["final_pass:on", "self_review", "answers", "deliverable"])
        self.assertEqual(told["real"] - told["told"], 18 * 60 * 1000)
        self.assertIn("18 min kept for the final pass", said)

    def test_off_reserves_nothing(self) -> None:
        order, told, said = self.go("--final-pass", "off")
        self.assertEqual(order[0], "final_pass:off")  # called, and it returns at once when off
        self.assertEqual(told["real"], told["told"])
        self.assertNotIn("kept for the final pass", said)

    def test_the_record_is_written_after_the_submit(self) -> None:
        clock = Clock()
        rnd = fp.FinalPass(
            job="j1",
            built_text="DONE sha256:aa\n",
            deadline_ms=int((clock.t + 3600) * 1000),
            correct=lambda m, b: ("DONE sha256:bb\n", False),
            export=export_zip,
            status=lambda: None,
            log=lambda _s: None,
            cancelled=lambda: False,
            clock=clock,
        )
        rnd.run()
        state = {"open": True}

        def work() -> dict[str, Any]:
            if not state["open"]:
                return {"job": None}
            return dict(tam.TestImprovementJob.view("j1", "j1" in self.accepted))

        def build(_cmd: list[str], **_kw: Any) -> Any:
            state["open"] = False
            return self.Got()

        code, _, said = self.run_miner(
            work,
            build,
            extra=("--max-jobs", "1"),
            rounds={"start_final_pass": lambda *_a, **_k: rnd},
        )
        self.assertEqual(code, 0)
        self.assertIn("final pass: ", said)
        self.assertIn("table: 1 hold, 1 fixed, 1 declared", said)


if __name__ == "__main__":
    unittest.main()
