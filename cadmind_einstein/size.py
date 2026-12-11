"""A delivery's size counts, as Watt wrote them in the report of the VALIDATOR'S OWN gate run
(DESIGN.md section 5, "Size").

The gate (:meth:`.desk.Desk._gate`) runs ``watt report`` itself on its fork of the frozen
workspace -- with the mutation guard, or the delivery's files only when the miner's record is a
full guard -- and that run writes the fork's ``build/report.json``; the validator then exports its
fork (the export every later check of the delivery reads). From Watt's size reader (version 1) on,
the report carries a ``size`` block::

    "size": {"version": 1, "musts": 8, "parts": 3, "bought": 2, "S": 13,
             "counted": {...}, "left_out": {...}}

``S`` = the must requirements + the made parts that serve one + the distinct bought items, not
fasteners or consumables, that serve one. Watt computes it from the compiled design, so the
validator never interprets the report itself: it reads the numbers and checks they hold together.

:func:`counts_of` reads it from that export only: never the miner's ``submit``, never the platform's
record. The report must be of the digest the gate passed. Anything else -- no block (an older
Watt), a reader version this release does not know (:data:`.scoring.SIZE` ``watt_versions``),
counts that do not add up, a report that cannot be read -- answers {} and the delivery is size 1.
Pure: the caller hands in the export's bytes.
"""

from __future__ import annotations

import io
import json
import zipfile
from collections.abc import Mapping
from typing import Any

from .answers import MAX_REPORT_BYTES, _project_entries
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
    """``{version, musts, parts, bought, S}`` of a report's ``size`` block, or {}: not an object,
    a reader version not in ``rule["watt_versions"]``, a count that is not a whole number from 0,
    or an ``S`` that is not their sum."""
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


def counts_of(export: bytes, digest: str, rule: Mapping[str, Any] = SIZE) -> dict[str, int]:
    """The size counts of the validator's own export of its fork (:func:`block_counts` of its
    ``build/report.json``), when that report is of ``digest`` (the digest the gate passed); {}
    otherwise."""
    if not export or not digest:
        return {}
    try:
        with zipfile.ZipFile(io.BytesIO(export)) as z:
            info = _project_entries(z).get("build/report.json")
            if info is None or info.file_size > MAX_REPORT_BYTES:
                return {}
            report = json.loads(z.read(info))
    except (zipfile.BadZipFile, OSError, ValueError, RecursionError):
        return {}
    if not isinstance(report, Mapping) or str(report.get("digest") or "") != digest:
        return {}
    return block_counts(report.get("size"), rule)
