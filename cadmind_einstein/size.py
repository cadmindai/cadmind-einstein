"""A delivery's size counts, as Watt answered them to the VALIDATOR'S OWN gate run (DESIGN.md
section 5, "Size").

The gate (:meth:`.desk.Desk._gate`) runs ``watt report`` itself on its fork of the frozen
workspace -- with the mutation guard, or the delivery's files only when the miner's record is a
full guard. From Watt's size reader (version 1) on, that run's JSON answer (``run["data"]``, as the
platform returns it to the validator) carries a ``size`` block, the same as the one it writes in
the report, with the digest the run built (on every run, a files-only one too)::

    "size": {"digest": "...", "version": 1, "musts": 8, "parts": 3, "bought": 2, "S": 13,
             "counted": {...}, "left_out": {...}}

``S`` = the must requirements + the made parts that serve one + the distinct bought items, not
fasteners or consumables, that serve one. Watt computes it from the compiled design, so the
validator never interprets a report itself: it reads the numbers and checks they hold together.

:func:`run_counts` reads it from the run's answer only: never a file in the workspace or its export
(``build/report.json`` there may be one the miner left), never the miner's ``submit``, never the
platform's record. The block's ``digest`` must be the one the gate passed. Anything else -- no
block (an older Watt), no digest in it or another one, a reader version this release does not know
(:data:`.scoring.SIZE` ``watt_versions``), counts that do not add up -- answers
{} and the delivery is size 1.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .scoring import SIZE

COUNTS = ("musts", "parts", "bought")
"""the three counts whose sum is ``S``"""
MAX_COUNT = 100_000
"""a count above this is not a design's: the block is not read"""


def _count(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_COUNT:
        return None
    return value


def block_counts(block: Any, rule: Mapping[str, Any] = SIZE) -> dict[str, int]:
    """``{version, musts, parts, bought, S}`` of a ``size`` block, or {}: not an object, a reader
    version not in ``rule["watt_versions"]``, a count that is not a whole number from 0, or an
    ``S`` that is not their sum."""
    if not isinstance(block, Mapping):
        return {}
    version = block.get("version")
    if isinstance(version, bool) or version not in list(rule.get("watt_versions") or ()):
        return {}
    got = {k: _count(block.get(k)) for k in (*COUNTS, "S")}
    if any(v is None for v in got.values()):
        return {}
    if got["S"] != sum(int(got[k] or 0) for k in COUNTS):
        return {}
    return {"version": int(version), **{k: int(v or 0) for k, v in got.items()}}


def run_counts(data: Any, digest: str, rule: Mapping[str, Any] = SIZE) -> dict[str, int]:
    """The size counts of the validator's own gate run (:func:`block_counts` of ``data["size"]``,
    ``data`` being the run's JSON answer) for ``digest``, the digest the gate passed; {} when there
    is no block, it does not read, or its ``digest`` is missing or another one."""
    if not isinstance(data, Mapping) or not digest:
        return {}
    block = data.get("size")
    if not isinstance(block, Mapping):
        return {}
    if str(block.get("digest") or "") != digest:
        return {}
    return block_counts(block, rule)
