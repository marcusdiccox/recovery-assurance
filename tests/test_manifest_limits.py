"""Baseline limits must apply to bytes read and fail before recording a drill."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from recovery_assurance.core import capture, load_manifest, run_drill
from recovery_assurance.storage import Store

LIMIT = 32 * 1024 * 1024


@pytest.fixture
def baseline(tmp_path):
    source = tmp_path / "synthetic-backup"
    source.mkdir()
    (source / "record.txt").write_bytes(b"synthetic")
    manifest = capture(source)
    manifest["files"]["record.txt"]["note"] = "synthetic annotation"
    path = tmp_path / "baseline.json"
    path.write_text(json.dumps(manifest), encoding="utf-8-sig")
    return source, manifest, path


def deep_document(manifest):
    return json.dumps(manifest)[:-1] + ',"note":' + "[" * 10000 + "0" + "]" * 10000 + "}"


def test_loader_rejects_excessive_nesting_as_a_validation_error(baseline):
    _, manifest, path = baseline
    path.write_text(deep_document(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="nesting"):
        load_manifest(path)


@pytest.mark.parametrize("command", ["drill", "run", "check"])
def test_cli_rejects_deep_manifest_without_a_traceback_or_new_evidence(baseline, tmp_path, command):
    source, manifest, path = baseline
    path.write_text(deep_document(manifest), encoding="utf-8")
    original = path.read_bytes()
    database = tmp_path / "runs.db"
    store = Store(database)
    if command == "drill":
        arguments = ["drill", "--manifest", str(path), "--backup", str(source)]
    elif command == "run":
        config = tmp_path / "datasets.json"
        config.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "datasets": {"synthetic": {"manifest": path.name, "backup": source.name}},
                }
            ),
            encoding="utf-8",
        )
        arguments = ["run", str(config), "--dataset", "synthetic"]
    else:
        arguments = [
            "check",
            "--dataset",
            "synthetic",
            "--max-age-hours",
            "24",
            "--manifest",
            str(path),
        ]
    result = subprocess.run(
        [sys.executable, "-m", "recovery_assurance", *arguments, "--db", str(database)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        timeout=15,
        check=False,
    )
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr.startswith("Error:")
    assert "nesting" in result.stderr
    assert "Traceback" not in result.stderr
    assert store.list() == []
    assert path.read_bytes() == original
    assert (source / "record.txt").read_bytes() == b"synthetic"


def test_loader_enforces_size_limit_when_manifest_grows_before_open(baseline, monkeypatch):
    _, _, path = baseline
    real_open = Path.open
    grown = False

    def grow_then_open(candidate, *args, **kwargs):
        nonlocal grown
        if candidate == path and not grown:
            grown = True
            with real_open(candidate, "ab") as stream:
                stream.write(b" " * LIMIT)
        return real_open(candidate, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", grow_then_open)
        with pytest.raises(ValueError, match="32 MiB"):
            load_manifest(path)
    assert grown
    assert path.stat().st_size > LIMIT


def test_valid_bom_manifest_at_exact_size_limit_preserves_annotations(baseline):
    _, manifest, path = baseline
    encoded = path.read_bytes()
    path.write_bytes(encoded + b" " * (LIMIT - len(encoded)))
    assert load_manifest(path) == manifest


def test_oversized_manifest_is_rejected_before_json_decode(baseline):
    _, _, path = baseline
    path.write_bytes(b"\xff" + b" " * LIMIT)
    with pytest.raises(ValueError, match="32 MiB"):
        load_manifest(path)


def test_unhashable_programmatic_nesting_is_a_validation_error_before_restore(baseline, tmp_path):
    source, manifest, _ = baseline
    nested = 0
    for _ in range(10000):
        nested = [nested]
    manifest["note"] = nested
    store = Store(tmp_path / "runs.db")
    with pytest.raises(ValueError, match="nesting"):
        run_drill(manifest, source, store)
    assert store.list() == []
    assert (source / "record.txt").read_bytes() == b"synthetic"


@pytest.mark.parametrize("chunk_size", [None, 1024 * 1024], ids=["full-read", "short-reads"])
def test_manifest_reader_caps_raw_input_and_does_not_accept_a_short_prefix(
    baseline, monkeypatch, chunk_size
):
    _, _, path = baseline
    with path.open("ab") as stream:
        stream.write(b" " * (LIMIT + 16384))
    real_open = Path.open
    consumed = []

    class ObservedRead:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *_exception):
            consumed.append(getattr(self.stream, "raw", self.stream).tell())
            self.stream.close()

        def read(self, size):
            return self.stream.read(min(size, chunk_size) if chunk_size else size)

    def opening(candidate, *args, **kwargs):
        stream = real_open(candidate, *args, **kwargs)
        return ObservedRead(stream) if candidate == path else stream

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", opening)
        with pytest.raises(ValueError, match="32 MiB"):
            load_manifest(path)
    assert consumed and consumed[0] <= LIMIT + 1
