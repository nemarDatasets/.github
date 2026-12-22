#!/usr/bin/env python3
"""The steps that read a dataset print none of its content to the public log.

Runs each step's own shell; git fetches from a real local repository, and the
archive script talks to a local HTTP server that answers as S3 does.

Run:
    python scripts/test_dataset_logs.py    (needs PyYAML, jq, git, node and bun)
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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
    return re.sub(r"\$\{\{.*?\}\}", "expression", found["run"])


class Bucket(BaseHTTPRequestHandler):
    """Holds one short object and one it stops sending; other keys are absent. Accepts uploads."""

    def log_message(self, *_):
        pass

    def do_GET(self):
        if "MD5E-s50000--" in self.path:
            self.send_response(200)
            self.send_header("Content-Length", "50000")
            self.end_headers()
            self.wfile.write(b"x" * 1000)
            self.close_connection = True
            return
        found = "MD5E-s5--" in self.path
        body = b"abc" if found else b"<Error><Code>NoSuchKey</Code><Message>x</Message></Error>"
        self.send_response(200 if found else 404)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_PUT(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.send_response(200)
        self.send_header("ETag", '"x"')
        self.send_header("Content-Length", "0")
        self.end_headers()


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

    def run_shell(self, script: str, cwd: Path | None = None, code: int = 0, **env) -> str:
        script = script.replace("/tmp/", f"{self.tmp}/")  # one directory per test
        done = subprocess.run(["bash", "-e", "-c", script], cwd=cwd or self.work,
                              env=self.env | env, text=True, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT)
        self.assertEqual(done.returncode, code, done.stdout)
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
                self.assertNotIn(SECRET, log)
                self.assertEqual(log.splitlines()[-1], f"Checked out {sha}")
                self.assertEqual((work / "file").read_text(), "one\n")
                self.assertNotIn("extraheader", (work / ".git/config").read_text())

    def test_a_checkout_that_cannot_fetch_fails(self):
        self.remote()
        self.program("sleep", "#!/bin/sh\n")
        log = self.run_shell(step("run-bids-validation.yml", "Checkout target dataset repo at head_sha"),
                             code=1, HEAD_SHA="0" * 40)
        self.assertIn("::error::Could not fetch the dataset repository", log)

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

    def test_validator_messages_are_not_printed(self):
        self.program("deno", f"#!/bin/sh\necho 'error: Uncaught NotFound: open /sub-{SECRET}' >&2\nexit 1\n")
        log = self.run_shell(step("run-bids-validation.yml", "Run BIDS validator"),
                             VALIDATOR_VERSION="3.0.2")
        self.assertNotIn(SECRET, log)
        self.assertIn("Validator exit code: 1", log)
        self.assertIn("NotFound", log)

    def test_finalizing_a_check_run_does_not_print_the_answer(self):
        # As the real gh: the answer repeats the request, and --silent drops it.
        self.program("gh", "#!/bin/sh\nbody=$(cat)\nprintf '%s' \"$body\" > \"$HOME/sent\"\n"
                     "case \" $* \" in *' --silent '*) ;; *) printf '%s\\n' \"$body\";; esac\n")
        details = self.tmp / "error-details.md"
        details.write_text(SECRET)
        script = step("run-bids-validation.yml", "Finalize check-run on the dataset repo")
        log = self.run_shell(script,
                             CHECK_ID="1", CONCLUSION="failure", TITLE="t", SUMMARY="s")
        self.assertNotIn(SECRET, log)
        self.assertIn("Finalized check-run 1 -> failure", log)
        self.assertEqual(json.loads((self.tmp / "sent").read_text())["output"]["text"], SECRET)

    def prescreen(self, claude: str, code: int = 0) -> str:
        (self.work / "dataset").mkdir()
        (self.work / "dataset/README").write_text(SECRET)
        (self.work / "dataset/dataset_description.json").write_text(json.dumps({"Name": SECRET}))
        self.program("claude", f"#!/bin/sh\ncat > /dev/null\n{claude}")
        log = self.run_shell(step("run-prescreen.yml", "Build context and run pre-screen"), code=code)
        self.assertNotIn(SECRET, log)
        return log

    def test_prescreen_prints_the_verdict_without_its_reasons(self):
        verdict = json.dumps({"verdict": "pass", "reasons": [SECRET, SECRET]})
        log = self.prescreen(f"cat <<'EOF'\n{json.dumps({'result': verdict})}\nEOF\n")
        self.assertIn("Verdict: pass, 2 reason(s)", log)

    def test_prescreen_failures_do_not_print_the_answer(self):
        with self.subTest("no verdict"):
            log = self.prescreen(f"echo '{json.dumps({'result': SECRET})}'\n", code=1)
            self.assertRegex(log, r"did not return a valid verdict JSON \( *8 bytes\)")
        shutil.rmtree(self.work / "dataset")
        with self.subTest("failed call"):
            log = self.prescreen(f"echo 'rate limit {SECRET}' >&2\nexit 1\n", code=1)
            self.assertIn("claude invocation failed", log)
            self.assertIn("rate limit", log)

    def test_the_archive_script_names_no_file(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Bucket)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        for name in ("Install streaming dependencies", "Write archive script"):
            self.run_shell(step("run-generate-archive.yml", name))
        (self.work / "README").write_text("x")
        env = {
            "VERSION": "1.0.0", "NODE_PATH": f"{self.tmp}/archive-deps/node_modules",
            "AWS_ENDPOINT_URL": f"http://127.0.0.1:{server.server_port}", "AWS_REGION": "us-east-2",
            "AWS_ACCESS_KEY_ID": "local", "AWS_SECRET_ACCESS_KEY": "local",
        }
        run = "node /tmp/stream-archive.js"
        for number, key in enumerate(("MD5E-s5--aa.dat", "MD5E-s9--bb.dat")):
            (self.work / f"{SECRET}{number}").symlink_to(f".git/annex/objects/{key}/{key}")
        with self.subTest("absent files: a rejected archive"):
            log = self.run_shell(run, code=1, **env)
            self.assertNotIn(SECRET, log)
            self.assertIn("(absent): SIZE_MISMATCH", log)
            self.assertIn("(absent): NoSuchKey (HTTP 404)", log)
        (self.work / f"{SECRET}2").symlink_to("nowhere")
        with self.subTest("a file that cannot be opened"):
            log = self.run_shell(run, code=1, **env)
            self.assertNotIn(SECRET, log)
            self.assertIn("(unreadable): ENOENT", log)
            self.assertIn("1 files could not be read", log)
        (self.work / f"{SECRET}2").unlink()
        (self.work / f"{SECRET}2").symlink_to(self.tmp)
        with self.subTest("a file that fails while it is read"):
            log = self.run_shell(run, code=1, **env)
            self.assertNotIn(SECRET, log)
            self.assertIn("Could not read a dataset file: EISDIR", log)
        for path in self.work.glob(f"{SECRET}*"):
            path.unlink()
        key = "MD5E-s50000--cc.dat"
        (self.work / SECRET).symlink_to(f".git/annex/objects/{key}/{key}")
        with self.subTest("a body that S3 cuts short"):
            log = self.run_shell(run, code=1, **env)
            self.assertNotIn(SECRET, log)
            self.assertIn("::error::The archive build ended before it finished", log)
        (self.work / SECRET).unlink()
        with self.subTest("a good archive"):
            self.assertIn("Archive complete: 0 annexed + 1 regular", self.run_shell(run, **env))

    def test_records_steps_print_no_record(self):
        # Stands in for both scripts: records on disk, a file name on stderr.
        self.program("python", f"#!/bin/sh\nmkdir -p {self.tmp}/out\n"
                     f"echo '{SECRET}' > {self.tmp}/out/records.json\n"
                     f"case \"$1\" in *patch_duration.py) echo '{SECRET}' >&2;; esac\n")
        log = self.run_shell(step("generate-records.yml", "Emit records.json"), VERSION="1.0.0")
        patch = step("generate-records.yml", "Patch null durations via biosigIO (Tier-2, best-effort)")
        log += self.run_shell(patch.replace('"expression"', '"success"'), VERSION="1.0.0")
        self.assertNotIn(SECRET, log)
        self.assertIn("Duration patch: 1 line(s) on stderr", log)

    def test_a_skipped_record_names_no_file(self):
        log = self.run_shell(
            f"{sys.executable} -c 'import emit_records, inspect\n"
            "f = emit_records.build_record\n"
            "args = {n: {} for n in inspect.signature(f).parameters}\n"
            f"args[\"relpath\"] = \"sub-1/eeg/sub-1_{SECRET}.edf\"\n"
            "print(f(**args))'", PYTHONPATH=str(Path(__file__).resolve().parent))
        self.assertNotIn(SECRET, log)
        self.assertIn("skipping a file", log)

    def test_manifest_warnings_name_no_file(self):
        scripts = Path(__file__).resolve().parent
        log = self.run_shell(
            f"{sys.executable} -c 'import emit_manifest as m\n"
            f"m.extract_size_from_key(\"WORM-m1--{SECRET}.dat\")\n"
            f"m.extract_checksum_from_key(\"WORM-s1-m1--{SECRET}.dat\")\n"
            f"m.extract_checksum_from_key(\"MD5E-s1--ab.{SECRET}\")\n"
            f"m.extract_algo_from_key(\"{SECRET}\")'", PYTHONPATH=str(scripts))
        self.assertNotIn(SECRET, log)
        self.assertIn("'WORM-m1'", log)
        self.assertIn("(unrecognized)", log)


if __name__ == "__main__":
    unittest.main()
