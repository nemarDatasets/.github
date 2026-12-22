#!/usr/bin/env python3
"""Run the workflow's result, conclusion and PATCH steps without GitHub."""

import json
import os
import re
import subprocess
import sys
import tempfile
from copy import deepcopy
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github/workflows/run-bids-validation.yml"
FIXTURES = ROOT / "scripts/fixtures/bids-annex"
EARLY_MINT = "Mint per-repo App token"
LATE_MINT = "Mint a fresh App token to finalize the check-run"
VALIDATOR = "Run BIDS validator"
RESULT = "Check validation result"
DECIDE = "Decide the check conclusion"
FINALIZE = "Finalize check-run on the dataset repo"
CONDITION = "always() && steps.check.outputs.check_id != ''"
MINT_WITH = {
    "app-id": "${{ secrets.NEMAR_APP_ID }}",
    "private-key": "${{ secrets.NEMAR_APP_PRIVATE_KEY }}",
    "owner": "nemarDatasets",
    "repositories": "${{ env.DATASET_ID }}",
}
EARLY_TOKEN = "${{ steps.app-token.outputs.token }}"
LATE_TOKEN = "${{ steps.finalize-token.outputs.token }}"
TOKEN_OUTPUTS = {EARLY_TOKEN: "early-token", LATE_TOKEN: "late-token"}
TITLES = {
    "success": "BIDS validation passed",
    "failure": "BIDS validation failed",
    "cancelled": "BIDS validation could not complete",
}
RETRY = "This is not a BIDS result; NEMAR runs the validation again."
NO_VERDICT = f"The run ended before the validator gave a verdict. {RETRY}"
NO_REPORT = "The BIDS validator did not produce a report"
NO_REPORT_SUMMARY = f"{NO_REPORT}."
NO_REPORT_DETAIL = (
    f"{NO_REPORT} with a list of issues, so there is no verdict. "
    "See the linked central run logs for details."
)
LOG_LINK = "\n\n[View central run logs](https://github.com/nemarDatasets/.github/actions/runs/123)"
PATCH_ARGS = ["api", "-X", "PATCH", "repos/nemarDatasets/nm099900/check-runs/42", "--silent", "--input", "-"]


def token_wiring(steps):
    names = [step.get("name") for step in steps]
    missing = [name for name in (EARLY_MINT, VALIDATOR, RESULT, LATE_MINT, FINALIZE)
               if name not in names]
    if missing:
        return [f"missing step: {name}" for name in missing]

    early = steps[names.index(EARLY_MINT)]
    late_index, finalize_index = names.index(LATE_MINT), names.index(FINALIZE)
    late, finalize = steps[late_index], steps[finalize_index]
    checks = {
        "late mint has the finalize-token id": late.get("id") == "finalize-token",
        "late mint always runs when a check exists": late.get("if") == CONDITION,
        "both mints use the same action": late.get("uses") == early.get("uses"),
        "both mints have the expected repository scope and inputs": (
            late.get("with") == early.get("with") == MINT_WITH
        ),
        "late mint immediately follows the result": late_index == names.index(RESULT) + 1,
        "only Decide runs between the late mint and Finalize": (
            names[late_index + 1:finalize_index] == [DECIDE]
        ),
        "Finalize reads the late token": finalize.get("env", {}).get("GH_TOKEN") == LATE_TOKEN,
        "the validator and later steps never read the early token": all(
            "steps.app-token." not in json.dumps(step) for step in steps[names.index(VALIDATOR):]
        ),
    }
    return [label for label, ok in checks.items() if not ok]


def run_case(scripts, token_expression, *, report=None, fixture=None, outcome=None,
             finalize_env=None):
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        (work / ".nemar").mkdir()
        if fixture:
            report = (fixture / "validation.json").read_text()
            for name in ("annex-files.txt", "annex-unresolved.txt"):
                (work / name).write_text((fixture / name).read_text())
        if report is not None:
            (work / ".nemar/validation.json").write_text(report)

        gh = work / "gh"
        gh.write_text(
            "#!/bin/bash\nset -eu\n"
            "printf '%s\\n' \"$@\" >> patch.args\n"
            "printf '%s\\n' \"${GH_TOKEN:-}\" >> patch.token\n"
            "cat >> patch.json\n"
        )
        gh.chmod(0o700)
        outputs = work / "github_output"
        env = {
            "PATH": f"{work}:{os.defpath}:{os.environ.get('PATH', '')}",
            "ANNEX_DIR": str(work),
            "GITHUB_OUTPUT": str(outputs),
            "DATASET_ID": "nm099900",
            "CHECK_ID": "42",
        }

        def run(script, variables):
            outputs.write_text("")
            # Keep the workflow's shared runner file private to this case.
            script = script.replace("/tmp/error-details.md", '"$ANNEX_DIR/error-details.md"')
            assert '${{' not in script
            subprocess.run(["bash", "-c", script], cwd=work, env=env | variables,
                           check=True, capture_output=True, text=True)
            return dict(line.split("=", 1) for line in outputs.read_text().splitlines())

        result = run(scripts[RESULT], {}) if outcome is None else {"outcome": outcome}
        result_env = {key: result.get(key.lower(), "") for key in ("OUTCOME", "SUMMARY")}
        if DECIDE in scripts:
            decision = run(scripts[DECIDE], result_env)
            final_env = {key: decision[key.lower()] for key in ("CONCLUSION", "TITLE", "SUMMARY")}
        else:
            # A reverted workflow maps the result directly in Finalize.
            final_env = result_env
        final_env["GH_TOKEN"] = TOKEN_OUTPUTS[token_expression]
        run(scripts[FINALIZE], final_env | (finalize_env or {}))
        assert (work / "patch.args").read_text().splitlines() == PATCH_ARGS
        return (json.loads((work / "patch.json").read_text()), result,
                (work / "patch.token").read_text().removesuffix("\n"))


def failures(body, result, token, conclusion, *, summary=None, details=False, real_errors=None):
    output = body["output"]
    checks = {
        "status": (body["status"], "completed"),
        "conclusion": (body["conclusion"], conclusion),
        "title": (output["title"], TITLES[conclusion]),
        "has text": ("text" in output, details),
        "token": (token, "late-token"),
    }
    if summary is not None:
        checks["summary"] = (output["summary"], summary + LOG_LINK)
    if real_errors is not None:
        checks["real_errors"] = (result.get("real_errors"), str(real_errors))
        checks["summary"] = (output["summary"], result["summary"] + LOG_LINK)
    return [f"{key}={got!r}, expected {want!r}" for key, (got, want) in checks.items()
            if got != want]


def main():
    workflow = yaml.safe_load(WORKFLOW.read_text())
    steps = next(job["steps"] for job in workflow["jobs"].values()
                 if any(step.get("name") == RESULT for step in job["steps"]))
    named = {step.get("name"): step for step in steps}
    scripts = {name: named[name]["run"] for name in (RESULT, DECIDE, FINALIZE) if name in named}
    scripts[FINALIZE] = (
        scripts[FINALIZE].replace("${{ github.repository }}", "nemarDatasets/.github")
        .replace("${{ github.run_id }}", "123")
    )

    failed = 0

    def record(label, errors):
        nonlocal failed
        failed += bool(errors)
        print(f"FAIL {label}: {', '.join(errors)}" if errors else f"ok   {label}")

    decide, finalize = named.get(DECIDE, {}), named[FINALIZE]
    wiring = {
        "Decide immediately precedes Finalize": steps[steps.index(finalize) - 1] == decide,
        "Decide has the conclusion id": decide.get("id") == "conclusion",
        "both steps always run when a check exists": (
            decide.get("if") == finalize.get("if") == CONDITION
        ),
        "Finalize reads Decide outputs": all(
            finalize["env"].get(key) == "${{ steps.conclusion.outputs." + key.lower() + " }}"
            for key in ("CONCLUSION", "TITLE", "SUMMARY")
        ),
        "Finalize only assigns the cancelled fallback": (
            re.findall(r"^\s*CONCLUSION=(.*)$", finalize["run"], re.MULTILINE)
            == ['"cancelled"']
        ),
    }
    record("workflow wiring", [label for label, ok in wiring.items() if not ok])
    token_errors = token_wiring(steps)
    record("token wiring", token_errors)
    token_expression = finalize["env"]["GH_TOKEN"]

    for label, report in (("missing report", None), ("empty report", ""),
                          ("malformed report", "not json"), ("no issues array", '{"issues": {}}')):
        try:
            body, result, token = run_case(scripts, token_expression, report=report)
        except subprocess.CalledProcessError as error:
            record(label, [f"shell exited {error.returncode}: {error.stderr.strip()}"])
            continue
        errors = failures(body, result, token, "cancelled", summary=f"{NO_REPORT_SUMMARY} {RETRY}",
                          details=True)
        if body["output"].get("text", "").strip() != NO_REPORT_DETAIL:
            errors.append("missing report detail differs")
        record(label, errors)
        if label == "empty report":
            print("empty report PATCH:", json.dumps(body, separators=(",", ":")))

    if DECIDE not in scripts:  # The baseline has no separate mapping to exercise.
        print(f"BIDS check conclusions: {failed} failed")
        return 1

    for label, options in (
        ("result skipped", {"outcome": ""}),
        ("unknown outcome", {"outcome": "bogus"}),
        ("Finalize without conclusion", {"outcome": "success", "finalize_env": {
            "CONCLUSION": "", "TITLE": TITLES["success"], "SUMMARY": "A prior summary",
        }}),
    ):
        patch = run_case(scripts, token_expression, **options)
        record(label, failures(*patch, "cancelled", summary=NO_VERDICT))

    for fixture, conclusion, count in (
        ("on007463-content", "failure", 1), ("on008446-nocontent", "success", 0)
    ):
        patch = run_case(scripts, token_expression, fixture=FIXTURES / fixture)
        record(fixture, failures(*patch, conclusion, details=bool(count), real_errors=count))

    for label, step, old, new, report in (
        ("Decide cancels", DECIDE, 'CONCLUSION="cancelled"', 'CONCLUSION="failure"', None),
        ("Result reports incomplete", RESULT, "outcome=incomplete", "outcome=failure", None),
        ("Result rejects empty output", RESULT,
         """jq -e '(.issues.issues | type) == "array"' .nemar/validation.json > /dev/null 2>&1""",
         "jq empty .nemar/validation.json 2>/dev/null", ""),
    ):
        assert scripts[step].count(old) == 1, f"mutation target changed: {old}"
        mutant = scripts | {step: scripts[step].replace(old, new, 1)}
        patch = run_case(mutant, token_expression, report=report)
        errors = failures(*patch, "cancelled")
        record(f"mutation caught: {label}", [] if errors else ["mutant passed"])
        if errors:
            print(f"  mutant failed: {errors[0]}")

    if not token_errors:
        late_index = steps.index(named[LATE_MINT])
        finalize_index = steps.index(finalize)
        early_index = steps.index(named[EARLY_MINT])
        wrong_token = deepcopy(steps)
        wrong_token[finalize_index]["env"]["GH_TOKEN"] = EARLY_TOKEN
        missing_condition = deepcopy(steps)
        del missing_condition[late_index]["if"]
        missing_scope = deepcopy(steps)
        del missing_scope[late_index]["with"]["repositories"]
        early_refresh = deepcopy(steps)
        early_refresh.insert(early_index + 1, early_refresh.pop(late_index))

        for label, mutant, expected in (
            ("Finalize reads the early token", wrong_token, "Finalize reads the late token"),
            ("late mint without a condition", missing_condition,
             "late mint always runs when a check exists"),
            ("late mint without repositories", missing_scope,
             "both mints have the expected repository scope and inputs"),
            ("late mint moved before the validator", early_refresh,
             "late mint immediately follows the result"),
        ):
            errors = token_wiring(mutant)
            record(f"mutation caught: {label}", [] if expected in errors else ["mutant passed"])

        patch = run_case(scripts, wrong_token[finalize_index]["env"]["GH_TOKEN"],
                         fixture=FIXTURES / "on008446-nocontent")
        errors = failures(*patch, "success", real_errors=0)
        record("mutation caught: PATCH receives the early token",
               [] if errors == ["token='early-token', expected 'late-token'"] else [str(errors)])

    print(f"BIDS check conclusions: {failed} failed")
    return int(bool(failed))


if __name__ == "__main__":
    sys.exit(main())
