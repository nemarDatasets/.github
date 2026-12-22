#!/usr/bin/env python3
"""Steps that handle a dataset which may be private, run for real, print nothing of it.

Each test runs the step's own shell or JavaScript from the workflow file against a
local stand-in, with a marker word planted wherever dataset content can be.

The archive tests need the packages the workflow installs. ARCHIVE_DEPS names the
folder that holds their node_modules; without it they are skipped, and CI sets it.

Run:
    python scripts/test_public_logs.py    (needs PyYAML)
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
WORKFLOWS = HERE.parent / ".github/workflows"
ID = "nm000200"
SECRET = "Marigold"  # stands for anything of the dataset: a path, a subject, a name
TOKEN = "ghs_localtesttoken0123456789"


def step(workflow: str, job: str, name: str) -> dict:
    steps = yaml.safe_load((WORKFLOWS / workflow).read_text())["jobs"][job]["steps"]
    found, = [s for s in steps if s.get("name", "").startswith(name)]
    return found


def serve(test: unittest.TestCase, handler: type[BaseHTTPRequestHandler]) -> str:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    test.addCleanup(server.server_close)
    test.addCleanup(server.shutdown)
    return f"http://127.0.0.1:{server.server_address[1]}"


class TempDirTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def tool(self, name: str, script: str) -> None:
        """A small executable placed first on the step's PATH."""
        path = self.tmp / "bin" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(script)
        path.chmod(0o755)

    def path(self) -> str:
        return f"{self.tmp / 'bin'}:{os.environ['PATH']}"


class ArchiveScriptTest(TempDirTest):
    def setUp(self):
        super().setUp()
        deps = os.environ.get("ARCHIVE_DEPS")
        if deps is None:
            self.skipTest("ARCHIVE_DEPS is not set")
        self.modules = Path(deps) / "node_modules"
        self.assertTrue((self.modules / "archiver").is_dir(), "ARCHIVE_DEPS holds no archiver")

        class S3(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                pass

            def answer(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.send_response(200)
                self.send_header("ETag", '"x"')
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_GET = do_PUT = do_POST = do_DELETE = answer

        self.s3 = serve(self, S3)
        self.data = self.tmp / "data"
        self.data.mkdir()
        (self.data / "README").write_text("hello\n")

    def run_script(self) -> subprocess.CompletedProcess:
        text = (WORKFLOWS / "run-generate-archive.yml").read_text()
        body = text.split("<< 'ARCHIVE_SCRIPT'\n", 1)[1].split("ARCHIVE_SCRIPT\n", 1)[0]
        script = self.tmp / "stream-archive.js"
        stats = json.dumps(str(self.tmp / "stats.json"))
        script.write_text(textwrap.dedent(body).replace('"/tmp/archive-stats.json"', stats))
        return subprocess.run(
            ["node", str(script)], cwd=self.data, capture_output=True, text=True, timeout=60, check=False,
            env={"PATH": os.environ["PATH"], "NODE_PATH": str(self.modules), "DATASET_ID": ID,
                 "VERSION": "1.0.0", "STORAGE_ROOT": f"prepublish/{ID}/", "AWS_ENDPOINT_URL": self.s3,
                 "AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "y"},
        )

    def test_a_dangling_link_ends_the_build_without_its_path(self):
        os.symlink(f"nowhere/{SECRET}.tsv", self.data / f"sub-{SECRET}.tsv")
        proc = self.run_script()
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("Uncaught exception: ENOENT", proc.stderr)
        self.assertNotIn(SECRET, proc.stdout + proc.stderr)
        self.assertNotIn("Archive complete", proc.stdout)

    def test_a_readable_dataset_is_archived(self):
        proc = self.run_script()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(f"Uploaded to s3://nemar/prepublish/{ID}/archives/{ID}_v1.0.0.zip", proc.stdout)


class CloneTest(TempDirTest):
    """The archive job's clone, against git's own HTTP server behind a password."""

    def setUp(self):
        super().setUp()
        self.git_env = {
            "PATH": os.environ["PATH"], "HOME": str(self.tmp), "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
        }
        self.work = self.tmp / "work"
        self.git(self.tmp, "init", "-q", "-b", "main", str(self.work))
        (self.work / "README").write_text("first\n")
        self.commit("Initial")
        (self.work / "README").write_text("released\n")
        os.symlink("../.git/annex/objects/K/K", self.work / "recording.edf")
        self.commit(f"Add recordings of {SECRET}")
        self.git(self.work, "tag", "-a", "v1.0.0", "-m", f"Release {SECRET}")
        (self.work / "README").write_text("after the release\n")
        self.commit("Later")
        root = self.tmp / "server/nemarDatasets"
        root.mkdir(parents=True)
        self.git(self.tmp, "clone", "-q", "--bare", str(self.work), str(root / f"{ID}.git"))

        self.asked: list[int] = []
        self.fail_first = 0
        test = self
        expected = "Basic " + base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()

        class Git(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def handle_git(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if test.fail_first:
                    test.fail_first -= 1
                    self.send_error(503, SECRET)
                    return
                if self.headers.get("Authorization") != expected:
                    test.asked.append(401)
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", 'Basic realm="git"')
                    self.end_headers()
                    return
                test.asked.append(200)
                path, _, query = self.path.partition("?")
                out = subprocess.run(
                    ["git", "http-backend"], input=body, capture_output=True, check=True,
                    env=test.git_env | {
                        "GIT_PROJECT_ROOT": str(test.tmp / "server"), "GIT_HTTP_EXPORT_ALL": "1",
                        "PATH_INFO": path, "QUERY_STRING": query, "REQUEST_METHOD": self.command,
                        "CONTENT_TYPE": self.headers.get("Content-Type", ""),
                        "CONTENT_LENGTH": str(len(body)),
                        "GIT_PROTOCOL": self.headers.get("Git-Protocol", ""),
                        "HTTP_CONTENT_ENCODING": self.headers.get("Content-Encoding", ""),
                    },
                ).stdout
                head, _, payload = out.partition(b"\r\n\r\n")
                self.send_response(200)
                for line in head.decode().splitlines():
                    self.send_header(*line.split(": ", 1))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = do_POST = handle_git

        self.url = serve(self, Git)
        self.workspace = self.tmp / "workspace"
        self.workspace.mkdir()
        self.trace = self.tmp / "trace.log"
        self.tool("sleep", "#!/bin/sh\nexit 0\n")

    def git(self, cwd: Path, *args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=cwd, env=self.git_env, capture_output=True, text=True, check=True
        ).stdout.strip()

    def commit(self, subject: str) -> None:
        self.git(self.work, "add", "-A")
        self.git(self.work, "commit", "-q", "-m", subject)

    def clone(self, version: str = "1.0.0", token: str = TOKEN) -> subprocess.CompletedProcess:
        declared = step("run-generate-archive.yml", "archive", "Clone target dataset repo")
        self.assertEqual(declared["env"].pop("GH_TOKEN"), "${{ steps.app-token.outputs.token }}")
        proc = subprocess.run(
            ["bash", "-e", "-c", declared["run"]],
            cwd=self.workspace, capture_output=True, text=True, timeout=60, check=False,
            env=self.git_env | declared["env"] | {
                "PATH": self.path(), "RUNNER_TEMP": str(self.tmp), "GH_TOKEN": token,
                "DATASET_ID": ID, "VERSION": version,
                # Every git process and its arguments, and github.com sent to the stand-in.
                "GIT_TRACE": str(self.trace),
                "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"url.{self.url}/.insteadOf",
                "GIT_CONFIG_VALUE_0": "https://github.com/",
            },
        )
        for shown in (proc.stdout, proc.stderr):
            self.assertNotIn(SECRET, shown)
            self.assertNotIn(token, shown)
        return proc

    def test_the_tag_is_cloned_quietly_and_the_token_stays_out(self):
        proc = self.clone()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual((proc.stdout, proc.stderr), (f"Cloned {ID} at v1.0.0\n", ""))
        self.assertEqual((self.workspace / "README").read_text(), "released\n")
        self.assertTrue((self.workspace / "recording.edf").is_symlink())
        self.assertEqual(
            self.git(self.workspace, "rev-parse", "HEAD"), self.git(self.work, "rev-parse", "v1.0.0^{commit}")
        )
        self.assertEqual(self.git(self.workspace, "rev-list", "--count", "HEAD"), "1")
        self.assertIn(200, self.asked)
        encoded = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
        trace = self.trace.read_text()
        self.assertIn("clone --quiet", trace)
        for secret in (TOKEN, encoded):
            self.assertNotIn(secret, trace)
            for path in self.workspace.rglob("*"):
                if path.is_file() and not path.is_symlink():
                    self.assertNotIn(secret.encode(), path.read_bytes(), path)
        config = (self.workspace / ".git/config").read_text()
        self.assertIn(f"url = https://github.com/nemarDatasets/{ID}.git", config)
        for word in ("credential", "extraheader", "x-access-token"):
            self.assertNotIn(word, config.lower())

    def test_a_passing_failure_is_retried(self):
        self.fail_first = 1
        proc = self.clone()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("clone attempt 1 failed", proc.stdout)
        self.assertEqual((self.workspace / "README").read_text(), "released\n")

    def test_a_missing_tag_or_a_refused_token_ends_the_job(self):
        proc = self.clone(version="9.9.9")
        self.assertEqual(proc.returncode, 1)
        self.assertIn(f"::error::{ID} has no tag v9.9.9", proc.stdout)
        proc = self.clone(token="ghs_wrong")
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stdout.count("::warning::clone attempt"), 3)
        self.assertIn(f"::error::could not clone {ID} at v1.0.0", proc.stdout)

    def test_no_storage_workflow_checks_a_dataset_out_with_the_action(self):
        """The four that read or write dataset storage, and run-version-doi.yml."""
        for name in ("generate-manifest", "generate-records", "run-generate-archive",
                     "run-identifier-screen", "run-version-doi"):
            for job in yaml.safe_load((WORKFLOWS / f"{name}.yml").read_text())["jobs"].values():
                for declared in job["steps"]:
                    if declared.get("uses", "").startswith("actions/checkout"):
                        self.assertNotIn("nemarDatasets/", str(declared.get("with")), name)

    def test_the_clone_runs_before_the_checkout_beside_it(self):
        steps = yaml.safe_load((WORKFLOWS / "run-generate-archive.yml").read_text())["jobs"]["archive"]["steps"]
        names = [s.get("name", "") for s in steps]
        clone = names.index("Clone target dataset repo at version tag")
        self.assertTrue(names[clone + 1].startswith("Checkout .github"))
        self.assertFalse([s for s in steps[:clone] if "checkout" in s.get("uses", "")])


class VersionDoiTest(TempDirTest):
    """run-version-doi.yml's two steps, with a `curl` that gives a chosen answer."""

    def run_step(self, name: str, *answers: tuple[int, object]) -> subprocess.CompletedProcess:
        for index, (status, body) in enumerate(answers):
            text = body if isinstance(body, str) else json.dumps(body)
            (self.tmp / f"body.{index}").write_text(text)
            (self.tmp / f"status.{index}").write_text(str(status))
        # `-o FILE` puts the body in the file, else it goes to stdout before the status.
        self.tool("curl", textwrap.dedent(f"""\
            #!/bin/sh
            n=$(cat {self.tmp}/n 2>/dev/null || echo 0); echo $((n + 1)) > {self.tmp}/n
            out=""; while [ $# -gt 0 ]; do [ "$1" = "-o" ] && out="$2"; shift; done
            if [ -n "$out" ]; then cat {self.tmp}/body.$n > "$out"; else cat {self.tmp}/body.$n; echo; fi
            cat {self.tmp}/status.$n
            """))
        self.tool("sleep", "#!/bin/sh\nexit 0\n")
        # GNU's `head -n -1` is not in every system's head.
        self.tool("head", "#!/bin/sh\nexec sed '$d'\n")
        (self.tmp / "n").unlink(missing_ok=True)
        script = step("run-version-doi.yml", "publish-doi", name)["run"]
        script = script.replace("/tmp/llm-enrich-refresh.json", str(self.tmp / "refresh.json"))
        proc = subprocess.run(
            ["bash", "-e", "-c", script], capture_output=True, text=True, timeout=30, check=False,
            env={"PATH": self.path(), "DATASET_ID": ID, "TAG": "v1.0.0", "VERSION": "1.0.0",
                 "NEMAR_WEBHOOK_TOKEN": TOKEN},
        )
        self.assertNotIn(SECRET, proc.stdout + proc.stderr)
        self.assertNotIn(TOKEN, proc.stdout + proc.stderr)
        return proc

    ENRICHED = {
        "message": f"done {SECRET}", "dataset_id": ID, "pipeline_stage": "enriched", "commit_mode": "client",
        "seeded_fields": {"authors": 4, "related_identifiers": 2, "funding_references": 1, "orcids_discovered": 0},
        "enriched_fields": [SECRET, "b"], "client_commits": True,
        "validation": {"valid": False, "blocking_issues": [SECRET], "warnings": []},
        "metadata_content": json.dumps({"creators": [SECRET]}), "commit_message": SECRET,
        "bidsignore_entries": [SECRET], "pruned_dois": [SECRET],
    }

    def test_the_enrichment_answer_shows_words_and_counts(self):
        proc = self.run_step("Refresh enrichment", (200, self.ENRICHED))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("HTTP 200", proc.stdout)
        self.assertIn("stage=enriched commit_mode=client", proc.stdout)
        self.assertIn("authors=4 related_identifiers=2 funding_references=1 enriched_fields=2", proc.stdout)
        self.assertIn("valid=false blocking_issues=1 warnings=0 pruned_dois=1", proc.stdout)
        self.assertNotIn("::warning::", proc.stdout)

    def test_every_sub_error_is_named_without_its_text(self):
        fields = ("commit_error", "doi_sync_error", "cache_error", "bidsignore_error",
                  "metadata_columns_error", "issue_creation_error")
        proc = self.run_step("Refresh enrichment", (200, self.ENRICHED | {f: f"EZID: {SECRET}" for f in fields}))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for field in fields:
            self.assertIn(f"::warning::Enrichment refresh reported {field}\n", proc.stdout)

    def test_a_failed_or_odd_enrichment_answer_is_not_shown(self):
        proc = self.run_step("Refresh enrichment", (500, {"error": SECRET}))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("refresh failed (HTTP 500)", proc.stdout)
        for body in (f"<html>{SECRET}", [SECRET], {"pipeline_stage": f"a {SECRET}", "seeded_fields": SECRET}):
            with self.subTest(body):
                self.assertEqual(self.run_step("Refresh enrichment", (200, body)).returncode, 0)

    def test_the_publish_answers_show_words_only(self):
        accepted = (202, {"accepted": True, "status": "accepted", "message": SECRET})
        done = (200, {"status": "ready", "outcome": "success", "version_doi": "10.5072/x"})
        proc = self.run_step("Publish version DOI", accepted, done)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("status=accepted accepted=true skipped=- has_error=false", proc.stdout)
        self.assertIn("Version DOI published: 10.5072/x", proc.stdout)

        proc = self.run_step("Publish version DOI", (200, {"skipped": True, "error": SECRET}))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("Skipped by NEMAR", proc.stdout)

        proc = self.run_step("Publish version DOI", (400, {"error": SECRET}))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("Failed to enqueue version DOI publish (HTTP 400)", proc.stdout)

        proc = self.run_step("Publish version DOI", (200, {"version_doi": "10.5072/y"}))
        self.assertEqual(proc.returncode, 0)
        self.assertIn("published (synchronous): 10.5072/y", proc.stdout)

    def test_a_failed_publish_names_the_step_or_says_where_the_reason_is(self):
        accepted = (202, {"accepted": True, "status": "accepted"})
        for message, shown in (
            ("failed at step: storage-location", "failed: failed at step: storage-location"),
            (f"EZID create error: {SECRET}", "failed: the reason is on its manifest_jobs row"),
        ):
            with self.subTest(message):
                failed = (200, {"status": "failed", "outcome": "fail", "error_message": message})
                proc = self.run_step("Publish version DOI", accepted, failed)
                self.assertEqual(proc.returncode, 1)
                self.assertIn(shown, proc.stdout)


class CrashReportTest(TempDirTest):
    def test_the_place_is_the_scripts_own_line_when_started_by_a_relative_path(self):
        (self.tmp / "scripts").mkdir()
        shutil.copy(HERE / "public_log.py", self.tmp / "scripts")
        (self.tmp / "scripts/crash.py").write_text(
            "import json\nimport sys\n\n\ndef reads():\n"
            f"    json.loads('{SECRET}')\n\n\ndef main():\n    reads()\n\n\n"
            "if __name__ == '__main__':\n    import public_log\n\n"
            "    sys.exit(public_log.run(main, 'crash'))\n"
        )
        for started in ("scripts/crash.py", "./scripts/crash.py", str(self.tmp / "scripts/crash.py")):
            with self.subTest(started):
                proc = subprocess.run(
                    [sys.executable, started], cwd=self.tmp, capture_output=True, text=True, check=False
                )
                self.assertEqual(proc.returncode, 1)
                self.assertIn("[crash] JSONDecodeError in reads, line 6", proc.stderr)
                self.assertNotIn(SECRET, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
