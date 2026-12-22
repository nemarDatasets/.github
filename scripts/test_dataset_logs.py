#!/usr/bin/env python3
"""The steps that read a dataset print none of its content to the public log.

Runs each step's own shell; git fetches from a real local repository.

Run:
    python scripts/test_dataset_logs.py    (needs PyYAML, jq and git)
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github/workflows"
SECRET = "Marigold"  # stands for anything of the dataset
REPORT = {
    "issues": {"issues": [
        {"code": "TSV_EQUAL_ROWS", "severity": "error", "location": f"/sub-{SECRET}/a.tsv",
         "issueMessage": SECRET},
    ]},
    "summary": {"tasks": [SECRET]},
}


def step(workflow: str, name: str) -> str:
    jobs = yaml.safe_load((WORKFLOWS / workflow).read_text())["jobs"].values()
    found, = [s for j in jobs for s in j["steps"] if s.get("name") == name]
    return found["run"]


class DatasetLogTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.work = self.tmp / "work"
        self.bin = self.tmp / "bin"
        self.work.mkdir()
        self.bin.mkdir()
        self.env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}", "HOME": str(self.tmp),
            "GIT_CONFIG_NOSYSTEM": "1", "GITHUB_OUTPUT": str(self.tmp / "output"),
            "GH_TOKEN": "token", "DATASET_ID": "nm000200", "ANNEX_DIR": str(self.tmp),
        }

    def program(self, name: str, text: str):
        path = self.bin / name
        path.write_text(text)
        path.chmod(0o755)

    def run_shell(self, script: str, cwd: Path | None = None, **env) -> str:
        done = subprocess.run(["bash", "-e", "-c", script], cwd=cwd or self.work,
                              env=self.env | env, text=True, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT)
        self.assertEqual(done.returncode, 0, done.stdout)
        return done.stdout

    def remote(self) -> str:
        """A dataset repository whose tagged commit is not the branch tip."""
        repo = self.tmp / "remotes/nemarDatasets/nm000200.git"
        repo.mkdir(parents=True)
        (self.tmp / ".gitconfig").write_text(
            f'[url "file://{self.tmp}/remotes/"]\n\tinsteadOf = https://github.com/\n'
            "[user]\n\tname = Fixture\n\temail = fixture@example.invalid\n")
        return self.run_shell(
            f"git init -q -b main . && echo one > file && git add file && git commit -qm '{SECRET}'"
            f" && git tag -a v1.0.0 -m '{SECRET}' && git rev-parse HEAD"
            f" && echo two > file && git commit -qam '{SECRET} later'", cwd=repo).strip()

    def test_checkouts_get_the_asked_commit_without_its_subject(self):
        sha = self.remote()
        for workflow, name in (
            ("run-bids-validation.yml", "Checkout target dataset repo at head_sha"),
            ("run-generate-archive.yml", "Checkout target dataset repo at version tag"),
        ):
            with self.subTest(workflow=workflow):
                work = self.tmp / workflow
                work.mkdir()
                log = self.run_shell(step(workflow, name), cwd=work, HEAD_SHA=sha, VERSION="1.0.0")
                self.assertEqual(log.strip(), f"Checked out {sha}")
                self.assertEqual((work / "file").read_text(), "one\n")
                self.assertNotIn("extraheader", (work / ".git/config").read_text())

    def test_no_dataset_checkout_of_an_exact_commit_uses_the_action(self):
        for path in sorted(WORKFLOWS.glob("*.y*ml")):
            for job in yaml.safe_load(path.read_text())["jobs"].values():
                for s in job.get("steps", []):
                    given = s.get("with") or {}
                    if s.get("uses", "").startswith("actions/checkout@") and str(
                            given.get("repository", "")).startswith("nemarDatasets/"):
                        with self.subTest(workflow=path.name, step=s.get("name")):
                            self.assertNotRegex(str(given.get("ref", "")), r"SHA|VERSION|TAG")

    def test_validation_prints_codes_and_counts_only(self):
        self.program("deno", f"#!/bin/sh\ncat <<'EOF'\n{json.dumps(REPORT)}\nEOF\n")
        log = self.run_shell(step("run-bids-validation.yml", "Run BIDS validator"),
                             VALIDATOR_VERSION="3.0.2")
        self.assertEqual(json.loads((self.work / ".nemar/validation.json").read_text()), REPORT)
        log += self.run_shell(step("run-bids-validation.yml", "Check validation result"))
        self.assertNotIn(SECRET, log)
        self.assertIn("TSV_EQUAL_ROWS x 1", log)
        self.assertIn("found 1 error(s)", log)

    def test_prescreen_prints_the_verdict_without_its_reasons(self):
        script = step("run-prescreen.yml", "Build context and run pre-screen")
        (self.work / "dataset").mkdir()
        (self.work / "dataset/README").write_text(SECRET)
        (self.work / "dataset/dataset_description.json").write_text(json.dumps({"Name": SECRET}))
        verdict = json.dumps({"verdict": "pass", "reasons": [SECRET, SECRET]})
        self.program("claude", "#!/bin/sh\ncat > /dev/null\n"
                     f"cat <<'EOF'\n{json.dumps({'result': verdict})}\nEOF\n")
        log = self.run_shell(script)
        self.assertNotIn(SECRET, log)
        self.assertIn("Verdict: pass, 2 reason(s)", log)

    def test_archive_warnings_name_no_file(self):
        script = step("run-generate-archive.yml", "Write archive script")
        for line in script.splitlines():
            if "console." in line:
                self.assertNotRegex(line, r"\b(rel|filePath|item\.full)\b")


if __name__ == "__main__":
    unittest.main()
