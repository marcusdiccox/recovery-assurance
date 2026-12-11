"""Failed SQLite archives must not delete replacement files or mask missing outputs."""

import errno
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from recovery_assurance.cli import main
from recovery_assurance.core import capture, run_drill
from recovery_assurance.storage import Store


@pytest.fixture
def history(tmp_path):
    source = tmp_path / "synthetic"
    source.mkdir()
    (source / "record.txt").write_bytes(b"synthetic archive fixture")
    store = Store(tmp_path / "source.db")
    report = run_drill(capture(source), source, store, sample=True)
    with closing(sqlite3.connect(store.path)) as connection:
        assert connection.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
    return Store(store.path, read_only=True), report


def close_fault(monkeypatch, output, failure, action=None):
    """Run the real SQLite copy, then fault only after its destination closes."""
    real_connect = sqlite3.connect

    class Connection(sqlite3.Connection):
        def close(self):
            super().close()
            if action is not None:
                action()
            raise failure

    def connect(database, *args, **kwargs):
        if database == output:
            kwargs["factory"] = Connection
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", connect)


@pytest.mark.parametrize("interrupted", [False, True])
def test_failed_archive_preserves_replacement_after_destination_closes(
    history, tmp_path, monkeypatch, interrupted
):
    store, _report = history
    original = store.path.read_bytes()
    output = tmp_path / "archive.db"
    replacement = tmp_path / "replacement.db"
    replacement.write_bytes(b"preserve separately created evidence")
    failure = KeyboardInterrupt() if interrupted else OSError(errno.ENOSPC, "synthetic close fault")
    close_fault(monkeypatch, output, failure, lambda: replacement.replace(output))
    with pytest.raises(type(failure)) as caught:
        store.backup_to(output)
    assert caught.value is failure
    assert output.read_bytes() == b"preserve separately created evidence"
    assert store.path.read_bytes() == original


def test_missing_failed_output_does_not_replace_original_exception(history, tmp_path, monkeypatch):
    store, _report = history
    original = store.path.read_bytes()
    output = tmp_path / "archive.db"
    failure = OSError(errno.ENOSPC, "synthetic close fault")
    close_fault(monkeypatch, output, failure, output.unlink)
    with pytest.raises(OSError) as caught:
        store.backup_to(output)
    assert caught.value is failure
    assert not output.exists()
    assert store.path.read_bytes() == original


def test_reservation_close_failure_removes_owned_output_and_allows_retry(
    history, tmp_path, monkeypatch
):
    store, report = history
    original = store.path.read_bytes()
    output = tmp_path / "archive.db"
    failure = OSError(errno.ENOSPC, "synthetic reservation close fault")
    real_open = Path.open

    class CloseFault:
        def __init__(self, stream):
            self.stream = stream

        def __getattr__(self, name):
            return getattr(self.stream, name)

        def __enter__(self):
            return self

        def __exit__(self, *_exception):
            self.stream.close()
            raise failure

    def open_file(path, *args, **kwargs):
        stream = real_open(path, *args, **kwargs)
        return CloseFault(stream) if path == output else stream

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", open_file)
        with pytest.raises(OSError) as caught:
            store.backup_to(output)
    assert caught.value is failure
    assert not output.exists()
    store.backup_to(output)
    assert Store(output, read_only=True).get(report["id"]) == report
    assert store.path.read_bytes() == original


def test_failed_archive_without_file_identity_is_left_for_inspection(
    history, tmp_path, monkeypatch
):
    store, report = history
    original = store.path.read_bytes()
    output = tmp_path / "archive.db"
    failure = OSError(errno.ENOSPC, "synthetic close fault")
    real_fstat = os.fstat

    def unknown_identity(descriptor):
        fields = list(real_fstat(descriptor))
        fields[1] = 0
        return os.stat_result(fields)

    close_fault(monkeypatch, output, failure)
    monkeypatch.setattr(os, "fstat", unknown_identity)
    with pytest.raises(OSError) as caught:
        store.backup_to(output)
    assert caught.value is failure
    assert output.exists()
    assert Store(output, read_only=True).get(report["id"]) == report
    assert store.path.read_bytes() == original


def test_failed_archive_cli_cleans_owned_output_and_retries(history, tmp_path, monkeypatch, capsys):
    store, report = history
    original = store.path.read_bytes()
    output = tmp_path / "archive.db"
    arguments = ["backup-history", "--db", str(store.path), "--output", str(output)]
    failure = OSError(errno.ENOSPC, "synthetic close fault")
    with monkeypatch.context() as patch:
        close_fault(patch, output, failure)
        assert main(arguments) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "synthetic close fault" in captured.err
    assert not output.exists()
    assert main(arguments) == 0
    assert Store(output, read_only=True).get(report["id"]) == report
    assert store.path.read_bytes() == original


def test_archive_cleanup_refusal_is_reported_without_success(
    history, tmp_path, monkeypatch, capsys
):
    store, _report = history
    original = store.path.read_bytes()
    output = tmp_path / "archive.db"
    failure = OSError(errno.ENOSPC, "synthetic close fault")
    real_unlink = Path.unlink

    def refused_cleanup(path, *args, **kwargs):
        if path == output:
            raise PermissionError("synthetic cleanup denied")
        return real_unlink(path, *args, **kwargs)

    close_fault(monkeypatch, output, failure)
    monkeypatch.setattr(Path, "unlink", refused_cleanup)
    assert main(["backup-history", "--db", str(store.path), "--output", str(output)]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "synthetic cleanup denied" in captured.err
    assert output.exists()
    assert store.path.read_bytes() == original
