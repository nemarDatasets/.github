"""Exercise central workflow writes in throwaway local Git repositories."""

import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github/workflows"
CI_SKIP = re.compile(
    r"\[(?:skip ci|ci skip|no ci|skip actions|actions skip)\]|\*\*\*NO_CI\*\*\*",
    re.IGNORECASE,
)


def steps(filename, job):
    return yaml.safe_load((WORKFLOWS / filename).read_text())["jobs"][job]["steps"]


def local_git(directory, branch):
    work = Path(directory) / "work"
    work.mkdir()
    remote = Path(directory) / "remote.git"
    env = {
        "PATH": os.environ["PATH"],
        "LC_ALL": "C",
        "GIT_ALLOW_PROTOCOL": "file",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Fixture",
        "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
        "GIT_COMMITTER_NAME": "Fixture",
        "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
    }

    def run(*args, **extra_env):
        result = subprocess.run(
            args,
            cwd=work,
            env=env | extra_env,
            check=False,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        if result.returncode != 0:
            raise AssertionError(
                f"{args[0]} exited {result.returncode}: {result.stdout}"
            )
        return result.stdout.strip()

    run("git", "init", "--bare", str(remote))
    run("git", "init", "-b", branch)
    run("git", "commit", "--allow-empty", "-m", "Initial commit")
    run("git", "remote", "add", "origin", str(remote))
    run("git", "push", "origin", branch)
    return run


class DatasetCommitWorkflowsTest(unittest.TestCase):
    def test_workflows_contain_no_ci_skip_markers(self):
        for path in sorted(WORKFLOWS.glob("*.y*ml")):
            with self.subTest(workflow=path.name):
                self.assertNotRegex(path.read_text(), CI_SKIP)

    def test_enrichment_writes_one_commit_when_metadata_changes(self):
        step = next(
            step
            for step in steps("run-enrichment.yml", "enrich")
            if step.get("id") == "enrich"
        )
        # Run the real workflow's write phase against Git with the Worker payload
        # already on disk. The preceding phase only requests that payload over HTTP.
        start = "METADATA_PATH=$(jq -r"
        before, found, after = step["run"].partition(start)
        self.assertTrue(found and "curl" in before)
        write_phase = found + after
        subject = "Update NEMAR metadata (pipeline: enriched)"
        metadata = '{"pipeline_stage":"enriched"}'

        def enrich(run, body, payload, branch):
            body.write_text(payload)
            return run(
                "bash",
                "-euo",
                "pipefail",
                "-c",
                write_phase,
                BODY_FILE=str(body),
                BRANCH_REF=branch,
                REPO_NAME="fixture",
            )

        for branch in ("main", "release/v2.0.0"):
            with self.subTest(branch=branch), tempfile.TemporaryDirectory() as tmp:
                run = local_git(tmp, branch)
                body = Path(tmp) / "response.json"
                payload = json.dumps(
                    {
                        "metadata_path": ".nemar/metadata.json",
                        "metadata_content": metadata,
                        "commit_message": subject,
                        "bidsignore_entries": [".nemar/"],
                    }
                )

                enrich(run, body, payload, branch)
                tip = run("git", "rev-parse", f"origin/{branch}")
                self.assertEqual(run("git", "log", "-1", "--format=%s", tip), subject)
                self.assertCountEqual(
                    run(
                        "git", "diff-tree", "--no-commit-id", "--name-only", "-r", tip
                    ).splitlines(),
                    [".nemar/metadata.json", ".bidsignore"],
                )
                self.assertEqual(
                    run("git", "show", f"{tip}:.nemar/metadata.json"), metadata
                )
                self.assertIn("nothing to commit", enrich(run, body, payload, branch))
                self.assertEqual(run("git", "rev-parse", "HEAD"), tip)
                self.assertEqual(
                    run("git", "ls-remote", "origin", f"refs/heads/{branch}").split()[
                        0
                    ],
                    tip,
                )

    def test_pr_merge_tag_step_is_filtered_after_the_first_push(self):
        by_name = {
            step["name"]: step for step in steps("run-pr-merge.yml", "create-release")
        }
        check = by_name["Check if tag exists"]["run"].replace(
            "${{ steps.version.outputs.version }}", "2.0.0"
        )
        create = by_name["Create tag if missing"]
        self.assertEqual(create["if"], "steps.check_tag.outputs.exists == 'false'")
        with tempfile.TemporaryDirectory() as tmp:
            run = local_git(tmp, "main")
            output = Path(tmp) / "output"
            run("bash", "-c", check, GITHUB_OUTPUT=str(output))
            self.assertEqual(output.read_text(), "exists=false\n")
            run("bash", "-c", create["run"], VERSION="2.0.0")
            self.assertTrue(run("git", "ls-remote", "origin", "refs/tags/v2.0.0"))
            output.unlink()
            run("bash", "-c", check, GITHUB_OUTPUT=str(output))
            self.assertEqual(output.read_text(), "exists=true\n")

    def test_checks_and_tag_refresh_do_not_write_branch_commits(self):
        for filename, jobs in (
            ("run-bids-validation.yml", ("open", "fetch", "finalize")),
            ("run-version-check.yml", ("version-check",)),
        ):
            with self.subTest(workflow=filename):
                commands = "\n".join(
                    step.get("run", "") for job in jobs for step in steps(filename, job)
                )
                writes = re.findall(
                    r"gh api -X (?:POST|PUT|PATCH|DELETE) ([^\n]+)", commands
                )
                self.assertEqual(len(writes), 2)
                self.assertTrue(all("/check-runs" in write for write in writes))
                self.assertNotRegex(commands, r"\bgit\s+(?:push|commit|tag)\b")
        doi_steps = steps("run-version-doi.yml", "publish-doi")
        refresh = next(
            step for step in doi_steps if step["name"].startswith("Refresh enrichment")
        )
        self.assertIn(r"\"client_commits\": true", refresh["run"])
        self.assertNotRegex(
            "\n".join(step.get("run", "") for step in doi_steps),
            r"\bgit\s+(?:push|commit|tag)\b",
        )


if __name__ == "__main__":
    unittest.main()
