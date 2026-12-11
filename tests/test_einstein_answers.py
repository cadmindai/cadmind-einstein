"""The client's answers in a delivered project (DESIGN.md section 4): the validator's own check on
its export -- every answer that arrived before the hand-over recorded in its decision, a
no-questions job with no client decision open -- and the desk refusing a delivery that fails it,
with the reason in the miner's receipt."""

from __future__ import annotations

import calendar
import time
import unittest
from typing import Any

from cadmind_einstein.agent_miner import PROMPT, questions_rule
from cadmind_einstein.answers import (
    answers_only,
    check,
    decisions_of,
    open_client,
    parse_answer,
    quote_of,
    quotes,
    unrecorded,
)
from tests.test_einstein import GOOD, TestDesk, project_zip, wait_state

T0 = calendar.timegm(time.strptime("2026-10-15 12:00:00", "%Y-%m-%d %H:%M:%S"))
"""A job handed over at noon (UTC) on 2026-10-15."""

ANSWER = """# The client's answer to decision mount

Question: Screwed to the wall, or stuck on?

Answer: tape (foam tape: holds less)

(received 2026-10-15 11:58 UTC on cadmind.ai)
"""
ANSWER_WORDS = """# The client's answer to decision mount

Question: Screwed to the wall, or stuck on?

In the client's words:

Stuck on please, the wall is tiled and I rent the flat

(received 2026-10-15 11:58 UTC on cadmind.ai)
"""
OPEN = """[decision.mount]
question = "Screwed to the wall, or stuck on?"
options = { screws = "two screws: needs a drill", tape = "foam tape: holds less" }
by = "client"
status = "open"
assumption = "screws"
because = "the load is a bunch of keys"
affects = ["R.holds"]
"""
ANSWERED = """[decision.mount]
question = "Screwed to the wall, or stuck on?"
options = { screws = "two screws: needs a drill", tape = "foam tape: holds less" }
by = "client"
status = "answered"
choice = "tape"
because = "the client chose it"
answer = { from = "client: tape (foam tape: holds less) (cadmind.ai, 2026-10-15)" }
affects = ["R.holds"]
"""
DECIDED = """[decision.mount]
question = "Screwed to the wall, or stuck on?"
options = { screws = "two screws: needs a drill", tape = "foam tape: holds less" }
by = "agent"
status = "decided"
choice = "tape"
because = "the client asked not to be asked; tape needs no drill"
affects = ["R.holds"]
"""
PATH = "brief/answer-2026-10-15-mount-115800.md"
NEEDS = """[need.charge]
quote = "A USB-C port to charge the phone while I play."
"""
TRADED = """[decision.charge_path]
question = "Charge the phone through a role-swap part, or leave charging out?"
options = { swap = "a role-swap part", leave = "the controller does not charge the phone" }
by = "agent"
status = "decided"
choice = "leave"
because = "the part is not sized from the brief"
affects = ["R.charge"]
misses = ["charge"]
"""


def exported(files: dict[str, str]) -> bytes:
    return project_zip({"brief/brief.md": "A key hook.", **files})


class TestAnswerFiles(unittest.TestCase):
    def test_an_answer_file_is_read_by_its_name_and_its_text(self) -> None:
        a = parse_answer(PATH, ANSWER)
        assert a is not None
        self.assertEqual((a.decision, a.choice, a.words), ("mount", "tape", False))
        self.assertEqual(a.at_ms, (T0 - 120) * 1000)
        old = parse_answer(
            "brief/answer-2026-10-15-mount.md", ANSWER
        )  # no stamp: the received line
        assert old is not None
        self.assertEqual(old.at_ms, (T0 - 120 + 59) * 1000)
        dashed = parse_answer("brief/answer-2026-10-15-wall-mount-115800.md", ANSWER)
        assert dashed is not None
        self.assertEqual(dashed.decision, "wall-mount")
        self.assertIsNone(parse_answer("brief/brief.md", "x"))
        self.assertIsNone(parse_answer("spec/answer-2026-10-15-mount-115800.md", ANSWER))

    def test_a_quote_is_the_words_between_client_and_the_channel(self) -> None:
        self.assertEqual(
            quote_of('client: "stuck on please" (cadmind.ai, 2026-10-15)'), "stuck on please"
        )
        self.assertEqual(quote_of("estimate: a guess"), "")
        a = parse_answer(PATH, ANSWER_WORDS)
        assert a is not None
        self.assertTrue(quotes("client: the wall is  TILED and I rent (cadmind.ai, 2026-10-15)", a))
        self.assertFalse(quotes("client: screw it to the wall (cadmind.ai, 2026-10-15)", a))
        self.assertFalse(quotes("client:  (cadmind.ai, 2026-10-15)", a))


class TestCheck(unittest.TestCase):
    def test_an_answer_recorded_in_its_decision_passes(self) -> None:
        self.assertEqual(check(exported({PATH: ANSWER, "spec/decisions.toml": ANSWERED})), "")

    def test_an_answer_left_open_fails_with_a_reason_naming_it(self) -> None:
        why = check(exported({PATH: ANSWER, "spec/decisions.toml": OPEN}))
        self.assertIn("still open", why)
        self.assertIn(PATH, why)

    def test_an_answer_that_does_not_quote_the_file_fails(self) -> None:
        wrong = ANSWERED.replace(
            "client: tape (foam tape: holds less)", "client: whatever you like"
        )
        why = check(exported({PATH: ANSWER, "spec/decisions.toml": wrong}))
        self.assertIn("does not quote", why)

    def test_the_recorded_choice_must_be_the_one_the_client_picked(self) -> None:
        other = ANSWERED.replace('choice = "tape"', 'choice = "screws"')
        self.assertIn(
            "the client chose 'tape'", check(exported({PATH: ANSWER, "spec/d.toml": other}))
        )
        # with their own words beside it, the words decide: the choice is the builder's reading of
        # them
        words = ANSWERED.replace(
            "client: tape (foam tape: holds less)", "client: the wall is tiled and I rent the flat"
        )
        self.assertEqual(check(exported({PATH: ANSWER_WORDS, "spec/d.toml": words})), "")

    def test_a_deleted_decision_fails_and_a_superseded_one_counts_where_it_went(self) -> None:
        self.assertIn("no longer has", check(exported({PATH: ANSWER})))
        superseded = OPEN.replace(
            'status = "open"', 'status = "superseded"\nsuperseded_by = "mount2"'
        )
        superseded += ANSWERED.replace("[decision.mount]", "[decision.mount2]")
        self.assertEqual(check(exported({PATH: ANSWER, "spec/decisions.toml": superseded})), "")

    def test_a_later_change_request_replaces_an_answer(self) -> None:
        """The client answers tape, then asks for screws in a change request: the decision that
        supersedes the answered one cites the request, and the answer counts as recorded."""
        change = "brief/change-2026-10-15-115930.md"
        asked = (
            "# The client's change request\n\nScrew it to the wall after all, the tape let"
            " go of the tiles.\n\n(received 2026-10-15 11:59 UTC on cadmind.ai)\n\n## From"
            " CADmind, not the client: what the client was told with this version\n\n> The hook"
            " is stuck on with foam tape as the client chose.\n"
        )
        old = OPEN.replace('status = "open"', 'status = "superseded"\nsuperseded_by = "mount2"')

        def new(ref: str, reading: str, status: str = "decided") -> str:
            return (
                DECIDED.replace("[decision.mount]", "[decision.mount2]")
                .replace('choice = "tape"', 'choice = "screws"')
                .replace('status = "decided"', f'status = "{status}"')
                + f'found_by = {{ ref = "{ref}", reading = "{reading}" }}\n'
            )

        said = "screw it to the wall after all, the tape let go"

        def why(spec: str, files: dict[str, str] | None = None, **kw: Any) -> str:
            got = {PATH: ANSWER, change: asked, "spec/decisions.toml": spec}
            return check(exported(got if files is None else files), **kw)

        self.assertEqual(why(old + new(change, said)), "")
        self.assertEqual(why(old + new(change, said), before_ms=T0 * 1000), "")
        # the reason teaches the way out
        self.assertIn("found_by", why(old + new("brief/brief.md", said)))
        # words the request does not hold; a few common words; the earlier builder's summary
        self.assertIn(
            "does not quote", why(old + new(change, "put the hook on with two screws now"))
        )
        self.assertIn("does not quote", why(old + new(change, "to the wall")))
        self.assertIn(
            "does not quote", why(old + new(change, "stuck on with foam tape as the client chose"))
        )
        # a file that is not a change request of the client's, or one the export does not hold
        self.assertIn("does not quote", why(old + new("brief/brief.md", "A key hook.")))
        self.assertIn("does not quote", why(old + new("brief/change-2026-10-15-115931.md", said)))
        # a request that came before the answer does not replace it; nor one after the hand-over
        early = "brief/change-2026-10-15-115700.md"
        files = {PATH: ANSWER, early: asked, "spec/decisions.toml": old + new(early, said)}
        self.assertIn("does not quote", why("", files))
        self.assertIn("does not quote", why(old + new(change, said), before_ms=(T0 - 60) * 1000))
        # the superseding decision must be settled, and the answered one cannot cite its way out
        self.assertIn("does not quote", why(old + new(change, said, status="open")))
        alone = (
            ANSWERED.replace("client: tape (foam tape: holds less)", "client: something else")
            + f'found_by = {{ ref = "{change}", reading = "{said}" }}\n'
        )
        self.assertIn("does not quote", why(alone))

    def test_a_later_change_that_reopens_the_answer_replaces_it(self) -> None:
        """From Watt 0.23 the platform writes, next to a change request, the client's answered
        decisions it reopens (``change-<stamp>.toml``): a later change listing the decision replaces
        its answer, with no quote needed; an earlier one, one after the hand-over, or one listing
        another decision does not."""
        change, toml = "brief/change-2026-10-15-115930.md", "brief/change-2026-10-15-115930.toml"
        asked = "# The client's change request\n\nScrew it to the wall after all.\n"
        other = ANSWERED.replace("client: tape (foam tape: holds less)", "client: something else")

        def why(files: dict[str, str], **kw: Any) -> str:
            return check(exported({PATH: ANSWER, "spec/decisions.toml": other, **files}), **kw)

        self.assertEqual(why({change: asked, toml: 'reopens = ["mount"]\n'}), "")
        self.assertEqual(
            why({change: asked, toml: 'reopens = ["mount"]\n'}, before_ms=T0 * 1000), ""
        )
        self.assertIn("does not quote", why({change: asked, toml: "reopens = []\n"}))
        self.assertIn("does not quote", why({change: asked, toml: 'reopens = ["rib"]\n'}))
        self.assertIn("does not quote", why({change: asked, toml: "reopens = [nonsense\n"}))
        self.assertIn("does not quote", why({change: asked}))
        early = "brief/change-2026-10-15-115700"
        self.assertIn(
            "does not quote", why({early + ".md": asked, early + ".toml": 'reopens = ["mount"]'})
        )
        self.assertIn(
            "does not quote",
            why({change: asked, toml: 'reopens = ["mount"]'}, before_ms=(T0 - 60) * 1000),
        )

    def test_a_change_with_its_reopens_file_is_not_answers_only(self) -> None:
        seed = project_zip({"brief/brief.md": "x"})
        export = project_zip(
            {
                "brief/brief.md": "x",
                "brief/change-2026-10-15-115930.md": "Longer please.",
                "brief/change-2026-10-15-115930.toml": "reopens = []\n",
            }
        )
        self.assertFalse(answers_only(seed, export))

    def test_only_the_latest_answer_to_a_decision_counts(self) -> None:
        later = "brief/answer-2026-10-15-mount-115900.md"
        changed = ANSWER.replace(
            "Answer: tape (foam tape: holds less)", "Answer: screws (two screws: needs a drill)"
        )
        files = {PATH: ANSWER, later: changed, "spec/decisions.toml": ANSWERED}
        why = check(
            exported(files)
        )  # the decision still quotes the first answer, which the client changed
        self.assertIn("does not quote", why)
        self.assertIn(later, why)
        files["spec/decisions.toml"] = ANSWERED.replace(
            'choice = "tape"', 'choice = "screws"'
        ).replace(
            "client: tape (foam tape: holds less)", "client: screws (two screws: needs a drill)"
        )
        self.assertEqual(check(exported(files)), "")

    def test_an_answer_after_the_hand_over_never_counts_against_the_builder(self) -> None:
        files = {PATH: ANSWER, "spec/decisions.toml": OPEN}
        self.assertIn("still open", check(exported(files), before_ms=T0 * 1000))
        self.assertEqual(check(exported(files), before_ms=(T0 - 600) * 1000), "")

    def test_no_questions_leaves_no_client_decision_open(self) -> None:
        self.assertIn(
            "asked not to be asked",
            check(exported({"spec/decisions.toml": OPEN}), no_questions=True),
        )
        self.assertEqual(check(exported({"spec/decisions.toml": DECIDED}), no_questions=True), "")
        # without the flag an open question is the client's to answer, and passes
        self.assertEqual(check(exported({"spec/decisions.toml": OPEN})), "")

    def test_a_missed_need_recorded_as_the_builders_own_is_delivered(self) -> None:
        """No questions -- the builder assumes and records. A no-questions job's
        need no option keeps is the builder's own decided decision with `misses` (Watt's W0240
        accepts it on such a job), and passes the gate; left open, it is an open client decision."""
        files = {"spec/needs.toml": NEEDS, "spec/decisions.toml": TRADED}
        self.assertEqual(check(exported(files), no_questions=True), "")
        opened = TRADED.replace(
            'by = "agent"\nstatus = "decided"\nchoice = "leave"',
            'by = "client"\nstatus = "open"\nassumption = "leave"',
        )
        why = check(exported({**files, "spec/decisions.toml": opened}), no_questions=True)
        self.assertIn("decide each yourself", why)
        self.assertNotIn("needs-client", why)
        self.assertEqual(check(exported(files)), "")

    def test_an_unreadable_export_fails_closed(self) -> None:
        self.assertIn("could not be read", check(b"not a zip"))

    def test_decisions_are_read_from_every_spec_file(self) -> None:
        d = decisions_of(
            {
                "spec/a.toml": OPEN,
                "spec/b.toml": "not = [toml",
                "spec/c.toml": DECIDED.replace("mount", "colour"),
            }
        )
        self.assertEqual(sorted(d), ["colour", "mount"])
        self.assertEqual(open_client(d), ["mount"])
        a = parse_answer(PATH, ANSWER)
        assert a is not None
        self.assertEqual(
            unrecorded([a], d, before_ms=0)[0].split(",")[0], f"{PATH} answers decision mount"
        )


LINK = """[decision.mount]
same_as = "subs.lid.decision.fixing"
affects = ["R.holds"]
"""
"""A split parent's decision that is its part's (Watt's ``same_as``, ADR-014): no status, no
answer."""
PART = "subprojects/lid/spec/decisions.toml"


def in_part(decision: str, ident: str = "fixing") -> str:
    return decision.replace("[decision.mount]", f"[decision.{ident}]")


class TestSplitProject(unittest.TestCase):
    """An answer to a parent decision that is only a link into a vendored part is checked where
    the part records it."""

    def test_a_link_into_a_part_that_records_the_answer_passes(self) -> None:
        files = {PATH: ANSWER, "spec/decisions.toml": LINK, PART: in_part(ANSWERED)}
        self.assertEqual(check(exported(files)), "")
        # a list of links, as Watt also reads it, and the part's own supersede followed inside it
        listed = LINK.replace('"subs.lid.decision.fixing"', '["subs.lid.decision.fixing"]')
        moved = in_part(OPEN).replace(
            'status = "open"', 'status = "superseded"\nsuperseded_by = "fixing2"'
        ) + in_part(ANSWERED, "fixing2")
        self.assertEqual(
            check(exported({PATH: ANSWER, "spec/decisions.toml": listed, PART: moved})), ""
        )

    def test_a_part_still_open_names_the_link(self) -> None:
        files = {PATH: ANSWER, "spec/decisions.toml": LINK, PART: in_part(OPEN)}
        why = check(exported(files))
        self.assertIn("still open", why)
        self.assertIn("decision mount (same as subs.lid.decision.fixing)", why)

    def test_a_part_recording_another_choice_fails(self) -> None:
        other = in_part(ANSWERED.replace('choice = "tape"', 'choice = "screws"'))
        why = check(exported({PATH: ANSWER, "spec/decisions.toml": LINK, PART: other}))
        self.assertIn("decision mount (same as subs.lid.decision.fixing) records choice", why)
        self.assertIn("the client chose 'tape'", why)
        unquoted = in_part(ANSWERED.replace("client: tape (foam tape: holds less)", "client: x"))
        why = check(exported({PATH: ANSWER, "spec/decisions.toml": LINK, PART: unquoted}))
        self.assertIn("decision mount (same as subs.lid.decision.fixing) does not quote", why)

    def test_a_missing_link_target_says_the_parts_decision_is_missing(self) -> None:
        for files in (
            {PATH: ANSWER, "spec/decisions.toml": LINK},  # the part is not vendored
            {PATH: ANSWER, "spec/decisions.toml": LINK, PART: in_part(ANSWERED, "other")},
            {
                PATH: ANSWER,
                "spec/decisions.toml": LINK.replace("subs.lid", "subs.../lid"),
                PART: in_part(ANSWERED),
            },
        ):
            why = check(exported(files))
            self.assertIn("same_as subs.", why)
            self.assertIn("linked part's decision is missing", why)

    def test_nested_links_are_followed_and_cycles_end(self) -> None:
        inner = "subprojects/lid/subprojects/hinge/spec/decisions.toml"
        relink = LINK.replace("[decision.mount]", "[decision.fixing]").replace(
            "subs.lid.decision.fixing", "subs.hinge.decision.pin"
        )
        files = {
            PATH: ANSWER,
            "spec/decisions.toml": LINK,
            PART: relink,
            inner: in_part(OPEN, "pin"),
        }
        why = check(exported(files))
        self.assertIn(
            "decision mount (same as subs.lid.decision.fixing, same as subs.hinge.decision.pin),"
            " which is still open",
            why,
        )
        files[inner] = in_part(ANSWERED, "pin")
        self.assertEqual(check(exported(files)), "")
        # a supersede loop inside the part ends, and fails the gate
        loop = in_part(OPEN).replace(
            'status = "open"', 'status = "superseded"\nsuperseded_by = "fixing2"'
        ) + in_part(OPEN, "fixing2").replace(
            'status = "open"', 'status = "superseded"\nsuperseded_by = "fixing"'
        )
        why = check(exported({PATH: ANSWER, "spec/decisions.toml": LINK, PART: loop}))
        self.assertIn("does not quote", why)
        # a part's specs never mix into the parent's own decisions
        self.assertEqual(
            sorted(decisions_of({"spec/a.toml": LINK, PART: in_part(OPEN)})), ["mount"]
        )


class TestDeskAnswers(unittest.TestCase):
    """The desk on the in-memory platform: the answers check is part of the gate, on the validator's
    fork."""

    # TestDesk's scaffolding, borrowed (not inherited: its own tests run once, there)
    tearDown = TestDesk.tearDown
    tick = TestDesk.tick
    enqueue = TestDesk.enqueue
    poll = TestDesk.poll
    assigned = TestDesk.assigned

    def setUp(self) -> None:
        TestDesk.setUp(self)  # type: ignore[arg-type]
        self.clock.t = float(T0)

    def run_job(self, job: str, files: dict[str, str], **body: Any) -> dict[str, Any]:
        self.poll(*self.reg)
        self.enqueue({"job": job, "brief": "A key hook.", **body})
        hk, w = self.assigned()
        self.desk.accept(hk, job)
        self.p.work(w["workspace"], {**GOOD, **files}, deliverable=True)
        self.desk.submit(hk, job, w["workspace"], "d")
        st = wait_state(self.desk, job, ("queued", "done"))
        st["hotkey"] = hk
        st["work"] = w
        return st

    def test_a_recorded_answer_is_delivered(self) -> None:
        st = self.run_job("ja", {PATH: ANSWER, "spec/decisions.toml": ANSWERED})
        self.assertEqual(st["result"]["label"], "delivered")

    def test_an_answer_left_unrecorded_fails_the_gate_and_the_miner_reads_why(self) -> None:
        st = self.run_job("jb", {PATH: ANSWER, "spec/decisions.toml": OPEN})
        self.assertEqual(st["result"]["label"], "not finished")  # its project kept, not charged
        failures = self.desk.failures(st["hotkey"])
        self.assertEqual(failures[-1]["kind"], "gate")
        self.assertIn("still open", failures[-1]["why"])
        self.assertIn("client's answers", st["attempts"][-1]["outcome"])

    def test_a_no_questions_job_says_so_and_refuses_an_open_question(self) -> None:
        self.poll(*self.reg)
        self.enqueue({"job": "jc", "brief": "A key hook.", "no_questions": True})
        hk, w = self.assigned()
        self.assertIs(w["no_questions"], True)
        self.desk.accept(hk, "jc")
        self.p.work(w["workspace"], {**GOOD, "spec/decisions.toml": OPEN}, deliverable=True)
        self.desk.submit(hk, "jc", w["workspace"], "d")
        st = wait_state(self.desk, "jc", ("queued", "done"))
        self.assertEqual(st["result"]["label"], "not finished")
        self.assertIn("asked not to be asked", self.desk.failures(hk)[-1]["why"])

    def test_a_no_questions_job_with_its_questions_decided_is_delivered(self) -> None:
        st = self.run_job("jd", {"spec/decisions.toml": DECIDED}, no_questions=True)
        self.assertEqual(st["result"]["label"], "delivered")

    def test_a_client_job_without_the_flag_is_not_no_questions(self) -> None:
        self.poll(*self.reg)
        self.enqueue(
            {"job": "je", "brief": "A key hook.", "no_questions": "yes"}
        )  # only true is true
        _, w = self.assigned()
        self.assertIs(w["no_questions"], False)

    def test_the_builder_is_told_whether_the_job_allows_sub_projects(self) -> None:
        """The platform's ``subprojects`` reaches the builder's work as sent (Watt enforces it
        from the workspace's brief/job.toml, W0233, which the gate's ``watt status`` reads); not
        sent, not said."""
        for job, sent, said in (("js2", True, True), ("js3", None, None), ("js4", "no", None)):
            self.desk.create(
                {
                    "job": job,
                    "brief": "A key hook.",
                    **({"subprojects": sent} if sent is not None else {}),
                }
            )
            self.assertEqual(self.desk.jobs[job].subprojects, said, job)
            self.desk.jobs.pop(job)
        self.poll(*self.reg)
        self.enqueue({"job": "js1", "brief": "A key hook.", "subprojects": False})
        _, w = self.assigned()
        self.assertIs(w["subprojects"], False)


class TestMinerPrompt(unittest.TestCase):
    def test_the_prompt_checks_answers_after_each_step_or_decides_them(self) -> None:
        ask = PROMPT.format(
            ws="ag-1",
            job="j",
            brief="b",
            minutes=9,
            deadline_utc="12:00",
            server="s",
            questions=questions_rule({}, "ag-1"),
            no_questions="no",
        )
        self.assertIn("client_answers", ask)
        self.assertIn("After each `watt` command", ask)
        self.assertIn("ag-1", ask)
        decide = questions_rule({"no_questions": True}, "ag-1")
        self.assertIn("NOT to be asked questions", decide)
        self.assertIn('by = "agent", status = "decided"', decide)
        self.assertIn(
            "REJECT not-capable: <which need, why, and what could be built instead>", decide
        )
        self.assertIn("W0249", decide)
        self.assertNotIn("do not REJECT for it", decide)
        self.assertIn('misses = ["<need>"]', decide)
        one = questions_rule({"subprojects": False}, "ag-1")
        self.assertIn("NOT allowed for this job", one)
        self.assertIn("W0233", one)
        for work in ({}, {"subprojects": True}):
            self.assertNotIn("sub-projects", questions_rule(work, "ag-1"))
        # an older template (no {questions}) still formats
        old = "{ws} {job}"
        extra = {"questions": "q", "no_questions": "no"}
        self.assertEqual(old.format(ws="w", job="j", **extra), "w j")


if __name__ == "__main__":
    unittest.main()
