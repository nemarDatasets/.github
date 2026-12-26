#!/usr/bin/env python3
"""Turn the validate job's report into the final state of the `Run BIDS Validation` check run.

Used by the finalize job of .github/workflows/run-bids-validation.yml. The report comes from the
job that opened the dataset, so it is untrusted: it is read up to a fixed size, straight from the
zip and never unpacked to disk; every field must have the expected type; the conclusion, the title
and the summary are built here from the counts; and text from the dataset only ever appears inside
code spans, cut short. A report that is missing, too large, malformed or contradicts itself gives
`cancelled` (no verdict), never `success` or `failure`.

The report of a private dataset passes through this public repository, so it holds counts and error
codes only. Its check says so and tells the dataset's authors how to list the errors themselves.

This script holds no token. It prints the conclusion and nothing of the report.

    python3 -I scripts/bids_check_body.py --report report.zip --private false \\
        --details-url URL --output body.json
"""

from __future__ import annotations

import argparse
import json
import sys
import unicodedata
import zipfile
from pathlib import Path

REPORT_NAME = "report.json"
MAX_REPORT_BYTES = 1_000_000
MAX_COUNT = 1_000_000_000
MAX_ERRORS = 50
MAX_CODES = 25
# GitHub refuses output[text] over 65,535 characters.
MAX_TEXT_BYTES = 60_000

TITLES = {
    "success": "BIDS validation passed",
    "failure": "BIDS validation failed",
    "cancelled": "BIDS validation could not complete",
}
RETRY = "This is not a BIDS result; NEMAR runs the validation again."
NO_VERDICT = "The run ended before the validator gave a verdict."
NO_REPORT = "The BIDS validator did not produce a report."
NO_REPORT_DETAIL = "The BIDS validator did not produce a report with a list of issues, so there is no verdict."
PUBLIC_NOTE = "See the linked central run logs for details."
PRIVATE_NOTE = (
    "This dataset is private and the central run logs are public, so files and messages are not "
    "listed here or there. To see them, run `nemar dataset validate` in your copy of the dataset."
)


class BadReport(ValueError):
    """The report is not one the validate job writes. The message is fixed text."""


def read_report(path: Path) -> dict:
    """The one JSON object of the artifact, read up to MAX_REPORT_BYTES."""
    if not path.is_file():
        raise BadReport("there is no report")
    try:
        with zipfile.ZipFile(path) as archive:
            if archive.namelist() != [REPORT_NAME]:
                raise BadReport("the artifact does not hold exactly one report")
            with archive.open(REPORT_NAME) as member:
                data = member.read(MAX_REPORT_BYTES + 1)
    except BadReport:
        raise
    except Exception as error:  # any fault in a damaged zip means no report
        raise BadReport("the artifact cannot be read") from error
    if len(data) > MAX_REPORT_BYTES:
        raise BadReport("the report is too large")
    try:
        report = json.loads(data)
    except (ValueError, RecursionError) as error:
        raise BadReport("the report is not JSON") from error
    if not isinstance(report, dict):
        raise BadReport("the report is not an object")
    return report


def count(report: dict, key: str) -> int:
    value = report.get(key)
    if type(value) is not int or not 0 <= value <= MAX_COUNT:
        raise BadReport(f"{key} is not a count")
    return value


def code_span(value: object, limit: int) -> str:
    """Dataset text as an inert Markdown code span for a table cell or a list item."""
    if not isinstance(value, str):
        raise BadReport("a field is not text")
    # Control, format (bidirectional marks included), surrogate and separator characters.
    text = "".join(
        " " if unicodedata.category(char) in {"Cc", "Cf", "Cs", "Zl", "Zp"} else char
        for char in value[:limit]
    )
    text = text.replace("`", "'").replace("|", "\\|").strip()
    return f"`{text}`" if text else ""


def entries(report: dict, key: str, most: int) -> list[dict]:
    value = report.get(key)
    if not isinstance(value, list) or len(value) > most:
        raise BadReport(f"{key} is not a short list")
    if not all(isinstance(entry, dict) for entry in value):
        raise BadReport(f"{key} holds something other than objects")
    return value


def error_text(report: dict, errors: int, private: bool) -> str:
    """The Markdown shown on the dataset's own check: errors by code, then the first rows."""
    code_count = count(report, "code_count")
    codes = entries(report, "codes", MAX_CODES)
    rows = entries(report, "errors", MAX_ERRORS)
    if (
        bool(rows) == private
        or not codes
        or len(rows) > errors
        or not len(codes) <= code_count <= errors
    ):
        raise BadReport("the lists do not match the counts")
    by_code = [
        f"- {code_span(entry.get('code'), 100)} x {count(entry, 'count')}"
        for entry in codes
    ]
    if code_count > len(codes):
        by_code.append(f"- ...and {code_count - len(codes)} more code(s)")
    head = (
        "### BIDS validation errors\n\n"
        f"**{errors} error(s)** across **{code_count} code(s)**:\n\n"
        + "\n".join(by_code)
    )
    if private:
        return f"{head}\n\n{PRIVATE_NOTE}"
    table = []
    size = len(head.encode())
    for row in rows:
        code = row.get("code")
        sub_code = row.get("sub_code")
        if not isinstance(code, str) or not isinstance(sub_code, str):
            raise BadReport("a field is not text")
        label = f"{code[:100]} / {sub_code[:100]}" if sub_code else code[:100]
        line = (
            f"| {code_span(row.get('location'), 500) or '`-`'} | {code_span(label, 203)} "
            f"| {code_span(row.get('message'), 140)} |"
        )
        size += len(line.encode()) + 1
        if size > MAX_TEXT_BYTES - 1_000:
            break
        table.append(line)
    text = (
        f"{head}\n\n<details><summary>First {len(table)} error(s)</summary>\n\n"
        "| File | Code | Detail |\n|---|---|---|\n"
        + "\n".join(table)
        + "\n\n</details>"
    )
    if errors > len(table):
        text += (
            f"\n\n_...and {errors - len(table)} more error(s) not shown; "
            "full report in the linked central run._"
        )
    return text


def decide(report: dict, private: bool) -> tuple[str, str, str]:
    """(conclusion, summary, text) from a report's counts."""
    outcome = report.get("outcome")
    if outcome == "incomplete":
        note = PRIVATE_NOTE if private else PUBLIC_NOTE
        return "cancelled", f"{NO_REPORT} {RETRY}", f"{NO_REPORT_DETAIL} {note}"
    errors = count(report, "real_errors")
    warnings = count(report, "warnings")
    stats = (
        f"skipped {count(report, 'annex_errors')} annex-pointer error(s) that need file content; "
        f"{count(report, 'annex_located_errors')} of the reported error(s) are located on annex files"
    )
    if outcome == "failure" and errors > 0:
        summary = (
            f"BIDS validation found {errors} error(s), {warnings} warning(s) ({stats})."
        )
        return "failure", summary, error_text(report, errors, private)
    if outcome == "success" and errors == 0 and report.get("errors") == []:
        return (
            "success",
            f"BIDS validation passed: {warnings} warning(s) ({stats}).",
            "",
        )
    raise BadReport("the outcome does not match the counts")


def check_body(path: Path, details_url: str, private: bool) -> dict:
    """The body of the PATCH that completes the check run."""
    try:
        conclusion, summary, text = decide(read_report(path), private)
    except Exception as error:  # noqa: BLE001 - the check must close whatever the report holds
        reason = error if isinstance(error, BadReport) else type(error).__name__
        print(f"No verdict: {reason}")
        conclusion, summary, text = "cancelled", f"{NO_VERDICT} {RETRY}", ""
    output = {
        "title": TITLES[conclusion],
        "summary": f"{summary}\n\n[View central run logs]({details_url})",
    }
    if text:
        output["text"] = text
    return {"status": "completed", "conclusion": conclusion, "output": output}


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Build the final state of the BIDS check run."
    )
    parser.add_argument(
        "--report", type=Path, required=True, help="the downloaded artifact (zip)"
    )
    parser.add_argument(
        "--private",
        choices=("true", "false"),
        required=True,
        help="whether the dataset is private, as the open job found it",
    )
    parser.add_argument(
        "--details-url", required=True, help="the central run's address"
    )
    parser.add_argument(
        "--output", type=Path, required=True, help="where to write the JSON body"
    )
    args = parser.parse_args()
    body = check_body(args.report, args.details_url, args.private == "true")
    args.output.write_text(json.dumps(body))
    print(f"Conclusion: {body['conclusion']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
