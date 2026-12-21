#!/usr/bin/env python3
"""
Real-git integration test for scripts/emit_records.py.

No mocks, no fake data. We initialise an actual git repo in a tmp dir,
commit a real BIDS-shaped tree (committed `*_eeg.json` sidecars carrying
RecordingDuration/SamplingFrequency, `*_channels.tsv` with a type column,
one primary stored as a real git-annex symlink AND one stored as a git
blob, plus a root-level inherited sidecar), tag it v1.2.0, then invoke
emit_records.py against it and assert:

  - the emitted records validate against the released neuroschema v0.8.1
    schema (from NEUROSCHEMA_SCHEMA_DIR or the sibling checkout), and
  - the derived fields are correct, including the no-sidecar /
    no-channels.tsv / no-RecordingDuration -> null branches and BIDS
    inheritance from the dataset root.

The neuroschema validation arm is SKIPPED (not failed) when the sibling
checkout or the jsonschema dependency is unavailable, so the field-level
assertions still run in a bare environment; CI installs jsonschema so the
validation arm runs there. The field assertions are the real correctness
gate either way.

Run with either:
    python3 scripts/test_emit_records.py
    uv run --with jsonschema python scripts/test_emit_records.py
    uv run --with pytest --with jsonschema python -m pytest scripts/test_emit_records.py -q
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
EMIT = HERE / "emit_records.py"

# Sibling neuroschema checkout: ~/git/nemar/{nemarDatasets-github,neuroschema}
NEUROSCHEMA_DIR = HERE.parent.parent / "neuroschema"
NEUROSCHEMA_SCHEMA_DIR = Path(
    os.environ.get("NEUROSCHEMA_SCHEMA_DIR", str(NEUROSCHEMA_DIR / "schema"))
)
GIT_ENV = {
    "PATH": os.environ.get("PATH", os.defpath),
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
    "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
}

# Primary stored as a real git-annex symlink (locked mode).
ANNEX_KEY = "SHA256E-s12345--abcdef0123456789.edf"
ANNEX_REL_PATH = "sub-01/eeg/sub-01_task-rest_eeg.edf"
ANNEX_TARGET = f"../../.git/annex/objects/aa/bb/{ANNEX_KEY}/{ANNEX_KEY}"

# Second subject's primary stored as a plain git blob (a stub byte payload;
# Tier-1 never reads the primary's bytes, only enumerates the path).
BLOB_REL_PATH = "sub-02/eeg/sub-02_task-rest_eeg.edf"
HEADER_ONLY_REL_PATH = "sub-03/eeg/sub-03_task-rest_eeg.edf"


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True, env=GIT_ENV)


def setup_repo(repo: Path) -> None:
    """Initialise a real BIDS-shaped git repo and tag it v1.2.0.

    Tree:
      task-rest_eeg.json                        (ROOT sidecar; SF=256, PLF=60,
                                                 NO RecordingDuration -> inherited
                                                 by sub-02, overridden by sub-01)
      sub-01/eeg/sub-01_task-rest_eeg.json      (SF=256, RecordingDuration=10 ->
                                                 duration + ntimes path)
      sub-01/eeg/sub-01_task-rest_channels.tsv  (2 EEG + 1 EOG, real type col)
      sub-01/eeg/sub-01_task-rest_eeg.edf       (annex SYMLINK primary)
      sub-02/eeg/sub-02_task-rest_eeg.edf       (git BLOB primary; inherits the
                                                 ROOT sidecar -> SF=256 but
                                                 recording_duration/ntimes null;
                                                 NO channels.tsv -> nchans null)
    """
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "test@nemar.local")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "commit.gpgsign", "false")

    (repo / "dataset_description.json").write_text(
        json.dumps(
            {"Name": "Test", "BIDSVersion": "1.8.0", "DatasetType": "raw"}, indent=2
        )
    )
    (repo / "README").write_text("# Test dataset\n")

    # ROOT-level inherited sidecar: SamplingFrequency only, NO RecordingDuration.
    (repo / "task-rest_eeg.json").write_text(
        json.dumps(
            {"TaskName": "rest", "SamplingFrequency": 256, "PowerLineFrequency": 60},
            indent=2,
        )
    )

    # sub-01: a more-specific sidecar that ADDS RecordingDuration and a real
    # channels.tsv with a type column.
    (repo / "sub-01" / "eeg").mkdir(parents=True)
    (repo / "sub-01" / "eeg" / "sub-01_task-rest_eeg.json").write_text(
        json.dumps({"SamplingFrequency": 256, "RecordingDuration": 10}, indent=2)
    )
    channels = repo / "sub-01" / "eeg" / "sub-01_task-rest_channels.tsv"
    channels.write_text(
        "name\ttype\tunits\tstatus\n"
        "Fz\tEEG\tuV\tgood\n"
        "Cz\tEEG\tuV\tgood\n"
        "Pz\tEOG\tuV\tgood\n"
    )
    # sub-01 primary as a real annex-style symlink (locked mode).
    annex_path = repo / ANNEX_REL_PATH
    os.symlink(ANNEX_TARGET, annex_path)

    # sub-02: NO own sidecar (inherits the ROOT one -> SF=256, no
    # RecordingDuration), NO channels.tsv. Primary as a plain git blob.
    (repo / "sub-02" / "eeg").mkdir(parents=True)
    (repo / BLOB_REL_PATH).write_bytes(b"EDFSTUB\x00not-real-edf-bytes")

    header_only = repo / HEADER_ONLY_REL_PATH
    header_only.parent.mkdir(parents=True)
    header_only.write_bytes(b"EDFSTUB")
    header_only.with_name("sub-03_task-rest_channels.tsv").write_text("name\ttype\n")

    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "Initial dataset")
    git(repo, "tag", "-a", "v1.2.0", "-m", "Dataset release")

    # HEAD differs from the release in both commit and metadata.
    channels.write_text("name\ttype\nChangedAtHead\tEEG\n")
    git(repo, "commit", "-qam", "Change channels after release")


def run_emit(repo: Path, out: Path, *, version: str = "1.2.0") -> subprocess.CompletedProcess:
    """Invoke emit_records.py against the tmp repo."""
    return subprocess.run(
        [
            sys.executable,
            str(EMIT),
            "--dataset-id",
            "nm099999",
            "--version",
            version,
            "--repo-dir",
            str(repo),
            "--out-dir",
            str(out),
        ],
        check=True,
        capture_output=True,
        text=True,
        env=GIT_ENV,
    )


def _neuroschema_validate(records: list[dict]) -> list[str] | None:
    """Validate each record through the released neuroschema root envelope."""
    if not NEUROSCHEMA_SCHEMA_DIR.is_dir():
        if "NEUROSCHEMA_SCHEMA_DIR" in os.environ:
            raise FileNotFoundError(NEUROSCHEMA_SCHEMA_DIR)
        return None

    # The validation job checks out the tagged source; the local gate installs
    # the tagged package and supplies the schema files from the same tag.
    source = str(NEUROSCHEMA_SCHEMA_DIR.parent / "src")
    if source not in sys.path:
        sys.path.append(source)
    try:
        from neuroschema.validate import validate_document
    except ModuleNotFoundError:
        if "NEUROSCHEMA_SCHEMA_DIR" in os.environ:
            raise
        return None

    root = NEUROSCHEMA_SCHEMA_DIR / "neuroschema.schema.json"
    expected_id = "https://raw.githubusercontent.com/nemarOrg/neuroschema/v0.8.1/schema/neuroschema.schema.json"
    if json.loads(root.read_text())["$id"] != expected_id:
        raise ValueError(f"{root} must be from neuroschema v0.8.1")
    errors: list[str] = []
    for i, doc in enumerate(records):
        for e in validate_document(doc, schema_dir=NEUROSCHEMA_SCHEMA_DIR):
            path = ".".join(str(p) for p in e.absolute_path) or "(root)"
            errors.append(f"[{i}] {path}: {e.message}")
    return errors

class EmitRecordsRealGitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="emit-records-test-")
        cls.tmp = Path(cls._tmp.name)
        cls.repo = cls.tmp / "repo"
        cls.out = cls.tmp / "out"
        setup_repo(cls.repo)
        cls.clone = cls.tmp / "no-checkout"
        git(cls.tmp, "clone", "--quiet", "--no-checkout", str(cls.repo), str(cls.clone))
        cls.proc = run_emit(cls.clone, cls.out)
        cls.records = json.loads((cls.out / "records.json").read_text())
        tagged_out = cls.tmp / "out-tagged"
        run_emit(cls.clone, tagged_out, version="v1.2.0")
        cls.tagged_records = json.loads((tagged_out / "records.json").read_text())
        cls.by_path = {r["bids_relpath"]: r for r in cls.records}

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    # ---- output + process ---------------------------------------------------

    def test_process_succeeded(self):
        self.assertEqual(self.proc.returncode, 0, self.proc.stderr)

    def test_records_file_written(self):
        self.assertTrue((self.out / "records.json").exists())

    def test_records_is_json_array(self):
        self.assertIsInstance(self.records, list)

    def test_primaries_enumerated(self):
        # The annex-symlink primary and both git-blob primaries are records.
        self.assertEqual(
            set(self.by_path.keys()), {ANNEX_REL_PATH, BLOB_REL_PATH, HEADER_ONLY_REL_PATH}
        )

    # ---- neuroschema v0.8.1 validation --------------------------------------

    def test_records_validate_against_neuroschema_v081(self):
        errors = _neuroschema_validate(self.records + self.tagged_records)
        if errors is None:
            self.skipTest(
                "neuroschema sibling checkout or jsonschema unavailable; "
                "field-level assertions still cover correctness"
            )
        self.assertEqual(errors, [], "neuroschema validation errors:\n" + "\n".join(errors))

    # ---- annex-symlink primary (sub-01): full sidecar + channels.tsv --------

    def test_annex_record_core_fields(self):
        rec = self.by_path[ANNEX_REL_PATH]
        self.assertEqual(rec["schema_version"], "0.3.0")
        self.assertEqual(rec["doc_type"], "record")
        self.assertEqual(rec["dataset"], "nm099999")
        self.assertEqual(rec["modality"], "EEG")
        self.assertEqual(rec["datatype"], "eeg")
        self.assertEqual(rec["suffix"], "eeg")
        self.assertEqual(rec["file_extension"], ".edf")

    def test_annex_record_entities_mapped_to_long_keys(self):
        rec = self.by_path[ANNEX_REL_PATH]
        # sub-01_task-rest -> subject/task; only the six allowed keys present.
        self.assertEqual(rec["entities"], {"subject": "01", "task": "rest"})

    def test_annex_record_sampling_frequency_from_sidecar(self):
        rec = self.by_path[ANNEX_REL_PATH]
        self.assertEqual(rec["signal_properties"]["sampling_frequency"], 256)
        # sampling_frequency is signal_properties-only, NEVER in signal_summary.
        self.assertNotIn("sampling_frequency", rec["signal_summary"])

    def test_annex_record_recording_duration_and_ntimes(self):
        rec = self.by_path[ANNEX_REL_PATH]
        # RecordingDuration=10 from the more-specific sub-01 sidecar.
        self.assertEqual(rec["signal_summary"]["recording_duration"], 10)
        # ntimes = round(256 * 10) = 2560.
        self.assertEqual(rec["signal_summary"]["ntimes"], 2560)

    def test_annex_record_channels_from_tsv(self):
        rec = self.by_path[ANNEX_REL_PATH]
        # channels.tsv is AUTHORITATIVE: 3 data rows, 2 EEG + 1 EOG.
        self.assertEqual(rec["signal_summary"]["nchans"], 3)
        self.assertEqual(
            rec["signal_summary"]["channel_type_counts"], {"EEG": 2, "EOG": 1}
        )

    def test_annex_record_channel_names_from_tagged_tree_in_file_order(self):
        rec = self.by_path[ANNEX_REL_PATH]
        self.assertEqual(rec["signal_summary"]["channel_names"], ["Fz", "Cz", "Pz"])

    def test_header_only_channels_tsv_yields_null_channel_names(self):
        rec = self.by_path[HEADER_ONLY_REL_PATH]
        self.assertIsNone(rec["signal_summary"]["channel_names"])

    def test_bare_and_tagged_version_input_emit_bare_version(self):
        for records in (self.records, self.tagged_records):
            self.assertTrue(records)
            for rec in records:
                self.assertEqual(rec["provenance"]["version"], "1.2.0")

    def test_source_commit_is_peeled_from_annotated_tag(self):
        commit = git(self.clone, "rev-parse", "v1.2.0^{commit}").strip()
        self.assertNotEqual(commit, git(self.clone, "rev-parse", "v1.2.0").strip())
        head = git(self.clone, "rev-parse", "HEAD").strip()
        for rec in self.records + self.tagged_records:
            source_commit = rec["provenance"]["source_commit"]
            self.assertEqual(source_commit, commit)
            self.assertNotEqual(source_commit, head)

    def test_annex_record_provenance_digested_at(self):
        rec = self.by_path[ANNEX_REL_PATH]
        self.assertTrue(rec["provenance"]["digested_at"].endswith("Z"))
        # No forbidden duration_source key anywhere.
        self.assertNotIn("duration_source", rec["provenance"])

    # ---- git-blob primary (sub-02): inheritance + null branches -------------

    def test_blob_record_inherits_root_sidecar(self):
        rec = self.by_path[BLOB_REL_PATH]
        # sub-02 has no own sidecar; it inherits the ROOT task-rest_eeg.json
        # (SamplingFrequency=256) via the inheritance walk.
        self.assertEqual(rec["signal_properties"]["sampling_frequency"], 256)
        self.assertEqual(rec["entities"], {"subject": "02", "task": "rest"})

    def test_blob_record_recording_duration_null(self):
        rec = self.by_path[BLOB_REL_PATH]
        # ROOT sidecar declares NO RecordingDuration -> recording_duration null.
        self.assertIsNone(rec["signal_summary"]["recording_duration"])
        # ...and ntimes null because RecordingDuration is missing.
        self.assertIsNone(rec["signal_summary"]["ntimes"])

    def test_blob_record_no_channels_tsv_nchans_null(self):
        rec = self.by_path[BLOB_REL_PATH]
        # sub-02 has NO channels.tsv and no *ChannelCount fallback -> null.
        self.assertIsNone(rec["signal_summary"]["nchans"])
        self.assertIsNone(rec["signal_summary"]["channel_type_counts"])
        self.assertIsNone(rec["signal_summary"]["channel_names"])


class EmitRecordsNoSidecarTests(unittest.TestCase):
    """A primary with NO sidecar at all: signal_properties is omitted entirely
    and every signal_summary value is null, but the record still validates."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="emit-records-nosidecar-")
        cls.tmp = Path(cls._tmp.name)
        cls.repo = cls.tmp / "repo"
        cls.out = cls.tmp / "out"
        cls.repo.mkdir(parents=True)
        git(cls.repo, "init", "-q", "-b", "main")
        git(cls.repo, "config", "user.email", "test@nemar.local")
        git(cls.repo, "config", "user.name", "Test")
        git(cls.repo, "config", "commit.gpgsign", "false")
        (cls.repo / "dataset_description.json").write_text(
            json.dumps({"Name": "Bare", "BIDSVersion": "1.8.0"}, indent=2)
        )
        # A primary with NO sidecar and NO channels.tsv at all.
        (cls.repo / "sub-01" / "eeg").mkdir(parents=True)
        (cls.repo / "sub-01" / "eeg" / "sub-01_task-rest_eeg.edf").write_bytes(
            b"EDFSTUB\x00"
        )
        git(cls.repo, "add", "-A")
        git(cls.repo, "commit", "-q", "-m", "bare")
        git(cls.repo, "tag", "v1.2.0")
        run_emit(cls.repo, cls.out)
        cls.records = json.loads((cls.out / "records.json").read_text())

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_single_record(self):
        self.assertEqual(len(self.records), 1)

    def test_signal_properties_omitted_when_no_sidecar(self):
        rec = self.records[0]
        self.assertNotIn("signal_properties", rec)

    def test_all_signal_summary_values_null(self):
        rec = self.records[0]
        self.assertEqual(
            rec["signal_summary"],
            {
                "nchans": None,
                "ntimes": None,
                "recording_duration": None,
                "channel_type_counts": None,
                "channel_names": None,
            },
        )

    def test_bare_record_still_validates(self):
        errors = _neuroschema_validate(self.records)
        if errors is None:
            self.skipTest("neuroschema/jsonschema unavailable")
        self.assertEqual(errors, [], "\n".join(errors))


class ParseChannelsTsvUnitTests(unittest.TestCase):
    """Direct unit coverage of the channels.tsv parser branches (n/a skip,
    missing type column, short rows) without spinning a git repo."""

    def setUp(self):
        sys.path.insert(0, str(HERE))
        import emit_records

        self.parse = emit_records.parse_channels_tsv

    def test_na_and_empty_type_skipped_but_counted_in_nchans(self):
        text = (
            "name\ttype\tunits\n"
            "A\tEEG\tuV\n"
            "B\tn/a\tuV\n"
            "C\t\tuV\n"
            "D\tEOG\tuV\n"
        )
        nchans, counts, names = self.parse(text)
        self.assertEqual(nchans, 4)  # all 4 rows count toward nchans
        self.assertEqual(counts, {"EEG": 1, "EOG": 1})  # n/a + empty skipped
        self.assertEqual(names, ["A", "B", "C", "D"])

    def test_no_type_column_yields_null_counts(self):
        text = "name\tunits\nA\tuV\nB\tuV\n"
        nchans, counts, names = self.parse(text)
        self.assertEqual(nchans, 2)
        self.assertIsNone(counts)
        self.assertEqual(names, ["A", "B"])

    def test_bom_prefixed_header(self):
        self.assertEqual(self.parse("\ufeffname\ttype\nFz\tEEG\n"), (1, {"EEG": 1}, ["Fz"]))

    def test_channel_names_are_trimmed(self):
        self.assertEqual(self.parse("name\ttype\n  Fz  \tEEG\n"), (1, {"EEG": 1}, ["Fz"]))

    def test_unusable_name_yields_null_instead_of_partial_names(self):
        for row in ("EEG\t   ", "EEG", "EEG\tn/a"):
            with self.subTest(row=row):
                self.assertEqual(self.parse(f"type\tname\nEEG\tFz\n{row}\n"), (2, {"EEG": 2}, None))

    def test_no_name_column_yields_null_names(self):
        nchans, counts, names = self.parse("type\nEEG\n")
        self.assertEqual(nchans, 1)
        self.assertEqual(counts, {"EEG": 1})
        self.assertIsNone(names)

    def test_short_row_missing_type_cell(self):
        text = "name\ttype\nA\tEEG\nB\n"  # row B has no type cell
        nchans, counts, names = self.parse(text)
        self.assertEqual(nchans, 2)
        self.assertEqual(counts, {"EEG": 1})
        self.assertEqual(names, ["A", "B"])

    def test_header_only_channels_tsv_yields_null_nchans(self):
        # Zero data rows -> nchans None (not 0) so the *ChannelCount sidecar
        # fallback can fire in build_record.
        nchans, counts, names = self.parse("name\ttype\tunits\n")
        self.assertIsNone(nchans)
        self.assertIsNone(counts)
        self.assertIsNone(names)


class ModalityConfigUnitTests(unittest.TestCase):
    """Every PRIMARY_EXTS extension must have a suffix in MODALITY, or
    build_record silently skips that recording (modality is required)."""

    def setUp(self):
        sys.path.insert(0, str(HERE))
        import emit_records

        self.m = emit_records

    def test_nirs_suffix_is_mapped(self):
        # Regression: .snirf was in PRIMARY_EXTS with no `nirs` modality, so
        # every fNIRS recording was silently dropped.
        self.assertIn(".snirf", self.m.PRIMARY_EXTS)
        self.assertEqual(self.m.MODALITY.get("nirs"), "NIRS")
        self.assertIn("nirs", self.m.BIDS_DATATYPES)

    def test_every_primary_ext_has_a_modality(self):
        ext_suffix = {
            ".set": "eeg",  # EEGLAB carries eeg/meg/ieeg; eeg is the common case
            ".edf": "eeg",
            ".bdf": "eeg",
            ".vhdr": "eeg",
            ".fif": "meg",
            ".snirf": "nirs",
        }
        for ext in self.m.PRIMARY_EXTS:
            self.assertIn(ext, ext_suffix, f"{ext} missing from the smoke map")
            self.assertIn(
                ext_suffix[ext],
                self.m.MODALITY,
                f"PRIMARY_EXTS {ext} (suffix {ext_suffix[ext]}) has no MODALITY entry",
            )


class SkippedRecordingLogTest(unittest.TestCase):
    def test_a_skipped_recording_is_counted_and_not_named(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, out = Path(tmp) / "repo", Path(tmp) / "out"
            setup_repo(repo)
            (repo / "sub-01" / "eeg" / "sub-01_secretname.edf").write_bytes(b"EDFSTUB")
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "Add a recording without a known suffix")
            git(repo, "tag", "-a", "v1.3.0", "-m", "Dataset release")
            proc = run_emit(repo, out, version="1.3.0")
        self.assertIn("skipped 1 recording(s)", proc.stderr)
        self.assertNotIn("secretname", proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
