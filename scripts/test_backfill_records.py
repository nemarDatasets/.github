"""Test backfill planning and missing-record probes against a loopback server."""

from __future__ import annotations

import io
import json
import sys
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _import():
    sys.path.insert(0, str(HERE))
    import backfill_records

    return backfill_records


# Real GET /datasets row shape (field names from the live API).
ROWS = [
    {"dataset_id": "nm000132", "latest_version": "1.1.1", "visibility": "public"},
    {"dataset_id": "on007052", "latest_version": "v1.0.0", "visibility": "public"},  # leading v stripped
    {"dataset_id": "nm000999", "latest_version": "1.0.0", "visibility": "private"},  # private -> skip
    {"dataset_id": "xx000001", "latest_version": "1.0.0", "visibility": "public"},  # sandbox -> skip
    {"dataset_id": "nm099999", "latest_version": "1.0.0", "visibility": "public"},  # default-excluded test
    {"dataset_id": "nm000000", "latest_version": "", "visibility": "public"},  # no version -> skip
]


class SelectDatasetsTests(unittest.TestCase):
    def setUp(self):
        self.m = _import()

    def test_public_nm_on_only_excludes_private_sandbox_test_versionless(self):
        got = self.m.select_datasets(ROWS, exclude={"nm099999"})
        self.assertEqual(got, [("nm000132", "1.1.1"), ("on007052", "1.0.0")])

    def test_exclude_set_is_honored(self):
        got = self.m.select_datasets(ROWS, exclude={"nm099999", "nm000132"})
        self.assertEqual(got, [("on007052", "1.0.0")])

    def test_result_is_sorted(self):
        rows = [
            {"dataset_id": "on009", "latest_version": "1.0.0", "visibility": "public"},
            {"dataset_id": "nm001", "latest_version": "1.0.0", "visibility": "public"},
        ]
        self.assertEqual(
            self.m.select_datasets(rows, exclude=set()),
            [("nm001", "1.0.0"), ("on009", "1.0.0")],
        )


class BuildPlanTests(unittest.TestCase):
    def setUp(self):
        self.m = _import()

    def test_latest_only_does_not_call_versions_lookup(self):
        def boom(_ds):
            raise AssertionError("versions_lookup must not run in latest-only mode")

        plan = self.m.build_plan(
            [("nm000132", "1.1.1"), ("on007052", "1.0.0")],
            all_versions=False,
            versions_lookup=boom,
        )
        self.assertEqual(plan, [("nm000132", "1.1.1"), ("on007052", "1.0.0")])

    def test_all_versions_expands_via_lookup(self):
        vmap = {"nm000132": ["1.0.0", "1.1.0", "1.1.1"], "on007052": ["1.0.0"]}
        plan = self.m.build_plan(
            [("nm000132", "1.1.1"), ("on007052", "1.0.0")],
            all_versions=True,
            versions_lookup=lambda ds: vmap[ds],
        )
        self.assertEqual(
            plan,
            [
                ("nm000132", "1.0.0"),
                ("nm000132", "1.1.0"),
                ("nm000132", "1.1.1"),
                ("on007052", "1.0.0"),
            ],
        )

    def test_latest_only_skips_versionless_dataset(self):
        plan = self.m.build_plan([("nm000132", "")], all_versions=False, versions_lookup=lambda ds: [])
        self.assertEqual(plan, [])


class MissingRecordsTests(unittest.TestCase):
    def setUp(self):
        self.m = _import()
        self.probes = []
        statuses = {
            "/nm000132/1.1.1/records.json": 200,
            "/on007052/1.0.0/records.json": 404,
            "/on007053/2.0.0/records.json": 503,
        }
        probes = self.probes

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path != "/datasets?limit=200&offset=0":
                    self.send_error(400)
                    return
                rows = [
                    *ROWS,
                    {"dataset_id": "on007053", "latest_version": "2.0.0", "visibility": "public"},
                ]
                body = json.dumps({"datasets": rows, "total_count": len(rows)}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_HEAD(self):
                probes.append((self.path, self.headers.get("User-Agent")))
                self.send_response(statuses.get(self.path, 400))
                self.end_headers()

            def log_message(self, *_args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def run_missing(self, *args, dispatch_workflow):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            result = self.m.main(
                ["--api-base", self.base, "--missing", "--sleep", "0", *args],
                data_base=self.base,
                dispatch_workflow=dispatch_workflow,
            )
        self.assertEqual(result, 0, err.getvalue())
        return out.getvalue(), err.getvalue()

    def test_missing_dry_run_classifies_head_responses_and_never_dispatches(self):
        def unexpected_dispatch(*_args):
            self.fail("dry run reached the workflow dispatch seam")

        out, err = self.run_missing(dispatch_workflow=unexpected_dispatch)
        self.assertIn("present=1 missing=1 unknown=1", out)
        self.assertIn("would dispatch: on007052  version=1.0.0", out)
        self.assertNotIn("would dispatch: on007053", out)
        self.assertIn("status unknown for on007053@2.0.0: 503", err)
        self.assertEqual(
            self.probes,
            [
                ("/nm000132/1.1.1/records.json", "nemar-records-backfill"),
                ("/on007052/1.0.0/records.json", "nemar-records-backfill"),
                ("/on007053/2.0.0/records.json", "nemar-records-backfill"),
            ],
        )

    def test_missing_apply_dispatches_only_confirmed_404(self):
        dispatched = []

        def capture_dispatch(repo, dataset, version):
            dispatched.append((repo, dataset, version))

        self.run_missing("--apply", dispatch_workflow=capture_dispatch)
        self.assertEqual(dispatched, [(self.m.DEFAULT_REPO, "on007052", "1.0.0")])


if __name__ == "__main__":
    unittest.main()
