#!/usr/bin/env python3
"""Run the BIDS validation workflow's own steps without GitHub, and hold its job boundaries.

The shell text of the steps is taken from the two workflow files and run with bash, git, jq and
openssl; `gh` is replaced by a script that records its arguments and answers from files.

1. Boundaries: which job may hold the App key, what each token may do, and that the job that opens
   the dataset holds no secret.
2. Verdicts: a validator report goes through "Check validation result", the artifact, "Download the
   validation report", scripts/bids_check_body.py and the final PATCH.
3. Untrusted reports: a report that is damaged, oversized or contradicts itself gives no verdict.
4. A private dataset's git objects survive the sealed hand-over, and nothing it holds reaches the
   public log or the report artifact.

Run: uv run --with pyyaml python scripts/test_bids_check_conclusion.py
"""

import io
import json
import os
import re
import shutil
import socketserver
import subprocess
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github/workflows"
FIXTURES = ROOT / "scripts/fixtures/bids-annex"
CENTRAL_TEXT = (WORKFLOWS / "run-bids-validation.yml").read_text()
CALLED_TEXT = (WORKFLOWS / "validate-dataset.yml").read_text()
CENTRAL = yaml.safe_load(CENTRAL_TEXT)
CALLED = yaml.safe_load(CALLED_TEXT)
JOBS = CENTRAL["jobs"]
VALIDATE = CALLED["jobs"]["validate"]

DATASET = "nm099900"
RUN_URL = "https://github.com/nemarDatasets/.github/actions/runs/123"
LOG_LINK = f"\n\n[View central run logs]({RUN_URL})"
RETRY = "This is not a BIDS result; NEMAR runs the validation again."
NO_VERDICT = f"The run ended before the validator gave a verdict. {RETRY}"
NO_REPORT = f"The BIDS validator did not produce a report. {RETRY}"
TITLES = {
    "success": "BIDS validation passed",
    "failure": "BIDS validation failed",
    "cancelled": "BIDS validation could not complete",
}
GOOD = {
    "outcome": "failure",
    "real_errors": 1,
    "annex_errors": 2,
    "annex_located_errors": 0,
    "warnings": 3,
    "code_count": 1,
    "codes": [{"code": "NOT_INCLUDED", "count": 1}],
    "errors": [
        {
            "location": "/a.txt",
            "code": "NOT_INCLUDED",
            "sub_code": "",
            "message": "why",
        }
    ],
}
PASSED = GOOD | {
    "outcome": "success",
    "real_errors": 0,
    "code_count": 0,
    "codes": [],
    "errors": [],
}

FAKE_GH = """#!/bin/bash
set -eu
echo "${*//$'\\n'/ }" >> "$STATE/gh.args"
echo "${GH_TOKEN:-}" >> "$STATE/gh.token"
case "$*" in
  *"/artifacts?"*) while [ "$1" != "--jq" ]; do shift; done; jq -r "$2" "$STATE/artifacts.json" ;;
  *"/zip") cat "$STATE/artifact.zip" ;;
  *"-X PATCH"*) while [ "$1" != "--input" ]; do shift; done; cp "$2" "$STATE/patch.json"
    jq -r .conclusion "$2" ;;
  "api repos/nemarDatasets/"*" --jq .private") cat "$STATE/private" ;;
  *) exit 1 ;;
esac
"""


def step(job, name):
    return next(entry for entry in job["steps"] if entry.get("name") == name)


def zipped(content, name="report.json"):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            name,
            content if isinstance(content, (str, bytes)) else json.dumps(content),
        )
    return data.getvalue()


class Boundaries(unittest.TestCase):
    def test_the_job_that_opens_the_dataset_holds_no_secret(self):
        self.assertEqual(set(CALLED["jobs"]), {"validate"})
        self.assertEqual(CALLED["permissions"], {})
        self.assertEqual(VALIDATE["permissions"], {"contents": "read"})
        self.assertEqual(CALLED["cache-mode"], "none")
        # YAML reads the key `on` as true.
        self.assertEqual(set(CALLED[True]), {"workflow_call"})
        self.assertEqual(
            set(CALLED[True]["workflow_call"]["secrets"]), {"checkout_key"}
        )
        self.assertEqual(
            re.findall(r"\$\{\{[^}]*secrets[^}]*\}\}", CALLED_TEXT),
            ["${{ secrets.checkout_key }}"],
        )
        self.assertNotIn("create-github-app-token", CALLED_TEXT)
        self.assertNotIn("NEMAR_APP", CALLED_TEXT)

    def test_the_caller_passes_only_the_key_of_the_run(self):
        call = JOBS["validate"]
        self.assertEqual(call["uses"], "./.github/workflows/validate-dataset.yml")
        self.assertEqual(call["permissions"], {"contents": "read"})
        self.assertEqual(
            call["secrets"], {"checkout_key": "${{ needs.fetch.outputs.key }}"}
        )
        self.assertEqual(CENTRAL["cache-mode"], "none")
        self.assertEqual(CENTRAL["permissions"], {})

    def test_jobs_with_the_app_key_never_open_the_dataset(self):
        holders = {name for name, job in JOBS.items() if "secrets." in json.dumps(job)}
        self.assertEqual(holders, {"open", "fetch", "finalize"})
        for name in holders:
            with self.subTest(job=name):
                commands = "\n".join(
                    entry.get("run", "") for entry in JOBS[name]["steps"]
                )
                self.assertNotRegex(
                    commands,
                    r"(?m)^\s*deno\b|\bgit\b.*\b(checkout|switch|worktree|clone)\b",
                )
                for entry in JOBS[name]["steps"]:
                    if entry.get("uses", "").startswith("actions/checkout@"):
                        self.assertNotIn("repository", entry["with"])
                        self.assertNotIn("ref", entry["with"])

    def test_each_app_token_has_one_repository_and_one_permission(self):
        want = {
            "open": {"permission-checks": "write"},
            "fetch": {"permission-contents": "read"},
            "finalize": {"permission-checks": "write"},
        }
        for name, permission in want.items():
            mints = [
                entry
                for entry in JOBS[name]["steps"]
                if "create-github-app-token" in entry.get("uses", "")
            ]
            with self.subTest(job=name):
                self.assertEqual(len(mints), 1)
                inputs = mints[0]["with"]
                self.assertEqual(inputs["repositories"], "${{ env.DATASET_ID }}")
                self.assertEqual(inputs["owner"], "nemarDatasets")
                self.assertEqual(
                    {
                        key: value
                        for key, value in inputs.items()
                        if key.startswith("permission-")
                    },
                    permission,
                )

    def test_finalize_reads_the_report_before_its_token_exists(self):
        names = [entry["name"] for entry in JOBS["finalize"]["steps"]]
        mint = names.index("Mint a token that can only write checks")
        self.assertLess(names.index("Decide the check's conclusion and text"), mint)
        self.assertEqual(names[mint + 1 :], ["Finalize check-run on the dataset repo"])
        self.assertEqual(
            JOBS["finalize"]["if"],
            "always() && needs.open.outputs.check_id != ''",
        )

    def test_actions_are_pinned_and_no_expression_reaches_a_shell(self):
        for text in (CENTRAL_TEXT, CALLED_TEXT):
            for used in re.findall(r"uses: (\S+)", text):
                self.assertRegex(used, r"^(\./\.github/|[\w.-]+/[\w.-]+@[0-9a-f]{40}$)")
        for job in [*JOBS.values(), VALIDATE]:
            for entry in job.get("steps", []):
                self.assertNotIn("${{", entry.get("run", ""), entry.get("name"))

    def test_the_validator_runs_with_narrow_permissions(self):
        script = step(VALIDATE, "Run BIDS validator")["run"]
        command = re.search(r"deno run (.*?)\"jsr:", script, re.DOTALL).group(1)
        self.assertEqual(
            command.replace("\\\n", " ").split(),
            [
                "--no-config",
                "--no-lock",
                "--node-modules-dir=none",
                "--no-prompt",
                "--ignore-env",
                "--allow-read=.",
                "--allow-net=s3.amazonaws.com,raw.githubusercontent.com",
            ],
        )


class Harness(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name)
        for name in ("bin", "work", "runner"):
            (self.tmp / name).mkdir()
        for name, text in (("gh", FAKE_GH), ("sleep", "#!/bin/bash\n")):
            (self.tmp / "bin" / name).write_text(text)
            (self.tmp / "bin" / name).chmod(0o700)
        self.output = self.tmp / "github_output"
        self.env = {
            "PATH": f"{self.tmp / 'bin'}:{os.environ['PATH']}",
            "HOME": str(self.tmp),
            "STATE": str(self.tmp),
            "ANNEX_DIR": str(self.tmp),
            "RUNNER_TEMP": str(self.tmp / "runner"),
            "GITHUB_OUTPUT": str(self.output),
            "GITHUB_REPOSITORY": "nemarDatasets/.github",
            "GITHUB_SERVER_URL": "https://github.com",
            "GITHUB_RUN_ID": "123",
            "GITHUB_RUN_ATTEMPT": "1",
            "DATASET_ID": DATASET,
            "CHECK_ID": "42",
        }

    def run_step(self, job, name, *, cwd=None, code=0, **env):
        """Run one step's own text; return its outputs. `code` is the exit code it must have."""
        self.output.write_text("")
        entry = step(job, name)
        fixed = {k: v for k, v in entry.get("env", {}).items() if "${{" not in v}
        result = subprocess.run(
            ["bash", "-eo", "pipefail", "-c", entry["run"]],
            cwd=cwd or self.tmp / "work",
            env=self.env | fixed | env,
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, code, f"{name}: {result.stderr}")
        self.log = result.stdout + result.stderr
        return dict(
            line.split("=", 1)
            for line in self.output.read_text().splitlines()
            if "=" in line
        )

    def finalize(self, artifact, *, validate="success", listed=None, private="false"):
        """Run the finalize job over an artifact's bytes (None: no artifact); return the PATCH."""
        if listed is None:
            listed = (
                [] if artifact is None else [("bids-report-1", len(artifact), False)]
            )
        (self.tmp / "artifact.zip").write_bytes(artifact or b"")
        artifacts = [
            {"id": number, "name": name, "size_in_bytes": size, "expired": expired}
            for number, (name, size, expired) in enumerate(listed, 1)
        ]
        (self.tmp / "artifacts.json").write_text(json.dumps({"artifacts": artifacts}))
        (self.tmp / "runner/report.zip").unlink(missing_ok=True)
        job = JOBS["finalize"]
        self.run_step(
            job,
            "Download the validation report",
            GH_TOKEN="run-token",
            VALIDATE_RESULT=validate,
        )
        logs = self.log
        self.run_step(
            job, "Decide the check's conclusion and text", cwd=ROOT, PRIVATE=private
        )
        logs += self.log
        self.run_step(
            job, "Finalize check-run on the dataset repo", GH_TOKEN="app-token"
        )
        self.logs = logs + self.log
        return json.loads((self.tmp / "patch.json").read_text())

    def assert_check(self, body, conclusion, summary):
        self.assertEqual(body["status"], "completed")
        self.assertEqual(body["conclusion"], conclusion)
        self.assertEqual(body["output"]["title"], TITLES[conclusion])
        self.assertEqual(body["output"]["summary"], summary + LOG_LINK)


class Verdicts(Harness):
    def validate(self, report, fixture=None, sealed="false"):
        """Run the check step over a validator report; return the artifact's bytes."""
        work = self.tmp / "work/.nemar"
        work.mkdir(exist_ok=True)
        if report is not None:
            (work / "validation.json").write_text(report)
        for name in ("annex-files.txt", "annex-unresolved.txt"):
            (self.tmp / name).write_text(
                (fixture / name).read_text() if fixture else ""
            )
        self.run_step(VALIDATE, "Check validation result", SEALED=sealed)
        upload = step(VALIDATE, "Upload the validation report")["with"]
        self.assertEqual(upload["path"], "/tmp/report.json")
        return zipped((self.tmp / "report.json").read_text())

    def test_real_reports(self):
        for name, conclusion, errors in (
            ("on007463-content", "failure", 1),
            ("on008446-nocontent", "success", 0),
        ):
            with self.subTest(fixture=name):
                fixture = FIXTURES / name
                body = self.finalize(
                    self.validate((fixture / "validation.json").read_text(), fixture)
                )
                self.assertEqual(body["conclusion"], conclusion)
                self.assertEqual(body["output"]["title"], TITLES[conclusion])
                self.assertEqual("text" in body["output"], bool(errors))
                self.assertIn(
                    "error(s) are located on annex files).", body["output"]["summary"]
                )
                if errors:
                    self.assertIn(
                        f"found {errors} error(s), ", body["output"]["summary"]
                    )

    def test_no_usable_report_gives_no_verdict(self):
        for label, report in (
            ("missing", None),
            ("empty", ""),
            ("malformed", "not json"),
            ("no issues array", '{"issues": {}}'),
        ):
            with self.subTest(report=label):
                body = self.finalize(self.validate(report))
                self.assert_check(body, "cancelled", NO_REPORT)
                self.assertIn("there is no verdict", body["output"]["text"])
                self.assertIn("central run logs for details", body["output"]["text"])

    def test_a_private_dataset_without_a_report_is_not_sent_to_the_logs(self):
        artifact = self.validate(None, sealed="true")
        body = self.finalize(artifact, private="true")
        self.assert_check(body, "cancelled", NO_REPORT)
        self.assertIn("`nemar dataset validate`", body["output"]["text"])
        self.assertNotIn("for details", body["output"]["text"])

    def test_many_errors_stay_within_the_report_and_the_text_limit(self):
        issues = [
            {
                "severity": "error",
                "code": f"CODE_{n % 40}",
                "location": f"/{'p' * 4000}{n}",
                "issueMessage": "\u00e9" * 5000,
            }
            for n in range(2000)
        ]
        artifact = self.validate(json.dumps({"issues": {"issues": issues}}))
        self.assertLess((self.tmp / "report.json").stat().st_size, 200_000)
        body = self.finalize(artifact)
        self.assertEqual(body["conclusion"], "failure")
        self.assertIn("found 2000 error(s)", body["output"]["summary"])
        self.assertIn("...and 15 more code(s)", body["output"]["text"])
        self.assertIn("more error(s) not shown", body["output"]["text"])
        self.assertLess(len(body["output"]["text"].encode()), 65_535)

    def test_report_text_cannot_act_as_a_workflow_command(self):
        issue = {
            "severity": "error",
            "code": "X",
            "location": "/a\n::error::b",
            "issueMessage": "",
        }
        self.validate(json.dumps({"issues": {"issues": [issue]}}))
        lines = self.log.splitlines()
        stop = next(
            n for n, line in enumerate(lines) if line.startswith("::stop-commands::")
        )
        token = lines[stop].removeprefix("::stop-commands::")
        self.assertRegex(token, r"^[0-9a-f]{32}$")
        self.assertEqual(lines[-1], f"::{token}::")
        self.assertLess(
            stop, next(n for n, line in enumerate(lines) if '"location"' in line)
        )


class UntrustedReports(Harness):
    def test_well_formed_reports_are_accepted(self):
        stats = (
            "(skipped 2 annex-pointer error(s) that need file content; "
            "0 of the reported error(s) are located on annex files)."
        )
        self.assert_check(
            self.finalize(zipped(GOOD)),
            "failure",
            f"BIDS validation found 1 error(s), 3 warning(s) {stats}",
        )
        body = self.finalize(zipped(PASSED))
        self.assert_check(
            body, "success", f"BIDS validation passed: 3 warning(s) {stats}"
        )
        self.assertNotIn("text", body["output"])

    def test_reports_that_give_no_verdict(self):
        two = io.BytesIO()
        with zipfile.ZipFile(two, "w") as archive:
            archive.writestr("report.json", json.dumps(PASSED))
            archive.writestr("../other", "x")
        row = GOOD["errors"][0]
        cases = {
            "no artifact": None,
            "not a zip": b"PK\x03\x04 broken",
            "another file name": zipped(PASSED, "../report.json"),
            "two files": two.getvalue(),
            "expands past the limit": zipped(
                b" " * 5_000_000 + json.dumps(PASSED).encode()
            ),
            "not JSON": zipped("{"),
            "deeply nested": zipped("[" * 400_000),
            "not an object": zipped([PASSED]),
            "success with errors": zipped(GOOD | {"outcome": "success"}),
            "success with a row": zipped(PASSED | {"errors": GOOD["errors"]}),
            "failure without errors": zipped(PASSED | {"outcome": "failure"}),
            "unknown outcome": zipped(PASSED | {"outcome": "neutral"}),
            "a boolean count": zipped(PASSED | {"real_errors": False}),
            "a negative count": zipped(PASSED | {"warnings": -1}),
            "a count as text": zipped(PASSED | {"warnings": "1); more"}),
            "a missing count": zipped(
                {key: value for key, value in PASSED.items() if key != "warnings"}
            ),
            "too many rows": zipped(
                GOOD | {"real_errors": 99, "errors": GOOD["errors"] * 51}
            ),
            "a row that is not an object": zipped(GOOD | {"errors": ["x"]}),
            "a field that is not text": zipped(
                GOOD | {"errors": [row | {"location": {"a": 1}}]}
            ),
        }
        for label, artifact in cases.items():
            with self.subTest(report=label):
                self.assert_check(self.finalize(artifact), "cancelled", NO_VERDICT)

    def test_a_listed_artifact_over_the_limit_is_not_downloaded(self):
        body = self.finalize(
            zipped(PASSED), listed=[("bids-report-1", 1_000_001, False)]
        )
        self.assert_check(body, "cancelled", NO_VERDICT)
        self.assertNotIn("/zip", (self.tmp / "gh.args").read_text())

    def test_the_newest_live_report_is_read(self):
        listed = [
            ("bids-report-1", 1, False),
            ("bids-report-2", 1, False),
            ("checkout-sealed-2", 1, False),
            ("bids-report-3", 1, True),
        ]
        body = self.finalize(zipped(PASSED), listed=listed)
        self.assertEqual(body["conclusion"], "success")
        self.assertIn("/artifacts/2/zip", (self.tmp / "gh.args").read_text())

    def test_a_report_counts_only_when_the_validate_job_succeeded(self):
        # The report of an earlier attempt is still listed after a re-run that did not finish.
        for result in ("failure", "cancelled", "skipped"):
            with self.subTest(result=result):
                (self.tmp / "gh.args").unlink(missing_ok=True)
                body = self.finalize(zipped(PASSED), validate=result)
                self.assert_check(body, "cancelled", NO_VERDICT)
                self.assertNotIn("artifacts", (self.tmp / "gh.args").read_text())
        self.assertEqual(self.finalize(zipped(PASSED))["conclusion"], "success")

    def test_a_private_report_may_hold_no_error(self):
        for report, private in ((GOOD, "true"), (GOOD | {"errors": []}, "false")):
            with self.subTest(private=private):
                body = self.finalize(zipped(report), private=private)
                self.assert_check(body, "cancelled", NO_VERDICT)

    def test_dataset_text_stays_inside_code_spans_and_out_of_the_log(self):
        hostile = "a`|</details>\n# [x](https://example.org) @someone \u202e::error::b"
        row = {
            "location": hostile,
            "code": hostile,
            "sub_code": hostile,
            "message": hostile,
        }
        body = self.finalize(
            zipped(GOOD | {"codes": [{"code": hostile, "count": 1}], "errors": [row]})
        )
        self.assertEqual(body["conclusion"], "failure")
        text = body["output"]["text"]
        outside = re.sub(r"`[^`\n]*`", "", text)
        for mark in ("example.org", "@someone", "::error", "# ["):
            self.assertIn(mark, text)
            self.assertNotIn(mark, outside)
        self.assertEqual(outside.count("</details>"), 1)
        self.assertNotIn("\u202e", text)
        table_row = text.splitlines()[-3]
        self.assertEqual(len(re.findall(r"(?<!\\)\|", table_row)), 4)
        self.assertNotIn("someone", self.logs)

    def test_the_app_token_is_used_for_the_patch_alone(self):
        self.finalize(zipped(PASSED))
        calls = (self.tmp / "gh.args").read_text().splitlines()
        tokens = (self.tmp / "gh.token").read_text().splitlines()
        self.assertEqual(len(calls), len(tokens))
        with_app = [call for call, token in zip(calls, tokens) if token == "app-token"]
        self.assertEqual(len(with_app), 1)
        self.assertTrue(
            with_app[0].startswith(
                f"api -X PATCH repos/nemarDatasets/{DATASET}/check-runs/42 "
            )
        )


class Opening(Harness):
    def inputs(self, code=0, **changes):
        values = {
            "DATASET_ID": DATASET,
            "HEAD_SHA": "a" * 40,
            "PR_NUMBER": "",
            "VALIDATOR_VERSION": "3.0.2",
        }
        return self.run_step(
            JOBS["open"], "Validate inputs", code=code, **(values | changes)
        )

    def test_accepted_and_refused_inputs(self):
        self.assertEqual(self.inputs()["dataset_id"], DATASET)
        self.inputs(PR_NUMBER="12", VALIDATOR_VERSION="3.0.0-alpha.3")
        for change in (
            {"DATASET_ID": ""},
            {"DATASET_ID": "nm0999001"},
            {"DATASET_ID": ".github"},
            {"DATASET_ID": "nm099900\n.github"},
            {"HEAD_SHA": ""},
            {"HEAD_SHA": "main"},
            {"HEAD_SHA": "a" * 40 + "\nprivate=false"},
            {"PR_NUMBER": "1 2"},
            {"VALIDATOR_VERSION": ""},
            {"VALIDATOR_VERSION": "3.0"},
            {"VALIDATOR_VERSION": "3.0.2/../x"},
        ):
            with self.subTest(change=change):
                self.assertEqual(self.inputs(code=1, **change), {})

    def test_only_a_clear_answer_takes_the_public_route(self):
        for answer, private in (
            ("false\n", "false"),
            ("true\n", "true"),
            ("null\n", "true"),
            ("", "true"),
        ):
            with self.subTest(answer=answer):
                (self.tmp / "private").write_text(answer)
                name = "See whether the dataset is private"
                self.assertEqual(
                    self.run_step(JOBS["open"], name), {"private": private}
                )


def git(*args, cwd):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.org", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class PrivateDatasets(Harness):
    SECRETS = ("sub-secret", "34 years", "SecretColumn", "Secret message")

    def report(self):
        issue = {
            "severity": "error",
            "code": "NOT_INCLUDED",
            "subCode": "SecretColumn",
            "location": "/sub-secret/a.txt",
            "issueMessage": "Secret message",
        }
        odd = issue | {"code": "sub-secret 34 years"}
        return {
            "issues": {"issues": [issue, issue, odd]},
            "summary": {
                "subjectMetadata": [{"participantId": "secret", "age": "34 years"}]
            },
        }

    def test_the_validator_step_prints_no_report_and_no_message(self):
        fake = self.tmp / "bin/deno"
        fake.write_text(
            "#!/bin/bash\necho 'cannot read /sub-secret/a.txt' >&2\n"
            f"cat <<'END'\n{json.dumps(self.report())}\nEND\nexit 16\n"
        )
        fake.chmod(0o700)
        self.run_step(
            VALIDATE, "Run BIDS validator", SEALED="true", VALIDATOR_VERSION="3.0.2"
        )
        self.assertIn("exited with code 16 and wrote 1 line(s)", self.log)
        for secret in self.SECRETS:
            self.assertNotIn(secret, self.log)
        # The same step on a public dataset prints both, as before.
        self.run_step(
            VALIDATE, "Run BIDS validator", SEALED="false", VALIDATOR_VERSION="3.0.2"
        )
        self.assertIn("34 years", self.log)
        self.assertIn("cannot read", self.log)

    def test_the_log_and_the_artifact_hold_counts_and_codes_only(self):
        (self.tmp / "work/.nemar").mkdir()
        (self.tmp / "work/.nemar/validation.json").write_text(json.dumps(self.report()))
        for name in ("annex-files.txt", "annex-unresolved.txt"):
            (self.tmp / name).write_text("")
        self.run_step(VALIDATE, "Check validation result", SEALED="true")
        report = (self.tmp / "report.json").read_text()
        for secret in self.SECRETS:
            self.assertNotIn(secret, self.log)
            self.assertNotIn(secret, report)
        self.assertIn("NOT_INCLUDED x 2\nOTHER x 1", self.log)
        self.assertEqual(json.loads(report)["errors"], [])

        body = self.finalize(zipped(report), private="true")
        self.assertEqual(body["conclusion"], "failure")
        self.assertIn("found 3 error(s)", body["output"]["summary"])
        self.assertIn("- `NOT_INCLUDED` x 2\n- `OTHER` x 1", body["output"]["text"])
        self.assertIn("`nemar dataset validate`", body["output"]["text"])
        self.assertNotIn("| File |", body["output"]["text"])

    def test_what_a_failing_tool_says_is_not_printed(self):
        (self.tmp / "work/.nemar").mkdir()
        (self.tmp / "work/.nemar/validation.json").write_text(json.dumps(self.report()))
        for name in ("annex-files.txt", "annex-unresolved.txt"):
            (self.tmp / name).write_text("")
        # The real jq, but the filter fails and quotes its input, as jq's own errors can.
        fake = self.tmp / "bin/jq"
        fake.write_text(
            '#!/bin/bash\ncase "$*" in *--slurpfile*) echo "sub-secret 34 years" >&2; exit 5 ;; esac\n'
            f'exec {shutil.which("jq")} "$@"\n'
        )
        fake.chmod(0o700)
        for sealed, shown in (("false", True), ("true", False)):
            with self.subTest(sealed=sealed):
                self.run_step(
                    VALIDATE, "Check validation result", code=5, SEALED=sealed
                )
                self.assertEqual("sub-secret" in self.log, shown)
                fixed = "::error::The result could not be read"
                self.assertEqual(self.log.splitlines().count(fixed), 0 if shown else 1)

    def test_the_sealed_route_sets_the_switch(self):
        self.assertEqual(
            VALIDATE["env"]["SEALED"], "${{ inputs.sealed_checkout != '' }}"
        )
        # The collect step prints counts, and nothing in it quotes the dataset on stderr. Its text
        # is nemar-cli's to compare, line by line, so the switch is not repeated there.
        for name in ("Run BIDS validator", "Check validation result"):
            self.assertIn("exec 2> ", step(VALIDATE, name)["run"])
        self.assertEqual(JOBS["finalize"]["needs"], ["open", "validate"])
        self.assertEqual(
            JOBS["finalize"]["env"]["PRIVATE"], "${{ needs.open.outputs.private }}"
        )


class SealedCheckout(Harness):
    def seal(self, source):
        """Commit what `source` holds, and run the fetch step over it; return the head and the key."""
        git("add", "-A", cwd=source)
        git("commit", "-q", "-m", "data", cwd=source)
        head = git("rev-parse", "HEAD", cwd=source)
        git("branch", "git-annex", cwd=source)
        git("commit", "-q", "--allow-empty", "-m", "later", cwd=source)
        git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=source)
        (self.tmp / "gitconfig").write_text(
            f'[url "file://{self.tmp}/remote/"]\n'
            "\tinsteadOf = https://github.com/nemarDatasets/\n"
        )
        outputs = self.run_step(
            JOBS["fetch"],
            "Fetch and seal the git objects",
            HEAD_SHA=head,
            GH_TOKEN="read-token",
            GIT_CONFIG_GLOBAL=str(self.tmp / "gitconfig"),
        )
        return head, outputs

    def source(self):
        source = self.tmp / "remote" / f"{DATASET}.git"
        source.mkdir(parents=True)
        git("init", "-q", "-b", "main", cwd=source)
        return source

    def open_sealed(self, head, key, code=0, **env):
        (self.tmp / "runner/sealed").mkdir()
        (self.tmp / "runner/checkout.sealed").rename(
            self.tmp / "runner/sealed/checkout.sealed"
        )
        self.run_step(
            VALIDATE,
            "Open the sealed git objects",
            code=code,
            HEAD_SHA=head,
            CHECKOUT_KEY=key,
            **env,
        )

    def test_a_private_dataset_arrives_whole(self):
        source = self.source()
        (source / "participants.tsv").write_text("participant_id\nsub-private\n")
        os.symlink(".git/annex/objects/K/K", source / "link.nii")
        head, outputs = self.seal(source)
        key = outputs["key"]
        self.assertRegex(key, r"^[0-9a-f]{64}$")
        self.assertEqual(outputs["artifact"], "checkout-sealed-1")
        self.assertNotIn(key, self.log)
        sealed = self.tmp / "runner/checkout.sealed"
        self.assertNotIn(b"refs/nemar", sealed.read_bytes())
        self.assertFalse((self.tmp / "runner/dataset.git/participants.tsv").exists())

        self.open_sealed(head, key)
        work = self.tmp / "work"
        self.assertEqual(git("rev-parse", "HEAD", cwd=work), head)
        self.assertEqual(git("status", "--porcelain", cwd=work), "")
        self.assertTrue(git("rev-parse", "refs/heads/git-annex", cwd=work))
        self.assertIn("sub-private", (work / "participants.tsv").read_text())
        self.assertTrue((work / "link.nii").is_symlink())
        self.assertNotIn("read-token", (work / ".git/config").read_text())

    @unittest.skipUnless(shutil.which("git-lfs"), "needs git-lfs, as on the runner")
    def test_the_checkout_asks_no_address_the_dataset_chose(self):
        hits = []

        class Count(socketserver.BaseRequestHandler):
            def handle(self):
                hits.append(1)

        server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Count)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        source = self.source()
        address = f"http://127.0.0.1:{server.server_address[1]}/lfs"
        (source / ".lfsconfig").write_text(f"[lfs]\n\turl = {address}\n")
        (source / ".gitattributes").write_text("*.bin filter=lfs\n")
        pointer = (
            "version https://git-lfs.github.com/spec/v1\n"
            f"oid sha256:{'a' * 64}\nsize 12\n"
        )
        (source / "x.bin").write_text(pointer)
        head, outputs = self.seal(source)
        # The filter that `git lfs install` sets up on the runner.
        lfs = self.tmp / "lfsconfig"
        lfs.write_text(
            '[filter "lfs"]\n\tsmudge = git-lfs smudge -- %f\n'
            "\tprocess = git-lfs filter-process\n\trequired = true\n"
            '[lfs]\n\tactivitytimeout = 2\n[lfs "transfer"]\n\tmaxretries = 1\n'
        )
        self.open_sealed(head, outputs["key"], GIT_CONFIG_GLOBAL=str(lfs))
        self.assertEqual((self.tmp / "work/x.bin").read_text(), pointer)
        self.assertEqual(hits, [])

        # Without the setting the same checkout does ask, so the test can fail.
        shutil.rmtree(self.tmp / "work/.git/lfs", ignore_errors=True)
        (self.tmp / "work/x.bin").unlink()
        subprocess.run(
            ["git", "checkout", "--", "x.bin"],
            cwd=self.tmp / "work",
            env=self.env | {"GIT_CONFIG_GLOBAL": str(lfs)},
            check=False,
            capture_output=True,
        )
        self.assertTrue(hits)

    def test_a_failed_checkout_names_no_file(self):
        source = self.source()
        (source / "sub-secret.txt").write_text("x\n")
        head, outputs = self.seal(source)
        (self.tmp / "work/sub-secret.txt").write_text("in the way\n")
        self.open_sealed(head, outputs["key"], code=1)
        self.assertIn("could not be checked out", self.log)
        self.assertNotIn("sub-secret", self.log)

    def test_debug_logging_stops_the_fetch(self):
        outputs = self.run_step(
            JOBS["fetch"],
            "Fetch and seal the git objects",
            code=1,
            HEAD_SHA="a" * 40,
            GH_TOKEN="t",
            RUNNER_DEBUG="1",
        )
        self.assertEqual(outputs, {})


if __name__ == "__main__":
    unittest.main()
