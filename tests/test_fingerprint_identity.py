"""Replaced files must not produce content evidence for the wrong file object."""

import os
from pathlib import Path

import pytest

from recovery_assurance.cli import main
from recovery_assurance.core import capture, compare, run_drill
from recovery_assurance.storage import Store


@pytest.fixture
def snapshot(tmp_path):
    source = tmp_path / "snapshot"
    source.mkdir()
    (source / "record.txt").write_bytes(b"original")
    return source


def replacement_for(target, replacement):
    """A distinct real file preserves the size and modification time of target."""
    original = target.stat()
    replacement.write_bytes(b"replaced")
    os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
    other = replacement.stat()
    assert other.st_size == original.st_size
    assert other.st_mtime_ns == original.st_mtime_ns
    assert other.st_ino and original.st_ino and other.st_ino != original.st_ino


class OnClose:
    def __init__(self, stream, action):
        self.stream = stream
        self.action = action

    def __enter__(self):
        return self.stream

    def __exit__(self, *_exception):
        self.stream.close()
        self.action()


def replace_after_close(monkeypatch, target, replacement):
    real_open = Path.open

    def opening(path, *args, **kwargs):
        stream = real_open(path, *args, **kwargs)
        return OnClose(stream, lambda: replacement.replace(target)) if path == target else stream

    monkeypatch.setattr(Path, "open", opening)


@pytest.mark.parametrize("operation", ["capture", "compare"])
def test_replacement_after_hashing_is_rejected_even_with_matching_size_and_mtime(
    snapshot, tmp_path, monkeypatch, operation
):
    baseline = capture(snapshot)
    target = snapshot / "record.txt"
    replacement = tmp_path / "replacement.txt"
    replacement_for(target, replacement)
    with monkeypatch.context() as patch:
        replace_after_close(patch, target, replacement)
        with pytest.raises(ValueError, match="changed"):
            capture(snapshot) if operation == "capture" else compare(baseline, snapshot)
    assert target.read_bytes() == b"replaced"


def test_replacement_between_stat_and_open_is_rejected(snapshot, tmp_path, monkeypatch):
    target = snapshot / "record.txt"
    replacement = tmp_path / "replacement.txt"
    replacement_for(target, replacement)
    real_open = Path.open

    def replace_then_open(path, *args, **kwargs):
        if path == target:
            replacement.replace(target)
        return real_open(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", replace_then_open)
        with pytest.raises(ValueError, match="changed"):
            capture(snapshot)
    assert target.read_bytes() == b"replaced"


def test_opened_file_must_match_path_even_if_original_path_is_restored(
    snapshot, tmp_path, monkeypatch
):
    target = snapshot / "record.txt"
    replacement = tmp_path / "replacement.txt"
    held = tmp_path / "held-original.txt"
    replacement_for(target, replacement)
    real_open = Path.open

    def swap_then_open(path, *args, **kwargs):
        if path != target:
            return real_open(path, *args, **kwargs)
        target.replace(held)
        replacement.replace(target)
        stream = real_open(path, *args, **kwargs)

        def restore_original():
            target.replace(replacement)
            held.replace(target)

        return OnClose(stream, restore_original)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", swap_then_open)
        with pytest.raises(ValueError, match="changed"):
            capture(snapshot)
    assert target.read_bytes() == b"original"


def test_capture_cli_does_not_save_baseline_for_a_replaced_file(
    snapshot, tmp_path, monkeypatch, capsys
):
    target = snapshot / "record.txt"
    replacement = tmp_path / "replacement.txt"
    baseline = tmp_path / "baseline.json"
    replacement_for(target, replacement)
    with monkeypatch.context() as patch:
        replace_after_close(patch, target, replacement)
        code = main(["capture", str(snapshot), "--manifest", str(baseline)])
    captured = capsys.readouterr()
    assert code == 2
    assert captured.out == ""
    assert captured.err.startswith("Error:")
    assert not baseline.exists()


def test_post_read_descriptor_change_is_detected_before_metadata_is_reset_on_close(
    snapshot, monkeypatch
):
    target = snapshot / "record.txt"
    before = target.stat()
    real_open = Path.open

    class ChangeDuringRead:
        def __init__(self, stream):
            self.stream = stream
            self.changed = False

        def __getattr__(self, name):
            return getattr(self.stream, name)

        def __enter__(self):
            return self

        def __exit__(self, *_exception):
            self.stream.close()
            os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))

        def read(self, size):
            block = self.stream.read(size)
            if block and not self.changed:
                self.changed = True
                with real_open(target, "wb") as writer:
                    writer.write(b"replaced")
                os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns + 2_000_000_000))
            return block

    def opening(path, *args, **kwargs):
        stream = real_open(path, *args, **kwargs)
        return ChangeDuringRead(stream) if path == target else stream

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", opening)
        with pytest.raises(ValueError, match="changed"):
            capture(snapshot)
    assert target.stat().st_mtime_ns == before.st_mtime_ns
    assert target.read_bytes() == b"replaced"


def test_drill_records_error_when_restored_file_is_replaced_after_hashing(
    snapshot, tmp_path, monkeypatch
):
    manifest = capture(snapshot)
    store = Store(tmp_path / "runs.db")
    real_open = Path.open

    def opening(path, *args, **kwargs):
        stream = real_open(path, *args, **kwargs)
        if path.name == "record.txt" and path != snapshot / "record.txt":
            replacement = path.with_name("replacement.txt")
            replacement_for(path, replacement)
            return OnClose(stream, lambda: replacement.replace(path))
        return stream

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", opening)
        report = run_drill(manifest, snapshot, store, dataset="operations")
    assert report["status"] == "error"
    assert report["integrity_ok"] is False
    assert report["comparison"] is None
    assert "ValueError" in report["error"]
    assert store.get(report["id"]) == report
    assert (snapshot / "record.txt").read_bytes() == b"original"
