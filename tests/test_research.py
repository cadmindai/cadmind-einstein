"""The workspace's research as the builder's ``research_sources`` tool lists it."""

from __future__ import annotations

import io
import unittest
import zipfile
from typing import Any
from unittest import mock

from cadmind_einstein import fetch_mcp, research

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

## Sources
- the maker's drawing gives the width | a | b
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


class TestSources(unittest.TestCase):
    def test_each_source_is_counted_by_the_values_that_cite_it(self) -> None:
        got = research.sources_of(*research.project_files(export_zip()))
        by = {s["id"]: s["cited"] for s in got["sources"]}
        self.assertEqual(by, {"maker": 3, "spread": 0})
        self.assertEqual(got["uncited"], ["spread"])
        self.assertEqual(got["undeclared_assets"], ["assets/orphan.html"])
        self.assertEqual(
            [(e["at"], e["v"]) for e in got["world_estimates"]],
            [("spec/world.toml: world.item.envelope[0].x", "60 mm")],
        )  # a sized estimate only: the count of contacts is no size
        text = research.sources_text(got)
        self.assertIn("source `spread` (web): The standard's sizes: CITED BY NO VALUE", text)
        self.assertIn("source `maker` (drawing): The maker's drawing: cited by 3 value(s)", text)
        self.assertIn("stored files no source declares (1): assets/orphan.html", text)
        self.assertIn("world.item.envelope[0].x = 60 mm (estimate: such things are about", text)

    def test_an_export_at_its_root_reads_the_same(self) -> None:
        self.assertEqual(
            research.project_files(export_zip(top="")),
            research.project_files(export_zip(top="ag-1/")),
        )

    def test_a_note_naming_a_source_is_no_citation(self) -> None:
        notes = NOTES + "\nThe spread source says 38 mm necks exist.\n'spread'\n"
        got = research.sources_of(*research.project_files(export_zip(**{"DESIGN-NOTES.md": notes})))
        self.assertEqual(got["uncited"], ["spread"])

    def test_the_local_server_lists_them_for_the_builder(self) -> None:
        server = fetch_mcp.Server("https://platform.example", "k")
        call = {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": fetch_mcp.SOURCES_TOOL, "arguments": {"workspace": "ag-1"}},
        }
        with mock.patch.object(research, "workspace_export", lambda *_a, **_k: export_zip()) as _:
            out = server.handle(call)
        assert out is not None
        self.assertNotIn("isError", out["result"])
        self.assertIn("CITED BY NO VALUE", out["result"]["content"][0]["text"])

        def down(*_a: Any, **_k: Any) -> bytes:
            raise OSError("down")

        with mock.patch.object(research, "workspace_export", down):
            out = server.handle(call)
        assert out is not None
        self.assertTrue(out["result"]["isError"])
        bad = dict(
            call, params={"name": fetch_mcp.SOURCES_TOOL, "arguments": {"workspace": "../x"}}
        )
        out = server.handle(bad)
        assert out is not None
        self.assertTrue(out["result"]["isError"])


if __name__ == "__main__":
    unittest.main()
