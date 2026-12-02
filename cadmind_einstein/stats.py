"""Miner stats (DESIGN.md section 12, docs/MINER.md "Your stats"): what affects a miner's weight,
per hotkey and per coldkey, over 24 hours, 7 days (the scoring window) and its lifetime.

**One source of truth.** Everything here is read from the desk (assignments, endings, the abuse
counts), the ledger (each scored job with its parts and the client's signals) and the votes; the
platform's dashboard only renders this answer. The same numbers are in the public hourly reports.

**Lifetime.** The ledger forgets a job after the 7-day window, so a daily rollup (``miner_day``
rows, one per UTC day and hotkey) keeps what the window held: written at every hour close for each
day that still lies wholly inside the window (all its jobs are still there), frozen after. The
desk's own tallies (assignments, rejections, overturned rejections, gate failures, copies,
deliveries, unfinished rounds) are lifetime counts already.

**Imports** (devices other projects imported) do not exist yet: the answer says so.

**Lanes** (DESIGN.md "Open lanes"). Each miner's answer names its ``lane`` and whether the lanes
are open, its ``rating`` (the value, the threshold, its distance from it, the jobs it counts and
how many are padded), its ``weight`` (the dated points and its share), its dated point
``changes`` (newest first) and its ``improvement`` work. With the lanes closed these are computed
and shown, and decide nothing.

**Privacy.** A miner sees its own jobs' signals as kinds and counts, and the votes with their
evidence; never a client's identity, a flag's words, or anything of another miner but the public
leaderboard (:func:`network`).

``cadmind-miner-stats`` (:func:`main`) asks the validator for the calling hotkey's stats with a
``btauth/1``-signed request and checks the validator's signature on the answer.
"""

from __future__ import annotations

import calendar
import json
import statistics
import sys
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from .scoring import (
    CONSTANTS,
    HOUR_MS,
    PAD_JOBS,
    THRESHOLD,
    WINDOW_H,
    JobOutcome,
    lane_of,
    rated,
    rating_of,
)

DAY_MS = 24 * HOUR_MS
JOBS_SHOWN = 100
DAYS_SHOWN = 30
MAX_HOTKEYS = 20
CHANGES_DAYS = 30
CHANGES_SHOWN = 200
"""a miner's dated point changes shown: the last 30 days, at most 200, newest first"""

COUNTERS = (
    "assigned",
    "delivered",
    "not_finished",
    "gate_failed",
    "rejected",
    "overturned",
    "timeouts",
    "copies",
    "rated",
    "stars_mean",
    "downloaded",
    "changes",
    "reruns",
    "refunds",
    "refunds_quality",
    "voted",
    "vote_mean",
    "score_sum",
)
_SUMS = ("stars_sum", "vote_sum")
"""what a rollup row carries besides the counters, for the means"""
ROLLED = (
    "delivered",
    "timeouts",
    "rated",
    "downloaded",
    "changes",
    "reruns",
    "refunds",
    "refunds_quality",
    "voted",
    "score_sum",
    *_SUMS,
)
"""what a day's rollup row counts, from the ledger's outcomes"""

FORMULA = {
    "text": (
        "Every job is read as one event, worth rating points (your standing) and weight points"
        " (your pay). A client job: delivered and passed the validator's Watt gate, the client"
        " silent: 0.5 and 0.5; downloaded by its client, or its latest stars 3-5: 1 and 1; its"
        " latest stars 1-2, or a refund granted for its quality: 0 and 0 (a rating or a quality"
        " refund outranks a download; only the job's own client scores). Not delivered -- failed"
        " the gate, timed out, handed back, a copy: 0 and 0. An improvement: judged at least one"
        " level above the delivered version, its offer pending: 0.5 and 0.25; the client accepts"
        " it: 1 and 1 (then rated 1-2 stars or refunded for its quality: 0 and 0); the client"
        " answers try again: 0 and 0; not interested, or the offer withdrawn: it keeps 0.5 and"
        " 0.25; a try that failed: 0 weight points, and for the rating it depends why (see"
        " rating), except a repeat-served device: an improvement try that ends as an honest miss"
        " (not judged a level higher, failed the gate, timed out) on a device the same hotkey had"
        " already tried before earns 0.25 weight points, and is still not counted in the rating"
        " -- being served a device again is the network's choice, not yours. A device you"
        " reject, before accepting its job, is not counted at all."
    ),
    "rating": (
        "rating = the rating points of your jobs that ended in the last 7 days / their number,"
        " fewer than 10 jobs counted as 10 (the missing ones 0). An improvement try that was not"
        " judged a level higher, failed the gate or timed out is not one of those jobs, so trying"
        " never lowers your rating; a copy, a try the platform refused, and a client job that"
        " was not delivered count at 0. At or above the threshold you are in the production lane;"
        " below it, in the improvement lane"
    ),
    "weight": (
        "weight = the sum of your weight-point changes dated in the last 7 days, whatever the"
        " age of the job they are about, never below zero: a change of points is dated when it"
        " happens. A repeat-served honest miss adds 0.25, dated its end"
    ),
    "share": (
        "share = your part of the current vector; proportional to weight under the history rule"
    ),
    "parts": {
        "event": "the event that decides a job's points now (a key of constants.points)",
        "signal": "what decided a delivered job's points: none, download, stars or refund;"
        " on an improvement, the answer to its offer",
        "failed": "why an attempt scored 0: reject, gate, timeout, copy, refused or not_better",
        "repeat": "true on an honest miss on a device the same hotkey had already tried"
        " (event improvement_repeat_miss: 0.25 weight points)",
    },
    "votes": "the validators' votes are shown and published; they never score a client job."
    " On an improvement the judge is a filter only: it decides whether an offer is made",
}


def day_of(ms: int) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ms / 1000))


def day_start(day: str) -> int:
    return calendar.timegm(time.strptime(day, "%Y-%m-%d")) * 1000


def _empty() -> dict[str, float]:
    return {k: 0 for k in (*COUNTERS, *_SUMS) if k not in ("stars_mean", "vote_mean")}


def _signals(o: JobOutcome) -> dict[str, Any]:
    sig = o.signals or []
    stars = [int(x["stars"]) for x in sig if x.get("kind") == "stars" and x.get("stars")]
    return {
        "stars": stars,
        "downloaded": any(x.get("kind") == "download" and not x.get("by") for x in sig),
        "changes": sum(1 for x in sig if x.get("kind") == "change"),
        "reruns": sum(1 for x in sig if x.get("kind") == "rerun"),
        "refunds": sum(1 for x in sig if x.get("kind") == "refund"),
        "refunds_quality": sum(
            1 for x in sig if x.get("kind") == "refund" and x.get("quality") is True
        ),
    }


def outcome_row(o: JobOutcome, vote: float | None = None) -> dict[str, float]:
    """One scored outcome's contribution to a day's rollup (``vote``: its ``V``, shown, never
    scored)."""
    r = _empty()
    if o.lane != "production":  # the counters are the client work's; improvement has its own
        return r
    if (
        o.kind == "timeout" and not o.void
    ):  # a void timeout counts for nothing (the operator's clear)
        r["timeouts"] = 1
    if not o.passed:
        return r
    r["delivered"] = 1
    r["score_sum"] = float(o.s)
    sig = _signals(o)
    if sig["stars"]:
        r["rated"], r["stars_sum"] = 1, sig["stars"][-1]
    r["downloaded"] = 1 if sig["downloaded"] else 0
    for k in ("changes", "reruns", "refunds", "refunds_quality"):
        r[k] = sig[k]
    if vote is not None:
        r["voted"], r["vote_sum"] = 1, float(vote)
    return r


def _add(into: dict[str, float], row: Mapping[str, Any]) -> None:
    for k, v in row.items():
        if k in into and isinstance(v, int | float):
            into[k] += v


def _finish(c: dict[str, float]) -> dict[str, Any]:
    out: dict[str, Any] = {k: c.get(k, 0) for k in COUNTERS if k not in ("stars_mean", "vote_mean")}
    out["stars_mean"] = round(c["stars_sum"] / c["rated"], 3) if c.get("rated") else None
    out["vote_mean"] = round(c["vote_sum"] / c["voted"], 4) if c.get("voted") else None
    out["score_sum"] = round(float(out["score_sum"]), 6)
    return {k: out[k] for k in COUNTERS}


def rollup(
    outcomes: Iterable[JobOutcome],
    now_ms: int,
    vote_of: Callable[[str], float | None] | None = None,
) -> dict[str, dict[str, float]]:
    """``{"<day>/<hotkey>": row}`` for every day still wholly inside the window (``vote_of``: a
    job's vote, for the vote counters)."""
    cutoff = now_ms - WINDOW_H * HOUR_MS
    rows: dict[str, dict[str, float]] = {}
    for o in outcomes:
        day = day_of(o.ended_ms)
        if day_start(day) < cutoff:
            continue
        vote = vote_of(o.job) if vote_of is not None and o.passed else None
        _add(rows.setdefault(f"{day}/{o.hotkey}", _empty()), outcome_row(o, vote))
    return rows


class MinerStats:
    """The stats of the miners the desk knows, as :func:`doc` answers them."""

    def __init__(
        self,
        desk: Any,
        *,
        reviewer: Any = None,
        uids: Callable[[], Mapping[str, int]] = dict,
        coldkeys: Callable[[], Mapping[str, str]] = dict,
        current: Callable[[], Mapping[str, Any]] | None = None,
        votes_mode: str = "shadow",
    ) -> None:
        self.desk, self.reviewer = desk, reviewer
        self.uids, self.coldkeys = uids, coldkeys
        self.current = current or self._current
        self.votes_mode = votes_mode
        self._frozen: dict[str, dict[str, float]] = {}

    def _lanes_open(self) -> bool:
        return bool(getattr(self.desk, "lanes_open", False))

    # -- the rollup ----------------------------------------------------------------------------

    def _votes(self) -> dict[str, list[dict[str, Any]]]:
        """Every vote by job, read once per answer: reading them per job made one answer read the
        whole vote table once for each delivered job, so it grew with jobs times votes."""
        return self.reviewer.votes_by_job() if self.reviewer is not None else {}

    def _vote_of(self, job: str, votes: Mapping[str, list[dict[str, Any]]]) -> float | None:
        """A delivered job's vote ``V`` (shown, never scored); None without a reviewer or a vote."""
        if self.reviewer is None:
            return None
        v = self.reviewer.standing_from(votes.get(job, ())).get("V")
        return None if v is None else float(v)

    def _store(self) -> Any:
        return getattr(self.desk, "store", None)

    def _current(self) -> Mapping[str, Any]:
        store = self._store()
        if store is not None:
            return store.get("meta", "current_vector") or {}
        return getattr(self.desk.ledger, "current", {}) or {}

    def roll(self, now_ms: int | None = None) -> int:
        """At the hour's close: rewrite the rows of the days still wholly in the window (frozen
        after). Answers how many rows were written."""
        now = self.desk.now_ms() if now_ms is None else now_ms
        votes = self._votes()
        fresh = rollup(self.desk.ledger.outcomes, now, lambda j: self._vote_of(j, votes))
        cutoff = now - WINDOW_H * HOUR_MS
        store = self._store()
        old = store.items("miner_day") if store is not None else dict(self._frozen)
        for key in old:
            if day_start(key.split("/", 1)[0]) >= cutoff and key not in fresh:
                if store is not None:
                    store.delete("miner_day", key)
                self._frozen.pop(key, None)
        for key, row in fresh.items():
            if store is not None:
                store.put("miner_day", key, row)
            self._frozen[key] = row
        return len(fresh)

    def _days(
        self, now_ms: int, votes: Mapping[str, list[dict[str, Any]]]
    ) -> dict[str, dict[str, float]]:
        """Every rollup row: the frozen ones as stored, the window's ones fresh."""
        store = self._store()
        stored = store.items("miner_day") if store is not None else dict(self._frozen)
        cutoff = now_ms - WINDOW_H * HOUR_MS
        rows = {k: v for k, v in stored.items() if day_start(k.split("/", 1)[0]) < cutoff}
        rows.update(rollup(self.desk.ledger.outcomes, now_ms, lambda j: self._vote_of(j, votes)))
        return rows

    # -- counters -------------------------------------------------------------------------------

    def _window(
        self,
        hotkey: str,
        since_ms: int,
        outcomes: list[JobOutcome],
        votes: Mapping[str, list[dict[str, Any]]],
    ) -> dict[str, Any]:
        c = _empty()
        # a void rejection (a confirmed decline, or the operator's) is not counted as one
        void = {o.job for o in outcomes if o.hotkey == hotkey and o.kind == "reject" and o.void}
        void_copy = {o.job for o in outcomes if o.hotkey == hotkey and o.kind == "copy" and o.void}
        # a void gate failure or timeout (the operator's clear, `Desk.clear`) is not counted either
        void_any = {(o.job, o.kind) for o in outcomes if o.hotkey == hotkey and o.void}
        with self.desk._lock:  # noqa: SLF001 -- the desk's own lock, read only
            for j in self.desk.jobs.values():
                last = j.attempts[-1] if j.attempts else None
                for a in j.attempts:
                    if a.hotkey != hotkey or a.assigned_ms < since_ms:
                        continue
                    if j.kind != "client":
                        continue
                    c["assigned"] += 1
                    if a.kind == "reject":
                        c["rejected"] += 0 if j.job in void else 1
                    elif a.kind == "gate":
                        c["gate_failed"] += 0 if (j.job, "gate") in void_any else 1
                    elif a.kind == "copy":
                        c["copies"] += 0 if j.job in void_copy else 1
                    if (
                        a is last
                        and a.kind in ("gate", "timeout")
                        and j.result.get("label") == "not finished"
                        and (j.job, a.kind) not in void_any
                    ):
                        c["not_finished"] += 1
        passed_by_other = {o.job for o in outcomes if o.passed and o.hotkey != hotkey}
        for o in outcomes:
            if o.hotkey != hotkey or o.ended_ms < since_ms:
                continue
            _add(c, outcome_row(o, self._vote_of(o.job, votes) if o.passed else None))
            if o.kind == "reject" and not o.void and o.job in passed_by_other:
                c["overturned"] += 1
        return _finish(c)

    def _lifetime(
        self, hotkeys: Iterable[str], days: Mapping[str, Mapping[str, float]]
    ) -> dict[str, Any]:
        hks = set(hotkeys)
        c = _empty()
        for key, row in days.items():
            if key.split("/", 1)[1] in hks:
                _add(c, {k: row.get(k, 0) for k in ROLLED})
        d = self.desk
        with d._lock:  # noqa: SLF001
            for hk in hks:
                c["assigned"] += d.assigned.get(hk, 0)
                c["rejected"] += d.rejected.get(hk, 0)
                c["overturned"] += d.overturned.get(hk, 0)
                c["gate_failed"] += d.failed.get(hk, 0)
                c["copies"] += d.copied.get(hk, 0)
                c["not_finished"] += getattr(d, "not_finished", {}).get(hk, 0)
        return _finish(c)

    # -- the answer -----------------------------------------------------------------------------

    def formula(self) -> dict[str, Any]:
        return {
            **FORMULA,
            "votes_mode": self.votes_mode,
            "constants": CONSTANTS,
        }

    def docs(self, hotkeys: Iterable[str]) -> dict[str, Any]:
        """``{at_ms, formula, miners: {hotkey: doc}}`` for up to :data:`MAX_HOTKEYS` hotkeys."""
        wanted = [h for h in dict.fromkeys(hotkeys) if h][:MAX_HOTKEYS]
        now = self.desk.now_ms()
        window, weight, average = self.desk.ledger.snapshot(now)
        ratings = self.desk.ledger.ratings(now)
        votes = self._votes()
        days = self._days(now, votes)
        uids, cold = dict(self.uids() or {}), dict(self.coldkeys() or {})
        cur = dict(self.current() or {})
        vec = {str(k): float(v) for k, v in (cur.get("by_hotkey") or {}).items()}
        total = sum(vec.values())
        ranked = sorted((h for h, w in weight.items() if w > 0), key=lambda h: -weight[h])
        keys = self.desk.key_standing(wanted)
        return {
            "at_ms": now,
            "formula": self.formula(),
            "miners": {
                hk: {
                    **self._doc(
                        hk,
                        now,
                        window,
                        weight,
                        average,
                        days,
                        uids,
                        cold,
                        vec,
                        total,
                        ranked,
                        votes,
                        ratings,
                    ),
                    # its own key request and place on the waitlist (0.6.10), None if it never asked
                    "key_request": keys.get(hk),
                }
                for hk in wanted
            },
        }

    def _doc(
        self,
        hk: str,
        now: int,
        window: list[JobOutcome],
        weight: Mapping[str, float],
        average: Mapping[str, float],
        days: Mapping[str, Mapping[str, float]],
        uids: Mapping[str, int],
        cold: Mapping[str, str],
        vec: Mapping[str, float],
        total: float,
        ranked: list[str],
        votes: Mapping[str, list[dict[str, Any]]],
        ratings: Mapping[str, float],
    ) -> dict[str, Any]:
        d = self.desk
        m = d.miners.get(hk)
        ck = str(cold.get(hk) or "")
        siblings = {h for h, c in cold.items() if ck and c == ck} | {hk}
        pol = d.abuse
        seen = d.abuse_seen.get(hk, {})

        def since_strike(name: str, count: int) -> int:
            return max(0, count - int(seen.get(name, 0)))

        mine = sorted((o for o in window if o.hotkey == hk), key=lambda o: -o.ended_ms)
        counted = [o for o in mine if rated(o, now)]
        value = rating_of(ratings, hk)
        book = getattr(d, "improvement_book", None)
        since = now - WINDOW_H * HOUR_MS
        tries = [o for o in d.ledger.outcomes if o.hotkey == hk and o.lane == "improvement"]
        changes = d.ledger.changes(now, hk, now - CHANGES_DAYS * DAY_MS)
        with d._lock:  # noqa: SLF001 -- the desk's own lock, read only
            live = next(
                (
                    j
                    for j in d.jobs.values()
                    if j.kind == "improvement" and j.target == hk and j.state != "done"
                ),
                None,
            )
        return {
            "hotkey": hk,
            "coldkey": ck,
            "uid": uids.get(hk),
            "registered": hk in uids,
            "admitted": bool(m and m.admitted),
            "lane": lane_of(value),
            "lanes_open": self._lanes_open(),
            "rating": {
                "value": round(value, 6),
                "threshold": THRESHOLD,
                "distance": round(value - THRESHOLD, 6),
                "counted": len(counted),
                "padded": max(0, PAD_JOBS - len(counted)),
                "jobs": [
                    {
                        "job": o.job,
                        "ended_ms": o.ended_ms,
                        "lane": o.lane,
                        "kind": o.kind,
                        "event": str(o.parts.get("event") or ""),
                        "s": o.s,
                        "w": o.w,
                    }
                    for o in counted[:JOBS_SHOWN]
                ],
            },
            "weight": {
                "points": round(float(weight.get(hk, 0.0)), 6),
                "share": round(vec.get(hk, 0.0) / total, 6) if total else 0.0,
                "rule": str(self.current().get("rule") or ""),
            },
            "changes": list(reversed(changes))[:CHANGES_SHOWN],
            "improvement": {
                "open": {
                    "job": live.job,
                    "device": str(live.improvement.get("device") or ""),
                    "level": live.improvement.get("level"),
                }
                if live is not None
                else None,
                "tries_7d": sum(1 for o in tries if o.ended_ms >= since),
                "pending": sum(1 for o in tries if o.parts.get("event") == "improvement_pending"),
                "accepted_7d": sum(
                    1
                    for c in changes
                    if c["at_ms"] >= since
                    and c["signal"] == "accepted"
                    and c["lane"] == "improvement"
                ),
                "rejected_devices_7d": book.rejected(hk, since) if book is not None else 0,
            },
            "last_seen_ms": int(m.last_seen_ms) if m else 0,
            "blocked_until_ms": int(m.blocked_until_ms) if m else 0,
            "standing": {
                "weight": round(float(weight.get(hk, 0.0)), 6),
                "average": round(float(average.get(hk, 0.0)), 6),
                "rank": ranked.index(hk) + 1 if hk in ranked else None,
                "miners": len(ranked),
                "share": round(vec.get(hk, 0.0) / total, 6) if total else 0.0,
                "rule": str(self.current().get("rule") or ""),
            },
            "abuse": {
                "copies": {
                    "count": since_strike("copies", d.copied.get(hk, 0)),
                    "limit": pol.copies,
                },
                "suspensions": {
                    "count": since_strike("suspensions", d.suspensions.get(hk, 0)),
                    "limit": pol.suspensions,
                },
                "admission_failures": {
                    "count": since_strike("admission_failures", d.admission_failed.get(hk, 0)),
                    "limit": pol.admission_failures,
                },
                "overturned": {
                    "count": since_strike("overturned", d.overturned.get(hk, 0)),
                    "limit": pol.overturned,
                },
                "strikes": d.strikes.get(hk, 0),
            },
            "windows": {
                "24h": self._window(hk, now - DAY_MS, window, votes),
                "7d": self._window(hk, now - WINDOW_H * HOUR_MS, window, votes),
                "lifetime": self._lifetime([hk], days),
            },
            "coldkey_lifetime": self._lifetime(siblings, days),
            "days": self._daily(hk, days, now),
            "jobs": [self._job(o, votes) for o in mine[:JOBS_SHOWN]],
            "failures": d.failures(hk),
            "imports": {"available": False, "note": "imports: not available yet"},
        }

    @staticmethod
    def _daily(hk: str, days: Mapping[str, Mapping[str, float]], now: int) -> list[dict[str, Any]]:
        out = []
        for i in range(DAYS_SHOWN - 1, -1, -1):
            day = day_of(now - i * DAY_MS)
            row = days.get(f"{day}/{hk}") or {}
            out.append(
                {
                    "day": day,
                    "delivered": int(row.get("delivered", 0)),
                    "score_sum": round(float(row.get("score_sum", 0.0)), 6),
                }
            )
        return out

    def _job(self, o: JobOutcome, by_job: Mapping[str, list[dict[str, Any]]]) -> dict[str, Any]:
        votes: dict[str, Any] = {"V": None, "count": 0, "items": []}
        if self.reviewer is not None and o.passed:
            from .votes import full_votes  # noqa: PLC0415

            votes = {
                **self.reviewer.standing_from(by_job.get(o.job, ())),
                "items": full_votes(list(by_job.get(o.job, ()))),
            }
        return {
            "job": o.job,
            "ended_ms": o.ended_ms,
            "kind": o.kind,
            "lane": o.lane,
            "on_time": o.on_time,
            "s": o.s,
            "w": o.w,
            "parts": dict(o.parts),
            "signals": _signals(o),
            "votes": votes,
        }

    def network(self) -> dict[str, Any]:
        """The public leaderboard: every weighted or admitted miner by hotkey (with the lanes
        open, every eligible one) -- its share of the current vector, weight (the dated points of
        7 days), average points per job, its lane and rating, 7-day deliveries, the improvements
        its clients accepted (7 days and ever), mean stars and mean vote (shown, never scored) --
        and the waitlist, each place's UID and position."""
        now = self.desk.now_ms()
        window, weight, average = self.desk.ledger.snapshot(now)
        ratings = self.desk.ledger.ratings(now)
        since = now - WINDOW_H * HOUR_MS
        accepted_7d: dict[str, int] = defaultdict(int)
        for c in self.desk.ledger.changes(now):
            if c["signal"] == "accepted" and c["lane"] == "improvement" and c["at_ms"] >= since:
                accepted_7d[c["hotkey"]] += 1
        accepted = dict(getattr(self.desk, "improvements_accepted", {}) or {})
        weighted = getattr(self.desk, "weighted", self.desk.admitted)
        cur = dict(self.current() or {})
        vec = {str(k): float(v) for k, v in (cur.get("by_hotkey") or {}).items()}
        total = sum(vec.values())
        uids = dict(self.uids() or {})
        by_job = self._votes()
        hks = {h for h, w in weight.items() if w > 0} | set(weighted()) | set(vec)
        rows = []
        for hk in hks:
            mine = [o for o in window if o.hotkey == hk and o.passed and o.lane == "production"]
            stars = [_signals(o)["stars"][-1] for o in mine if _signals(o)["stars"]]
            votes = [v for v in (self._vote_of(o.job, by_job) for o in mine) if v is not None]
            rows.append(
                {
                    "hotkey": hk,
                    "uid": uids.get(hk),
                    "share": round(vec.get(hk, 0.0) / total, 6) if total else 0.0,
                    "weight": round(float(weight.get(hk, 0.0)), 6),
                    "average": round(float(average.get(hk, 0.0)), 6),
                    "lane": lane_of(rating_of(ratings, hk)),
                    "rating": round(rating_of(ratings, hk), 6),
                    "delivered_7d": len(mine),
                    "improvements_accepted_7d": int(accepted_7d.get(hk, 0)),
                    "improvements_accepted": int(accepted.get(hk, 0)),
                    "stars_mean": round(statistics.fmean(stars), 3) if stars else None,
                    "vote_mean": round(statistics.fmean(votes), 4) if votes else None,
                }
            )
        rows.sort(key=lambda r: (-r["share"], -r["weight"], r["hotkey"]))
        for i, r in enumerate(rows):
            r["rank"] = i + 1
        places = getattr(self.desk, "waitlist_places", None)
        waitlist = [
            {"uid": uids.get(hk), "position": pos} for hk, pos in (places() if places else [])
        ]
        return {
            "at_ms": now,
            "hour": cur.get("hour"),
            "rule": cur.get("rule", ""),
            "lanes_open": self._lanes_open(),
            "launch_equal": bool(getattr(self.desk, "launch_equal", False)),
            # the weight ramp of the current vector: its start, length and how far (never who)
            "ramp": cur.get("ramp"),
            "miners": rows,
            # the waitlist by UID and place only: no hotkey, note, address or coldkey
            "waitlist": waitlist,
        }


def by_day(rows: Mapping[str, Mapping[str, float]]) -> dict[str, dict[str, float]]:
    """Rollup rows summed per day (every hotkey), for an operator's look."""
    out: dict[str, dict[str, float]] = defaultdict(_empty)
    for key, row in rows.items():
        _add(out[key.split("/", 1)[0]], row)
    return dict(out)


def _lane_line(out: Mapping[str, Any]) -> str:
    """The lane and rating line of the stats command ('' for an answer without them)."""
    r = out.get("rating")
    if not isinstance(r, Mapping):
        return ""
    imp = out.get("improvement") if isinstance(out.get("improvement"), Mapping) else {}
    return (
        f"{out['hotkey']}  lane {out.get('lane')} (lanes "
        f"{'open' if out.get('lanes_open') else 'closed'})  rating {float(r['value']):.3f} "
        f"(threshold {float(r['threshold']):g}, {r['counted']} job(s) counted, {r['padded']} "
        f"padded)  improvements: {imp.get('pending', 0)} pending, "
        f"{imp.get('accepted_7d', 0)} accepted in 7 days\n"
    )


def main(argv: list[str] | None = None) -> int:
    """``cadmind-miner-stats --validator URL --validator-hotkey SS58 --wallet.name W
    --wallet.hotkey H``: your hotkey's stats, the validator's signature on them checked."""
    import argparse  # noqa: PLC0415

    from .cli import add_wallet_args, wallet_kwargs  # noqa: PLC0415
    from .fake_miner import signed  # noqa: PLC0415

    ap = argparse.ArgumentParser(prog="cadmind-miner-stats")
    ap.add_argument("--validator", required=True, help="the einstein validator's base URL")
    ap.add_argument("--validator-hotkey", required=True, help="its hotkey (ss58)")
    add_wallet_args(ap)
    ap.add_argument("--uri", default="", help="a development key (//Alice) instead of a wallet")
    ap.add_argument("--json", action="store_true", help="the whole answer as JSON")
    a = ap.parse_args(argv if argv is not None else sys.argv[1:])
    if a.uri:
        from bittensor.sp_core import Keypair  # noqa: PLC0415

        key: Any = Keypair.create_from_uri(a.uri)
    else:
        import bittensor as bt  # noqa: PLC0415

        key = bt.Wallet(**wallet_kwargs(a)).hotkey
    code, out = signed(key, a.validator, "/v1/miners/stats", {}, a.validator_hotkey)
    if code != 200:
        why = out.get("error") if isinstance(out, dict) else out
        print(f"error {code}: {why}", file=sys.stderr)  # noqa: T201 -- a CLI
        return 1
    if a.json:
        print(json.dumps(out, indent=1))  # noqa: T201 -- a CLI
        return 0
    s, w = out["standing"], out["windows"]
    blocked = int(out.get("blocked_until_ms") or 0)
    print(  # noqa: T201
        f"{out['hotkey']}  registered {'yes' if out.get('registered') else 'no'}  "
        f"admitted {'yes' if out.get('admitted') else 'no'}"
        + (
            f"  blocked until {time.strftime('%Y-%m-%d %H:%M', time.gmtime(blocked / 1000))} UTC"
            if blocked
            else ""
        )
        + "\n"
        f"{out['hotkey']}  rank {s['rank']} of {s['miners']}  share {100 * s['share']:.2f}%  "
        f"weight {s['weight']:.4f}  average {s['average']:.3f}\n"
        + _lane_line(out)
        + "\n".join(
            f"{name:>8}: delivered {c['delivered']}, assigned {c['assigned']}, not finished "
            f"{c['not_finished']}, gate failed {c['gate_failed']}, rejected {c['rejected']}, "
            f"stars {c['stars_mean']}, vote {c['vote_mean']}, refunds {c['refunds']}"
            for name, c in w.items()
        )
        + f"\nimports: {out['imports']['note']}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
