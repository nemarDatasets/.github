#!/usr/bin/env python3
"""Ask NEMAR where a dataset is stored, before a workflow touches S3.

A dataset's objects are under `<id>/` or `prepublish/<id>/`, and only NEMAR's
database knows which (nemarOrg/nemar-cli ADR 0194). A guessed root is the wrong
one for a staged dataset, so every doubt here ends the job: no answer, an answer
for another dataset, or a root that does not belong to the location.

    DATASET_ID=nm000200 NEMAR_WEBHOOK_TOKEN=... \\
        python3 -I -S scripts/storage_location.py read|write

`-I -S` keeps installed packages and the working directory out of the process that
holds the token. `write` also refuses a dataset that is being promoted: its objects
are being copied and verified, so a write to either root could be lost. A reader
gets the source root, which is complete until the promotion ends.

`write` checks once, when it runs. It says nothing about a promotion that starts
later, while the job is still working: the promotion itself has to handle a write
that lands after its copy (nemarOrg/nemar-cli#3318, phase 4).

Prints `root=<root>` to GITHUB_OUTPUT when that is set. The log is public: the
token and the response body are never printed.

The origin is always production's, whatever callback URL a payload carries,
because these workflows only ever use the production bucket.

Exit: 0 answered, 1 no usable answer or refused, 2 usage.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

DEFAULT_API_BASE = "https://api.nemar.org"
# Six attempts over 3 minutes 10 seconds, long enough to outlast a deploy or a rate limit.
# With every attempt timing out it is under 5 minutes, which fits the shortest budget
# around it: the screen's 35-minute deadline inside a 45-minute job.
WAIT_SECONDS = (10, 20, 40, 60, 60)
TIMEOUT_SECONDS = 15
RETRIED_CLIENT_ERRORS = (408, 429)
MAX_BODY_BYTES = 65536
DATASET_ID_RE = re.compile(r"[a-z]{2}[0-9]{6}")

# location -> the root it means. The same table as nemar-cli's shared/storage-location.ts.
ROOTS = {
    "public": "{id}/",
    "prepublish": "prepublish/{id}/",
    "promoting": "prepublish/{id}/",
}


class LookupRefused(Exception):
    """There is no root this job may use. The message is safe for a public log."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the token to another host."""

    def redirect_request(self, *_args, **_kwargs):
        return None


def _get(url: str, token: str) -> tuple[int, bytes]:
    """(status, body). Status 0 is a request that got no complete answer."""
    request = urllib.request.Request(
        url,
        headers={"X-Webhook-Token": token, "User-Agent": "nemar-storage-location/1", "Accept": "application/json"},
    )
    try:
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=TIMEOUT_SECONDS) as response:
            return response.status, response.read(MAX_BODY_BYTES)
    except urllib.error.HTTPError as error:
        error.close()
        return error.code, b""
    except (OSError, http.client.HTTPException):
        return 0, b""


def storage_root(dataset_id: str, mode: str, token: str, api_base: str, wait_scale: float) -> tuple[str, str]:
    """(location, root) from NEMAR, or LookupRefused."""
    status, body = 0, b""
    for attempt, wait in enumerate((*WAIT_SECONDS, None), start=1):
        status, body = _get(f"{api_base}/webhooks/storage-location/{dataset_id}", token)
        print(f"storage-location attempt {attempt}: HTTP {status}", flush=True)
        if status != 0 and status < 500 and status not in RETRIED_CLIENT_ERRORS:
            break
        if wait is not None:
            time.sleep(wait * wait_scale)
    if status != 200:
        raise LookupRefused(f"NEMAR did not say where {dataset_id} is stored (HTTP {status})")

    try:
        answer = json.loads(body)
    except ValueError:
        answer = None
    if not isinstance(answer, dict):
        raise LookupRefused(f"NEMAR's answer for {dataset_id} is not a JSON object")
    if answer.get("dataset_id") != dataset_id:
        raise LookupRefused(f"NEMAR's answer is not about {dataset_id}")
    location = answer.get("location")
    if not isinstance(location, str) or location not in ROOTS:
        raise LookupRefused(f"NEMAR's answer for {dataset_id} has a location this workflow does not know")
    root = ROOTS[location].format(id=dataset_id)
    if answer.get("root") != root:
        raise LookupRefused(f"NEMAR's answer for {dataset_id} has a root that does not match its location")
    if mode == "write" and location == "promoting":
        raise LookupRefused(
            f"{dataset_id} is being promoted to public storage, and a write now could be lost; "
            "start the job again when the promotion has ended"
        )
    return location, root


def main(argv: list[str]) -> int:
    dataset_id = os.environ.get("DATASET_ID", "")
    token = os.environ.get("NEMAR_WEBHOOK_TOKEN", "")
    if len(argv) != 1 or argv[0] not in ("read", "write"):
        print("::error::usage: storage_location.py read|write", file=sys.stderr)
        return 2
    if not DATASET_ID_RE.fullmatch(dataset_id):
        print("::error::DATASET_ID is missing or is not a dataset id", file=sys.stderr)
        return 2
    if not token or not token.isascii() or not token.isprintable():
        print("::error::NEMAR_WEBHOOK_TOKEN is missing or malformed", file=sys.stderr)
        return 2
    api_base = os.environ.get("NEMAR_API_BASE") or DEFAULT_API_BASE
    # The tests shrink the waits; no workflow sets this.
    wait_scale = float(os.environ.get("STORAGE_LOCATION_WAIT_SCALE") or 1)

    try:
        location, root = storage_root(dataset_id, argv[0], token, api_base, wait_scale)
    except LookupRefused as refusal:
        print(f"::error::{refusal}. Nothing was read from or written to S3.", file=sys.stderr)
        return 1

    print(f"{dataset_id} is stored under {root} ({location})")
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as handle:
            handle.write(f"root={root}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
