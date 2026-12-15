"""The workspace's research as it stands, for the builder's ``research_sources`` tool
(:mod:`.fetch_mcp`): each ``[source.<id>]`` of spec/ with the number of values that cite it, the
stored files no source declares, and the sizes of the client's things that are estimates, read
from the workspace's export drawn with the miner's own agent key.

The module is standard library only.
"""

from __future__ import annotations

import io
import re
import tomllib
import urllib.request
import zipfile
from collections.abc import Iterable, Mapping
from typing import Any

EXPORT_TIMEOUT_S = 120
MAX_EXPORT_BYTES = 200_000_000
MAX_TEXT_BYTES = 2_000_000
MAX_LISTED = 25
"""the most sources, files or estimates listed one by one (the rest are counted)"""

_LENGTH = re.compile(r"\d\s*(mm|cm|m|in|inch|inches|ft|°|deg)\b", re.IGNORECASE)


def project_files(export: bytes) -> tuple[dict[str, str], list[str]]:
    """``(text files, assets)`` of a workspace export (a zip; its project at the root or under one
    directory): DESIGN-NOTES.md and the text of spec/, src/ and tests/ by their path in the
    project (vendored parts under subprojects/ left out), and the names under assets/."""
    texts: dict[str, str] = {}
    assets: list[str] = []
    with zipfile.ZipFile(io.BytesIO(export)) as z:
        infos = [i for i in z.infolist() if not i.is_dir()]
        if sum(i.file_size for i in infos) > MAX_EXPORT_BYTES:
            raise ValueError("the export is larger than the miner reads")
        tops = {i.filename.split("/", 1)[0] for i in infos if "/" in i.filename}
        top = ""
        if len(tops) == 1 and all("/" in i.filename for i in infos):
            only = next(iter(tops))
            if only not in ("brief", "spec", "src", "tests", "assets", "build"):
                top = only + "/"
        for info in infos:
            rel = info.filename.removeprefix(top)
            if ".." in rel.split("/") or rel.startswith("/"):
                continue
            if rel.startswith("assets/") and rel.count("/") == 1:
                assets.append(rel)
            elif (
                rel == "DESIGN-NOTES.md"
                or (rel.startswith("spec/") and rel.endswith(".toml"))
                or (rel.startswith(("src/", "tests/")) and rel.endswith(".py"))
            ) and info.file_size <= MAX_TEXT_BYTES:
                texts[rel] = z.read(info).decode("utf-8", errors="replace")
    return texts, sorted(assets)


def _toml(text: str) -> dict[str, Any]:
    try:
        return tomllib.loads(text)
    except (tomllib.TOMLDecodeError, ValueError):
        return {}


def _estimates(node: Any, path: str) -> Iterable[tuple[str, str, str]]:
    """``(path, value, why)`` of each sized value under ``node`` whose ``from`` is an estimate."""
    if isinstance(node, dict):
        said = node.get("from")
        whys = said if isinstance(said, list) else [said]
        if "v" in node and any(isinstance(w, str) and w.startswith("estimate:") for w in whys):
            value = str(node.get("v"))
            if _LENGTH.search(value):
                why = next(w for w in whys if isinstance(w, str) and w.startswith("estimate:"))
                yield path, value, why[len("estimate:") :].strip()
            return
        for k, v in node.items():
            yield from _estimates(v, f"{path}.{k}" if path else str(k))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _estimates(v, f"{path}[{i}]")


def sources_of(texts: Mapping[str, str], assets: Iterable[str]) -> dict[str, Any]:
    """The workspace's research as it stands: each ``[source.<id>]`` of spec/ with the number of
    values that cite it (``cite:<id>``, or ``"<id>"`` as a reading's source) in spec/, src/ and
    tests/; the files under assets/ no source declares; and each sized value of the client's
    things (spec/world*.toml) whose ``from`` is an estimate."""
    sources: dict[str, dict[str, Any]] = {}
    for path, text in sorted(texts.items()):
        if not path.startswith("spec/"):
            continue
        for sid, rec in (_toml(text).get("source") or {}).items():
            if isinstance(rec, dict):
                sources[str(sid)] = {
                    "id": str(sid),
                    "kind": str(rec.get("kind") or ""),
                    "title": str(rec.get("title") or "")[:100],
                    "asset": str(rec.get("asset") or ""),
                    "cited": 0,
                }
    body = "\n".join(
        ln
        for path, text in texts.items()
        if path != "DESIGN-NOTES.md"
        for ln in text.splitlines()
        if not ln.lstrip().startswith("[")  # a table's own header names its id
    )
    for sid, rec in sources.items():
        e = re.escape(sid)
        rec["cited"] = len(re.findall(rf"cite:{e}\b|[\"']{e}[\"']", body))
    declared = {rec["asset"] for rec in sources.values() if rec["asset"]}
    undeclared = [a for a in assets if a not in declared]
    estimates = [
        {"at": f"{path}: {at}", "v": v, "why": why[:120]}
        for path, text in sorted(texts.items())
        if re.fullmatch(r"spec/world[^/]*\.toml", path)
        for at, v, why in _estimates(_toml(text), "")
    ]
    listed = list(sources.values())
    return {
        "sources": listed,
        "uncited": [s["id"] for s in listed if not s["cited"]],
        "undeclared_assets": undeclared,
        "world_estimates": estimates,
        "notes": "DESIGN-NOTES.md" in texts,
    }


def sources_text(got: Mapping[str, Any]) -> str:
    """The research list as the builder reads it."""
    out = ["The workspace's research, listed by the miner from its export:"]
    src = list(got.get("sources") or [])
    if not src:
        out.append("- no [source.<id>] record in spec/.")
    for s in src[:MAX_LISTED]:
        n = int(s.get("cited") or 0)
        cited = f"cited by {n} value(s)" if n else "CITED BY NO VALUE"
        out.append(f"- source `{s['id']}` ({s.get('kind') or '?'}): {s.get('title')!s}: {cited}")
    if len(src) > MAX_LISTED:
        more = sum(1 for s in src[MAX_LISTED:] if not s.get("cited"))
        out.append(f"- and {len(src) - MAX_LISTED} more ({more} cited by no value)")
    files = list(got.get("undeclared_assets") or [])
    if files:
        shown = ", ".join(files[:MAX_LISTED]) + (" ..." if len(files) > MAX_LISTED else "")
        out.append(f"- stored files no source declares ({len(files)}): {shown}")
    est = list(got.get("world_estimates") or [])
    if est:
        out.append(f"- sizes of the client's things that are estimates ({len(est)}):")
        out += [f"  - {e['at']} = {e['v']} (estimate: {e['why']})" for e in est[:MAX_LISTED]]
        if len(est) > MAX_LISTED:
            out.append(f"  - and {len(est) - MAX_LISTED} more")
    if not got.get("notes"):
        out.append("- no DESIGN-NOTES.md")
    return "\n".join(out)


def workspace_export(
    platform: str, key: str, ws: str, *, timeout: float = EXPORT_TIMEOUT_S
) -> bytes:
    """The workspace's export (a zip), with the miner's agent key; raises on any failure."""
    req = urllib.request.Request(  # noqa: S310 -- the operator's own platform URL
        platform.rstrip("/") + f"/api/agent/workspaces/{ws}/export",
        headers={"Authorization": "Bearer " + key},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310
        return bytes(r.read(MAX_EXPORT_BYTES + 1))
