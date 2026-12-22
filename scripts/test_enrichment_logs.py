#!/usr/bin/env python3
"""The steps that receive a dataset's metadata print none of it to the public log.

Runs each step's own shell with a `curl` that gives a chosen answer.

Run:
    python scripts/test_enrichment_logs.py    (needs PyYAML, jq and git)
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
METADATA = json.dumps({"name": SECRET, "authors": [{"name": SECRET}]})
ANSWER = {
    "message": SECRET, "dataset_id": "nm000200", "pipeline_stage": "validated",
    "commit_mode": "client", "client_commits": True, "metadata_path": ".nemar/metadata.json",
    "metadata_content": METADATA, "commit_message": "chore: update metadata",
    "bidsignore_entries": [".nemar"], "enriched_fields": [SECRET],
    "seeded_fields": {"authors": 3, "related_identifiers": 0, "funding_references": 0},
    "validation": {"valid": True, "blocking_issues": [SECRET], "warnings": []},
    "commit_error": SECRET,
}
CURL = """#!/usr/bin/env python3
import os, sys
args = sys.argv[1:]
open(args[args.index("-o") + 1], "w").write(os.environ["ANSWER"])
print(os.environ["STATUS"], end="")
"""


def step(workflow: str, name: str) -> str:
    jobs = yaml.safe_load((WORKFLOWS / workflow).read_text())["jobs"].values()
    found, = [s for j in jobs for s in j["steps"] if name in s.get("run", "")]
    return found["run"]


class EnrichmentLogTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        (self.tmp / "bin").mkdir()
        curl = self.tmp / "bin/curl"
        curl.write_text(CURL)
        curl.chmod(0o755)
        self.origin, self.clone = self.tmp / "origin.git", self.tmp / "clone"
        self.git("init", "-q", "--bare", "-b", "main", str(self.origin))
        self.git("clone", "-q", str(self.origin), str(self.clone))
        self.git("-C", str(self.clone), "commit", "-q", "--allow-empty", "-m", "first")
        self.git("-C", str(self.clone), "push", "-q", "origin", "HEAD:main")

    def git(self, *args: str) -> str:
        ident = ["-c", "user.name=t", "-c", "user.email=t@example.org"]
        return subprocess.run(["git", *ident, *args], check=True, capture_output=True, text=True).stdout

    def run_step(self, workflow: str, answer: object, status: int = 200):
        body = answer if isinstance(answer, str) else json.dumps(answer)
        env = {**os.environ, "PATH": f"{self.tmp / 'bin'}:{os.environ['PATH']}", "ANSWER": body,
               "STATUS": str(status), "NEMAR_WEBHOOK_TOKEN": "t", "REPO_NAME": "nm000200",
               "DATASET_ID": "nm000200", "BRANCH_REF": "main", "REF": "main", "FORCE": "true", "TAG": "v1.0.0"}
        done = subprocess.run(["bash", "-e", "-c", step(workflow, "webhooks/llm-enrich")],
                              cwd=self.clone, env=env, capture_output=True, text=True, timeout=60)
        log = done.stdout + done.stderr
        self.assertNotIn(SECRET, log)
        return done.returncode, log

    def test_enrichment_commits_the_metadata_and_shows_counts(self):
        code, log = self.run_step("run-enrichment.yml", ANSWER)
        self.assertEqual(code, 0, log)
        self.assertIn("attempt 1: HTTP 200", log)
        self.assertIn("authors=3", log)
        pushed = self.git("-C", str(self.origin), "show", "main:.nemar/metadata.json")
        self.assertEqual(json.loads(pushed), json.loads(METADATA))

    def test_enrichment_failures_show_the_status_only(self):
        for answer in ({"error": SECRET}, SECRET):
            code, log = self.run_step("run-enrichment.yml", answer, 400)
            self.assertEqual(code, 1, log)
            self.assertIn("HTTP 400", log)

    def test_version_doi_refresh_shows_counts_and_names_the_failed_part(self):
        code, log = self.run_step("run-version-doi.yml", ANSWER)
        self.assertEqual(code, 0, log)
        self.assertIn("authors=3", log)
        self.assertIn("::warning::Enrichment refresh reported commit_error", log)


if __name__ == "__main__":
    unittest.main()
