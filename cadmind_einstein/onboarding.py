"""``cadmind-einstein-operator``: the operator's side of manual miner onboarding (DESIGN.md section
2), over the validator's Bearer routes.

    cadmind-einstein-operator --validator http://127.0.0.1:8793 --token-file T pending [--state all]
    cadmind-einstein-operator ... approve HOTKEY
    cadmind-einstein-operator ... refuse HOTKEY --reason "WORDS THE MINER READS"
    cadmind-einstein-operator ... revoke HOTKEY --reason "WORDS THE MINER READS"
    cadmind-einstein-operator ... unblock HOTKEY --reason "WHY, FOR THE LOG" [--readmit]
    cadmind-einstein-operator ... launch-equal on|off|status
    cadmind-einstein-operator ... lanes-open on|off|status
    cadmind-einstein-operator ... weight-ramp [--days N] [--end] [--restart]
    cadmind-einstein-operator ... void JOB [JOB ...] --reason "WHY" [--kind reject|copy|gate]
    cadmind-einstein-operator ... override JOB --reason "WHY" [--deliver [--charge none|meter]]
    cadmind-einstein-operator ... override JOB --reason "WHY" --force
    cadmind-einstein-operator ... rejudge JOB [JOB ...] --reason "WHY"

``pending`` lists the key requests (hotkey, coldkey, first and last ask, client address, the miner's
note, its place on the waitlist); ``approve`` lets the hotkey's next ``agent_key`` call take its own
agent key (looked up on the platform); ``refuse`` answers its asks with the reason; ``revoke`` stops
taking its key, freezes its open job workspaces, drops its admission and sends the job it holds to
another miner unscored; ``unblock`` lifts a wrong disable (the block ends, the last strike is taken
back, the abuse counts so far are marked acted on so they do not disable it again; ``--readmit``
gives back the admission of a hotkey that had passed its entry test, else it takes the test again;
it is not keyed again: the miner asks as usual); ``launch-equal`` turns the launch rule (equal
weight per admitted hotkey) on or off at runtime, saved across restarts (unless ``--launch-equal``
sets it; refused while the lanes are open); ``lanes-open`` opens or closes the lanes (DESIGN.md
"Open lanes") at runtime, saved across restarts (unless ``--lanes-open`` sets it), and opening
them turns the launch rule off (the first time, it starts the weight ramp); ``weight-ramp``
reads the weight ramp (its length, start, frozen launch cohort, ``p``), ``--days`` sets its length,
``--end`` ends it (the formula alone from the next vector on) and ``--restart`` (lanes closed only)
forgets it so the next opening starts a new one; ``void`` makes every rejection of the named jobs
count for nothing (out of the miners' records, weights and rejection counts: a decline that was
right);
``--kind copy`` their copy verdicts instead, ``--kind gate`` their gate failures (a failure the
platform caused, not the miner: one job at a time, where the route's ``clear`` takes a miner's
whole record); ``override`` is the gate override of ONE failed job whose builder did sound work
(docs/GATE-OVERRIDE.md): the builder's last version is built and tested on today's Watt by the
platform, judged by the normal vote and recorded as a pass worth the judge's value, its gate
failures void; ``--deliver`` then hands it to the client, flagged as not passed by the final gate,
at the price ``--charge`` (``none``, the default, or ``meter``: what the job's own meters had taken
before they were refunded); ``--force`` pays it past failing checks: the platform verifies the
version past its design's errors (refusing only one that built nothing for the judge), the judge
votes as usual and the pass is published with ``forced`` and the error codes; a forced override is
never delivered (``--force --deliver`` is refused, and so is a later ``--deliver``). It runs in the
background: the same command asked again says where it stands. ``rejudge`` has the judge vote
again on delivered jobs whose vote was made on wrong inputs (docs/REJUDGE.md): the platform forgets
each one's review bundle (made again with today's code), the review is taken again, and the new
vote replaces the old one, published with the reason and the old and new scores; each job must have
a vote of this validator and be inside the scoring window; asked again while pending, it answers
the same record. An
approved miner still passes the entry test once before any job or weight, while the lanes are
closed. The token file (the validator's ``--token-file``, mode 0600) is read, never printed.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from . import __version__


def read_token(path: Path) -> str:
    """The Bearer token from ``path``, which must be readable by its owner only."""
    mode = path.stat().st_mode & 0o077
    if mode:
        raise SystemExit(f"{path} is readable by others (mode {oct(mode)}): chmod 600 it")
    token = path.read_text(encoding="utf-8").strip()
    if not token:
        raise SystemExit(f"{path} is empty")
    return token


def call(
    base: str, token: str, method: str, path: str, body: dict[str, Any] | None = None
) -> tuple[int, Any]:
    """One request to the validator: (status, decoded JSON answer)."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(  # noqa: S310 -- the operator's own validator URL
        base.rstrip("/") + path,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": f"cadmind-einstein-operator/{__version__}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {"error": f"HTTP {e.code}"}


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="cadmind-einstein-operator",
        description="manual miner onboarding: list, approve, refuse and revoke miners; lift"
        " a disable; the launch rule",
    )
    ap.add_argument("--validator", default="http://127.0.0.1:8793", help="the validator's URL")
    ap.add_argument("--token-file", type=Path, required=True, help="the validator's Bearer token")
    sub = ap.add_subparsers(dest="command", required=True)
    p = sub.add_parser("pending", help="list key requests")
    p.add_argument(
        "--state",
        default="pending",
        choices=("pending", "approved", "refused", "revoked", "all"),
    )
    p = sub.add_parser("approve", help="approve a hotkey's key request")
    p.add_argument("hotkey")
    for name in ("refuse", "revoke"):
        p = sub.add_parser(name, help=f"{name} a hotkey (the miner reads the reason)")
        p.add_argument("hotkey")
        p.add_argument("--reason", required=True)
    p = sub.add_parser("unblock", help="lift a hotkey's disable and take back its last strike")
    p.add_argument("hotkey")
    p.add_argument("--reason", required=True, help="why, for the validator's log")
    p.add_argument(
        "--readmit",
        action="store_true",
        help="give back its admission (only if it had passed its entry test)",
    )
    p = sub.add_parser(
        "void",
        help="make every rejection, copy verdict or gate failure of named jobs count for nothing",
    )
    p.add_argument("job", nargs="+", help="the job id(s)")
    p.add_argument("--reason", required=True, help="why, for the validator's log")
    p.add_argument(
        "--kind",
        choices=("reject", "copy", "gate"),
        default="reject",
        help=(
            "what to void: its rejections (default), its copy verdicts, or its gate failures "
            "(a failure the platform caused)"
        ),
    )
    p = sub.add_parser(
        "override",
        help="record one failed job as a pass, judged; --deliver hands it to the client, flagged",
    )
    p.add_argument("job", help="the job id")
    p.add_argument("--reason", required=True, help="why: published with the override")
    p.add_argument(
        "--deliver",
        action="store_true",
        help="hand the verified version to the client, flagged as not passed by the final gate",
    )
    p.add_argument(
        "--charge",
        choices=("none", "meter"),
        default="none",
        help="the delivery's price: nothing (default) or what the job's meters had taken",
    )
    p.add_argument(
        "--force",
        action="store_true",
        help=(
            "pay it past failing checks: verified past its design's errors, judged and published "
            "as forced with their codes; never delivered (not with --deliver)"
        ),
    )
    p = sub.add_parser(
        "rejudge",
        help="have the judge vote again on delivered jobs whose vote was made on wrong inputs",
    )
    p.add_argument("job", nargs="+", help="the job id(s)")
    p.add_argument("--reason", required=True, help="why: published with the old and the new vote")
    p = sub.add_parser("launch-equal", help="the launch rule: on, off, or its status")
    p.add_argument("switch", choices=("on", "off", "status"))
    p = sub.add_parser(
        "lanes-open", help="the open lanes: on, off, or status (on turns the launch rule off)"
    )
    p.add_argument("switch", choices=("on", "off", "status"))
    p = sub.add_parser(
        "weight-ramp",
        help="the weight ramp from equal weights to the formula: its status, or set it",
    )
    p.add_argument("--days", type=float, default=None, help="its length in days (0: no ramp)")
    p.add_argument("--end", action="store_true", help="end it now: the formula alone")
    p.add_argument(
        "--restart",
        action="store_true",
        help="forget it (lanes closed only): the next opening starts a new one",
    )
    return ap


def main(argv: list[str] | None = None) -> int:
    a = parser().parse_args(argv)
    token = read_token(a.token_file)
    if a.command == "pending":
        q = urllib.parse.urlencode({"state": a.state})
        code, out = call(a.validator, token, "GET", f"/v1/operator/key_requests?{q}")
    elif a.command in ("launch-equal", "lanes-open"):
        route = "/v1/operator/" + a.command.replace("-", "_")
        if a.switch == "status":
            code, out = call(a.validator, token, "GET", route)
        else:
            code, out = call(a.validator, token, "POST", route, {"on": a.switch == "on"})
    elif a.command == "weight-ramp":
        body: dict[str, Any] = {}
        if a.days is not None:
            body["days"] = a.days
        if a.end:
            body["end"] = True
        if a.restart:
            body["restart"] = True
        route = "/v1/operator/weight_ramp"
        code, out = (
            call(a.validator, token, "POST", route, body)
            if body
            else call(a.validator, token, "GET", route)
        )
    elif a.command == "unblock":
        code, out = call(
            a.validator,
            token,
            "POST",
            "/v1/operator/unblock",
            {"hotkey": a.hotkey, "reason": a.reason, "readmit": a.readmit},
        )
    elif a.command == "void":
        # one call per job: a job with nothing to void (404) does not stop the others
        jobs = list(dict.fromkeys(a.job))
        rows = [
            call(
                a.validator,
                token,
                "POST",
                "/v1/operator/void",
                {"job": job, "reason": a.reason, "kind": a.kind},
            )
            for job in jobs
        ]
        code = next((c for c, _ in rows if c != 200), 200)
        out = (
            rows[0][1]
            if len(rows) == 1
            else [
                {"job": j, "status": c, "answer": o} for j, (c, o) in zip(jobs, rows, strict=True)
            ]
        )
    elif a.command == "rejudge":
        # one call per job: a job refused (no vote, past the window) does not stop the others
        jobs = list(dict.fromkeys(a.job))
        rows = [
            call(a.validator, token, "POST", "/v1/operator/rejudge", {"job": j, "reason": a.reason})
            for j in jobs
        ]
        code = next((c for c, _ in rows if c != 200), 200)
        out = (
            rows[0][1]
            if len(rows) == 1
            else [
                {"job": j, "status": c, "answer": o} for j, (c, o) in zip(jobs, rows, strict=True)
            ]
        )
    elif a.command == "override":
        if a.charge != "none" and not a.deliver:
            raise SystemExit("--charge is the price of a delivery: add --deliver")
        if a.force and a.deliver:
            raise SystemExit(
                "--force is never delivered: a design that does not verify clean is not handed to"
                " a client"
            )
        body = {"job": a.job, "reason": a.reason, "deliver": a.deliver, "charge": a.charge}
        if a.force:
            body["force"] = True
        code, out = call(a.validator, token, "POST", "/v1/operator/override", body)
    elif a.command == "approve":
        code, out = call(a.validator, token, "POST", "/v1/operator/approve", {"hotkey": a.hotkey})
    else:
        code, out = call(
            a.validator,
            token,
            "POST",
            f"/v1/operator/{a.command}",
            {"hotkey": a.hotkey, "reason": a.reason},
        )
    stream = sys.stdout if code == 200 else sys.stderr
    print(json.dumps(out, indent=1), file=stream)
    return 0 if code == 200 else 1


if __name__ == "__main__":
    sys.exit(main())
