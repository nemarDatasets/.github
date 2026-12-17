"""Check serialization and the release verdict for central dataset dispatches."""

import json
import shutil
import subprocess
import sys
import tempfile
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


class ReleaseWiringTest(unittest.TestCase):
    def test_release_job_requires_true_verdict(self):
        workflow = yaml.safe_load((WORKFLOWS / "run-pr-merge.yml").read_text())
        release = workflow["jobs"]["create-release"]
        self.assertEqual(release.get("needs"), "release-gate")
        self.assertEqual(release.get("if"), "needs.release-gate.outputs.tag == 'true'")
        self.assertEqual(
            [step["name"] for step in release["steps"]],
            [
                "Validate inputs",
                "Mint per-repo App token",
                "Checkout target dataset repo at main",
                "Read version",
                "Check if tag exists",
                "Create tag if missing",
                "Create release if missing",
            ],
        )
        gate = workflow["jobs"]["release-gate"]
        self.assertEqual(gate["permissions"], {})
        self.assertEqual(gate["env"], {"DATASET_ID": release["env"]["DATASET_ID"]})
        self.assertEqual(gate["outputs"], {"tag": "${{ steps.gate.outputs.tag }}"})
        step, = gate["steps"]
        self.assertEqual(step["id"], "gate")
        self.assertEqual(step["env"], {"NEMAR_WEBHOOK_TOKEN": "${{ secrets.NEMAR_WEBHOOK_TOKEN }}"})
        self.assertEqual(yaml.safe_dump(gate).count("secrets."), 1)


DATASET = "nm099999"
PUBLISHED = json.dumps({"dataset_id": DATASET, "tag_on_merge": True})
UNPUBLISHED = json.dumps({"dataset_id": DATASET, "tag_on_merge": False})


class ReleaseGateTest(unittest.TestCase):
    def run_gate(self, replies, dataset=DATASET, token="t0ken"):
        workflow = yaml.safe_load((WORKFLOWS / "run-pr-merge.yml").read_text())
        script = workflow["jobs"]["release-gate"]["steps"][0]["run"]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for command in ("jq", "mktemp", "rm"):
                (root / command).symlink_to(shutil.which(command))
            (root / "sleep").write_text("#!/bin/bash\nexit 0\n")
            (root / "curl").write_text(
                f"#!{sys.executable}\n"
                "import json, sys\n"
                "from pathlib import Path\n"
                "calls = Path('calls')\n"
                "prior = calls.read_text() if calls.exists() else ''\n"
                "args = sys.argv[1:]\n"
                "calls.write_text(prior + json.dumps(args) + '\\n')\n"
                "status, body, exit_code = json.loads(Path('replies').read_text())[len(prior.splitlines())]\n"
                "Path(args[args.index('-o') + 1]).write_text(body)\n"
                "print(status, end='')\n"
                "sys.exit(exit_code)\n"
            )
            for command in ("curl", "sleep"):
                (root / command).chmod(0o700)
            (root / "replies").write_text(json.dumps(replies))
            output = root / "gh-output"
            output.touch()
            run = subprocess.run(
                [shutil.which("bash"), "-c", script],
                cwd=root,
                env={
                    "DATASET_ID": dataset,
                    "NEMAR_WEBHOOK_TOKEN": token,
                    "GITHUB_OUTPUT": str(output),
                    "PATH": str(root),
                    "TMPDIR": str(root),
                },
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            calls = root / "calls"
            arguments = [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []
            return run, output.read_text(), arguments

    def test_published_tags_with_authenticated_request(self):
        run, output, calls = self.run_gate([(200, PUBLISHED, 0)])
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(output, "tag=true\n")
        self.assertEqual(len(calls), 1)
        self.assertIn("https://api.nemar.org/webhooks/release-on-merge", calls[0])
        self.assertIn("X-Webhook-Token: t0ken", calls[0])
        self.assertIn(f"dataset_id={DATASET}", calls[0])

    def test_never_published_skips_tag_and_release(self):
        run, output, calls = self.run_gate([(200, UNPUBLISHED, 0)])
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(output, "tag=false\n")
        self.assertEqual(len(calls), 1)
        self.assertIn("::notice::", run.stdout)

    def test_unavailable_service_retries_then_fails_closed(self):
        for reply in [(503, PUBLISHED, 0), (0, "", 7)]:
            with self.subTest(reply=reply):
                run, output, calls = self.run_gate([reply] * 3)
                self.assertEqual(run.returncode, 1)
                self.assertEqual(len(calls), 3)
                self.assertEqual(output, "")

    def test_recovers_after_server_error(self):
        run, output, calls = self.run_gate([(503, "", 0), (200, PUBLISHED, 0)])
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(len(calls), 2)
        self.assertEqual(output, "tag=true\n")

    def test_unauthorized_stops_after_one_call(self):
        run, output, calls = self.run_gate([(401, "", 0)] * 3)
        self.assertEqual(run.returncode, 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(output, "")

    def test_invalid_verdict_fails_closed(self):
        for body in (
            json.dumps({"dataset_id": DATASET, "tag_on_merge": "true"}),
            json.dumps({"dataset_id": "nm000001", "tag_on_merge": True}),
            json.dumps({"dataset_id": DATASET}),
            "not json",
            f"{PUBLISHED}\n{UNPUBLISHED}",
            "",
        ):
            with self.subTest(body=body):
                run, output, calls = self.run_gate([(200, body, 0)])
                self.assertEqual(run.returncode, 1)
                self.assertEqual(len(calls), 1)
                self.assertEqual(output, "")

    def test_invalid_input_never_calls_worker(self):
        for dataset, token in [(DATASET, ""), ("nm12", "t0ken")]:
            with self.subTest(dataset=dataset, token=token):
                run, output, calls = self.run_gate([], dataset=dataset, token=token)
                self.assertEqual(run.returncode, 1)
                self.assertEqual(calls, [])
                self.assertEqual(output, "")


if __name__ == "__main__":
    unittest.main()
