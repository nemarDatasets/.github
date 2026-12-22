#!/usr/bin/env python3
"""The identifier screen must run a scanner that reads STORAGE_ROOT.

RED ON PURPOSE until the pin moves: it warns against a merge before the nemar-cli
release this change needs. It cannot stop one, because main has no required checks;
the draft state of the pull request is what holds it. The test has its own file and
CI job, so it hides no other failure.

Run:
    python scripts/test_scanner_pin.py    (needs PyYAML)
"""

from __future__ import annotations

import unittest
from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/run-identifier-screen.yml"
OLD_SCANNER = "5db55015992ee911cc781e68a4f2955ceebe0aef"


class ScannerPinTest(unittest.TestCase):
    def test_the_pinned_scanner_reads_the_storage_root(self):
        ref = yaml.safe_load(WORKFLOW.read_text())["jobs"]["screen"]["env"]["NEMAR_CLI_REF"]
        self.assertNotIn(
            OLD_SCANNER, ref,
            "RED ON PURPOSE, not a broken test: it warns against an early merge (the "
            "draft state is what holds the pull request). This scanner ignores "
            "STORAGE_ROOT. When the nemar-cli release with nemarOrg/nemar-cli#3320 is live, move "
            "the NEMAR_CLI_REF default to that release's commit on main, and this test passes.",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
