"""Check the serialization keys for central dataset dispatches."""

import unittest
from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github/workflows"


class DispatchConcurrencyTest(unittest.TestCase):
    def test_concurrency(self):
        for event, field in (
            ("run-bids-validation", "head_sha"),
            ("run-version-check", "head_sha"),
            ("run-pr-merge", "pr_number"),
        ):
            with self.subTest(workflow=event):
                workflow = yaml.safe_load((WORKFLOWS / f"{event}.yml").read_text())
                expected_group = (
                    f"{event}-"
                    "${{ github.event.client_payload.dataset_id || inputs.dataset_id }}-"
                    f"${{{{ github.event.client_payload.{field} || inputs.{field} }}}}"
                )
                concurrency = workflow["concurrency"]
                self.assertEqual(concurrency["group"], expected_group)
                self.assertIs(concurrency["cancel-in-progress"], False)


if __name__ == "__main__":
    unittest.main()
