#!/usr/bin/env python3
"""storage_location.py against a local HTTP stand-in, and its wiring.

The script runs as a real process with the flags the workflows use. The wiring
tests read the workflows themselves: every one that touches a dataset's storage
asks first, builds each key from the answer, and shows the token to no other step
that did not already have it.

Run:
    python scripts/test_storage_location.py    (needs PyYAML)
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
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
SCRIPT = HERE / "storage_location.py"
WORKFLOWS = HERE.parent / ".github/workflows"
ID = "nm000200"
TOKEN = "local-test-token-8c1f"
PUBLIC = {"dataset_id": ID, "location": "public", "root": f"{ID}/"}
PREPUBLISH = {"dataset_id": ID, "location": "prepublish", "root": f"prepublish/{ID}/"}
PROMOTING = {"dataset_id": ID, "location": "promoting", "root": f"prepublish/{ID}/"}


class LookupTest(unittest.TestCase):
    def setUp(self):
        self.answers: list[tuple[int, object]] = []
        self.requests: list[tuple[str, str | None]] = []
        test = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                test.requests.append((self.path, self.headers.get("X-Webhook-Token")))
                index = min(len(test.requests), len(test.answers)) - 1
                status, body = test.answers[index]
                if status == 0:  # hang up without an answer
                    self.close_connection = True
                    return
                raw = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                if 300 <= status < 400:
                    self.send_header("Location", "/elsewhere")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def ask(self, mode="read", *answers, dataset_id=ID, token=TOKEN):
        self.answers = list(answers)
        self.requests.clear()
        output = self.tmp / "output"
        output.write_text("")
        env = {
            "PATH": os.environ["PATH"],
            "DATASET_ID": dataset_id,
            "NEMAR_WEBHOOK_TOKEN": token,
            "NEMAR_API_BASE": f"http://127.0.0.1:{self.server.server_address[1]}",
            "STORAGE_LOCATION_WAIT_SCALE": "0.0005",
            "GITHUB_OUTPUT": str(output),
        }
        proc = subprocess.run(
            [sys.executable, "-I", "-S", str(SCRIPT), mode],
            env=env, capture_output=True, text=True, timeout=30, check=False,
        )
        self.assertNotIn(TOKEN, proc.stdout + proc.stderr)
        return proc, output.read_text()

    def refused(self, *args, **kwargs):
        proc, output = self.ask(*args, **kwargs)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("::error::", proc.stderr)
        self.assertEqual(output, "")
        return proc

    def test_known_locations_give_their_root(self):
        for answer, mode in ((PUBLIC, "read"), (PUBLIC, "write"), (PREPUBLISH, "read"),
                             (PREPUBLISH, "write"), (PROMOTING, "read")):
            with self.subTest(answer["location"], mode=mode):
                proc, output = self.ask(mode, (200, answer))
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(output, f"root={answer['root']}\n")
                self.assertEqual(self.requests, [(f"/webhooks/storage-location/{ID}", TOKEN)])

    def test_a_writer_stops_while_the_dataset_is_promoted(self):
        stderr = self.refused("write", (200, PROMOTING)).stderr
        self.assertIn("being promoted", stderr)
        self.assertIn("start the job again when the promotion has ended", stderr)

    def test_a_client_error_or_a_redirect_is_final(self):
        for status in (301, 302, 400, 401, 403, 404, 204):
            with self.subTest(status):
                # The second answer would be accepted, were it asked for.
                self.refused("read", (status, b""), (200, PUBLIC))
                self.assertEqual(len(self.requests), 1)

    def test_a_passing_failure_is_retried(self):
        for first in ((500, b""), (503, b""), (408, b""), (429, b""), (0, None)):
            with self.subTest(first[0]):
                proc, output = self.ask("write", first, (200, PREPUBLISH))
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(output, f"root=prepublish/{ID}/\n")
                self.assertEqual(len(self.requests), 2)

    def test_retries_are_bounded(self):
        for status in (500, 429, 408, 0):
            with self.subTest(status):
                self.refused("read", (status, b""))
                self.assertEqual(len(self.requests), 6)

    def test_the_last_attempt_can_still_answer(self):
        proc, output = self.ask("read", *[(429, b"")] * 5, (200, PUBLIC))
        self.assertEqual((proc.returncode, output), (0, f"root={ID}/\n"), proc.stderr)

    def test_the_real_waits_fit_the_jobs(self):
        spec = importlib.util.spec_from_file_location("storage_location", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertEqual(module.WAIT_SECONDS, (10, 20, 40, 60, 60))
        worst = sum(module.WAIT_SECONDS) + 6 * module.TIMEOUT_SECONDS
        # The screen script may use 35 minutes of its job, and the job needs time around it.
        screen = load("run-identifier-screen")["jobs"]["screen"]
        run, = [s for s in screen["steps"] if s.get("id") == "screen"]
        spare = screen["timeout-minutes"] * 60 - int(run["env"]["SCREEN_DEADLINE_MS"]) / 1000
        self.assertLessEqual(worst + 300, spare)
        for path in WORKFLOWS.glob("*.yml"):
            self.assertNotIn("STORAGE_LOCATION_WAIT_SCALE", path.read_text())

    def test_no_server_at_all_is_refused(self):
        self.server.shutdown()
        self.server.server_close()
        self.refused("read", (200, PUBLIC))

    def test_an_answer_for_another_dataset_is_refused(self):
        other = {"dataset_id": "nm000201", "location": "public", "root": "nm000201/"}
        for answer in (other, {**PUBLIC, "dataset_id": "nm000201"}, {**PUBLIC, "dataset_id": None}):
            with self.subTest(answer):
                self.refused("read", (200, answer))

    def test_a_root_that_is_not_the_locations_own_is_refused(self):
        for root in (None, "", "/", ID, f"/{ID}/", f"{ID}//", "nm000201/", "prepublish/",
                     f"prepublish/{ID}", f"staging/{ID}/", f"{ID}/\nroot=x/", [f"{ID}/"]):
            with self.subTest(root):
                self.refused("read", (200, {**PUBLIC, "root": root}))
        self.refused("read", (200, {**PUBLIC, "root": f"prepublish/{ID}/"}))
        self.refused("read", (200, {**PREPUBLISH, "root": f"{ID}/"}))
        self.refused("read", (200, {**PROMOTING, "root": f"{ID}/"}))

    def test_an_unknown_location_is_refused(self):
        for location in (None, "", "Public", "archived", ["public"], 1):
            with self.subTest(location):
                self.refused("read", (200, {**PUBLIC, "location": location}))

    def test_a_body_that_is_not_the_answer_is_refused_and_not_printed(self):
        for body in (b"", b"<html>::warning::planted</html>", b"[]", b"null", b"\xff\xfe", b'{"dataset_id":'):
            with self.subTest(body):
                proc = self.refused("read", (200, body))
                self.assertNotIn("planted", proc.stdout + proc.stderr)

    def test_bad_usage_asks_nothing(self):
        for mode, dataset_id, token in (
            ("", ID, TOKEN), ("delete", ID, TOKEN), ("read", "", TOKEN), ("read", "nm00020", TOKEN),
            ("read", f"{ID}\n", TOKEN), ("read", f"{ID}/../x", TOKEN), ("read", ID, ""), ("read", ID, "a\nb"),
        ):
            with self.subTest((mode, dataset_id)):
                proc, output = self.ask(mode, (200, PUBLIC), dataset_id=dataset_id, token=token)
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertEqual((output, self.requests), ("", []))


SECRET = "${{ secrets.NEMAR_WEBHOOK_TOKEN }}"
ROOT = "${{ steps.storage-location.outputs.root }}"
# workflow -> (job, mode, the steps that use the root, the callback steps that hold the token already)
USERS = {
    "generate-manifest": ("manifest", "write", ["Upload artifacts to S3"], []),
    "generate-records": (
        "records", "write",
        ["Patch null durations via biosigIO (Tier-2, best-effort)", "Upload records.json to S3"],
        ["POST callback (records-ready)", "POST failure callback (best-effort)"],
    ),
    "run-generate-archive": (
        "archive", "write",
        ["Stream archive to S3", "Tag archive object for lifecycle (#1518, best-effort)",
         "POST callback (archive-ready)", "Clean up older archive versions (#1518)"],
        ["POST callback (archive-ready)", "POST failure callback (best-effort)"],
    ),
    "run-identifier-screen": ("screen", "read", ["Run identifier screen"], []),
}


def load(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / f"{name}.yml").read_text())


def code_of(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith(("#", "//")))


def archive_script() -> str:
    text = (WORKFLOWS / "run-generate-archive.yml").read_text()
    body = text.split("<< 'ARCHIVE_SCRIPT'\n", 1)[1].split("ARCHIVE_SCRIPT\n", 1)[0]
    return textwrap.dedent(code_of(body))


class WiringTest(unittest.TestCase):
    def test_each_job_asks_before_it_can_reach_storage(self):
        for name, (job, mode, users, _holders) in USERS.items():
            with self.subTest(name):
                steps = load(name)["jobs"][job]["steps"]
                lookup, = [s for s in steps if s.get("id") == "storage-location"]
                self.assertRegex(
                    lookup["run"],
                    rf"^python3 -I -S (nemar-dotgithub/)?scripts/storage_location\.py {mode}$",
                )
                # No `if:` and no `continue-on-error:`, so a refusal ends the job.
                self.assertEqual(set(lookup), {"name", "id", "env", "run"})
                self.assertEqual(lookup["env"], {"NEMAR_WEBHOOK_TOKEN": SECRET})
                before = yaml.safe_dump(steps[: steps.index(lookup)])
                self.assertNotIn("AWS_", before)
                self.assertNotIn("aws ", before)
                self.assertEqual([s["name"] for s in steps if ROOT in str(s)], users)
                for step in steps:
                    if step.get("name") in users:
                        self.assertEqual(step["env"]["STORAGE_ROOT"], ROOT)
                        self.assertNotIn("always()", str(step.get("if", "")))

    def test_the_token_reaches_only_the_lookup_and_the_callbacks(self):
        for name, (job, _mode, _users, holders) in USERS.items():
            with self.subTest(name):
                workflow = load(name)
                self.assertNotIn("NEMAR_WEBHOOK_TOKEN", str(workflow.get("env")))
                self.assertNotIn("NEMAR_WEBHOOK_TOKEN", str(workflow["jobs"][job].get("env")))
                steps = workflow["jobs"][job]["steps"]
                self.assertEqual(
                    [s["name"] for s in steps if "NEMAR_WEBHOOK_TOKEN" in str(s)],
                    ["Ask NEMAR where the dataset is stored", *holders],
                )

    def test_no_key_is_built_from_the_dataset_id_alone(self):
        patterns = (
            r"\$\{?DATASET_ID\}?\"?/(objects|archives|version|zarr|staging)",
            r"DATASET_ID \+ \"/",
            r"s3://\$\{?S3_BUCKET\}?/\$\{?DATASET_ID",
            r"s3://nemar/\$\{?DATASET_ID",
        )
        for path in [*WORKFLOWS.glob("*.yml"), *HERE.glob("*.sh")]:
            for pattern in patterns:
                with self.subTest(path.name, pattern=pattern):
                    self.assertIsNone(re.search(pattern, code_of(path.read_text())))

    def test_a_missing_root_stops_the_step_and_has_no_default(self):
        for name, (job, _mode, users, _holders) in USERS.items():
            for step in load(name)["jobs"][job]["steps"]:
                if step.get("name") not in users:
                    continue
                with self.subTest(name, step=step["name"]):
                    self.assertNotRegex(step["run"], r"STORAGE_ROOT:?[-+=]")
                    if "${STORAGE_ROOT}" in step["run"]:
                        guard = '\n: "${STORAGE_ROOT:?the storage lookup gave no root}"\n'
                        self.assertIn(guard, step["run"])
                        self.assertLess(step["run"].index(guard), step["run"].index("${STORAGE_ROOT}"))

    def test_a_public_dataset_keeps_its_keys(self):
        """The key lines of each workflow, run by bash with a public and a staged root."""
        lines = {
            "generate-manifest": {"MANIFEST_KEY": "version/v1.2.0.json", "SUMMARY_KEY": "version/v1.2.0-summary.json"},
            "generate-records": {"RECORDS_KEY": "version/v1.2.0-records.json"},
            "run-generate-archive": {"KEY": f"archives/{ID}_v1.2.0.zip", "PREFIX": "archives/"},
        }
        for name, expected in lines.items():
            text = (WORKFLOWS / f"{name}.yml").read_text()
            for variable, tail in expected.items():
                found = set(re.findall(rf"^\s*({variable}=.*)$", text, re.MULTILINE))
                self.assertEqual(len(found), 1, (name, variable, found))
                for root in (f"{ID}/", f"prepublish/{ID}/"):
                    with self.subTest(name, variable=variable, root=root):
                        proc = subprocess.run(
                            ["bash", "-c", f'{found.copy().pop()}\nprintf %s "${variable}"'],
                            env={"PATH": os.environ["PATH"], "DATASET_ID": ID, "VERSION": "1.2.0",
                                 "TAG": "v1.2.0", "STORAGE_ROOT": root},
                            capture_output=True, text=True, check=True,
                        )
                        self.assertEqual(proc.stdout, root + tail)

    def test_the_archive_script_uses_the_root_for_every_key(self):
        """Every code line that names the root, exactly, so no default can be added to one."""
        lines = [line.strip() for line in archive_script().splitlines() if "STORAGE_ROOT" in line]
        self.assertEqual(lines, [
            "var STORAGE_ROOT = process.env.STORAGE_ROOT;",
            'if (!STORAGE_ROOT) throw new Error("STORAGE_ROOT is not set");',
            'var s3Key = STORAGE_ROOT + "archives/" + DATASET_ID + "_v" + VERSION + ".zip";',
            'item.p = getAnnexObject(s3, STORAGE_ROOT + "objects/" + annexKey).then(',
        ])

    def test_the_manifest_failure_report_can_name_the_lookup(self):
        step, = [s for s in load("generate-manifest")["jobs"]["manifest"]["steps"] if s.get("id") == "failed-step"]
        self.assertEqual(step["env"]["OUTCOME_STORAGE_LOCATION"], "${{ steps.storage-location.outcome }}")
        self.assertIn('"storage-location:$OUTCOME_STORAGE_LOCATION"', step["run"])


class PublicLogTest(unittest.TestCase):
    """Nothing about a dataset's files reaches the log: counts, sizes and fixed words only."""

    def test_the_archive_script_prints_no_name_and_no_error_text(self):
        code = archive_script()
        calls = re.findall(r"console\.\w+\((.*)\);", code)
        self.assertGreater(len(calls), 10)
        for call in calls:
            with self.subTest(call):
                bare = re.sub(r"errorLabel\((e|err)\)", "", re.sub(r'"[^"]*"', "", call))
                self.assertNotRegex(bare, r"\b(rel|full|filePath|annexKey|key|e|err|message|item)\b")

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_an_error_label_never_quotes_the_error(self):
        code = archive_script()
        function = code[code.index("function errorLabel"):code.index("function resolveAnnexKey")]
        cases = {
            'Object.assign(new Error("open sub-secret"), {code: "ENOENT", path: "sub-secret"})': "ENOENT",
            'Object.assign(new Error("sub-secret"), {name: "NoSuchKey", $metadata: {httpStatusCode: 404}})':
                "NoSuchKey (HTTP 404)",
            'Object.assign(new Error("x"), {code: "sub-secret/eeg"})': "Error",
            '"sub-secret"': "Error",
            "null": "Error",
        }
        for expression, label in cases.items():
            with self.subTest(expression):
                proc = subprocess.run(
                    ["node", "-e", f"{function}\nprocess.stdout.write(errorLabel({expression}))"],
                    capture_output=True, text=True, timeout=30, check=True,
                )
                self.assertEqual(proc.stdout, label)
        syntax = subprocess.run(["node", "--check", "-"], input=code, capture_output=True, text=True, check=False)
        self.assertEqual(syntax.returncode, 0, syntax.stderr)

    def test_no_step_prints_a_generated_file(self):
        for name in USERS:
            text = code_of((WORKFLOWS / f"{name}.yml").read_text())
            for pattern in (r"(cat|head|tail)\b[^\n]*(records|manifest|summary)\.json", r"err\.message", r"absolute_path"):
                with self.subTest(name, pattern=pattern):
                    self.assertNotRegex(text, pattern)

    def test_the_duration_step_shows_counts_only(self):
        """The step's own shell, with a `python` that says what patch_duration.py can say."""
        step, = [s for s in load("generate-records")["jobs"]["records"]["steps"] if s.get("id") == "patch-durations"]
        script = step["run"].replace("${{ steps.install-biosigio.outcome }}", "success")
        script = script.replace("wc -c < /tmp/out/records.json", "echo 1234")
        summary = "[patch_duration] dataset=nm000200 version=1.2.0 gaps=3 filled=1 still_null=2"
        for code in (0, 7):
            with self.subTest(exit=code), tempfile.TemporaryDirectory() as tmp:
                python = Path(tmp) / "python"
                python.write_text(
                    "#!/bin/sh\necho 'reading sub-secret_eeg.edf'\n"
                    "echo '::warning::[patch_duration] sub-secret_eeg.edf: biosigIO read failed' >&2\n"
                    f"echo '{summary}'\nexit {code}\n"
                )
                python.chmod(0o755)
                proc = subprocess.run(
                    ["bash", "-c", script],
                    env={"PATH": f"{tmp}:{os.environ['PATH']}", "RUNNER_TEMP": tmp, "DATASET_ID": ID,
                         "VERSION": "1.2.0", "STORAGE_ROOT": f"{ID}/"},
                    capture_output=True, text=True, timeout=30, check=False,
                )
                self.assertEqual(proc.returncode, code, proc.stderr)
                self.assertIn(summary, proc.stdout)
                self.assertIn("gave 1 warning(s)", proc.stdout)
                self.assertNotIn("secret", proc.stdout + proc.stderr)

    def test_a_crash_is_reported_without_its_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "crash.py"
            script.write_text(
                f"import sys\nsys.path.insert(0, {str(HERE)!r})\nimport public_log\n"
                "def reads():\n    open('/nonexistent/sub-secret_eeg.json')\n"
                "sys.exit(public_log.run(reads, 'crash'))\n"
            )
            proc = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("[crash] FileNotFoundError in reads, line 5", proc.stderr)
        self.assertNotIn("secret", proc.stdout + proc.stderr)
        for name in ("emit_manifest", "emit_records"):
            self.assertIn(f'public_log.run(main, "{name}")', (HERE / f"{name}.py").read_text())


class ManifestUrlTest(unittest.TestCase):
    def test_the_manifest_emitter_names_no_storage_root(self):
        """What it writes stays right after a promotion, because no URL holds a bucket or a root."""
        source = code_of((HERE / "emit_manifest.py").read_text())
        for word in ("amazonaws.com", "s3://", "prepublish"):
            self.assertNotIn(word, source)


if __name__ == "__main__":
    unittest.main(verbosity=2)
