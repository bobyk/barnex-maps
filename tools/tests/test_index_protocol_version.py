#!/usr/bin/env python3
"""Tests for the generated `protocol_version` field in index.json entries.

    python3 -m unittest discover -s tools/tests -v
"""
from __future__ import annotations

import argparse
import json
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
sys.path.insert(0, str(REPO / "tools"))

import update_index as ui  # noqa: E402

FIX = HERE / "fixtures" / "protocol_version"


def entry(name: str) -> dict:
    return {
        "vendor": "Test",
        "file": f"{name}.json",
        "label": name,
        "status": "unverified",
        "source": [],
        "sha256": "",
    }


class ProtocolVersionTests(unittest.TestCase):
    def test_index_entries_carry_protocol_version(self):
        index = json.loads((REPO / "index.json").read_text())
        self.assertTrue(index["maps"])
        for e in index["maps"]:
            doc = json.loads((REPO / e["file"]).read_text())
            self.assertEqual(e.get("protocol_version"), doc["protocol_version"], e["file"])

    def test_duplicate_protocol_version_is_a_problem(self):
        index = {"maps": [entry("dup_a"), entry("dup_b")]}
        problems: list[str] = []
        ui.process_maps_index(index, argparse.Namespace(check=False), problems, FIX)
        self.assertTrue(any("duplicate protocol_version" in p for p in problems), problems)

    def test_stale_value_is_a_problem_with_check(self):
        e = entry("dup_a")
        e["protocol_version"] = "old"
        problems: list[str] = []
        ui.process_maps_index({"maps": [e]}, argparse.Namespace(check=True), problems, FIX)
        self.assertTrue(any("protocol_version in index is stale" in p for p in problems), problems)

    def test_missing_value_is_filled_without_check(self):
        e = entry("dup_a")
        problems: list[str] = []
        changed = ui.process_maps_index({"maps": [e]}, argparse.Namespace(check=False), problems, FIX)
        self.assertTrue(changed)
        self.assertEqual(e["protocol_version"], "solis_hybrid_v1")


if __name__ == "__main__":
    unittest.main()
