"""Failed exports must not leave owned partial evidence or damage other files."""

import errno
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from recovery_assurance.cli import main
from recovery_assurance.core import capture, run_drill
from recovery_assurance.storage import Store


@pytest.fixture
def evidence(tmp_path):
    source = tmp_path / "synthetic"
    source.mkdir()
    (source / "record.txt").write_bytes(b"synthetic backup")
    store = Store(tmp_path / "history.db")
    report = run_drill(capture(source), source, store, dataset="operations")
    assert report["status"] == "passed"
    with closing(sqlite3.connect(store.path)) as connection:
        assert connection.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
    return store.path, report


class FaultyOutput:
    """Write to a real file, injecting only the selected OS failure boundary."""

    def __init__(self, stream, failure, *, on_close=False, replacement=None):
        self.stream = stream
        self.failure = failure
        self.on_close = on_close
        self.replacement = replacement

    def __getattr__(self, name):
        return getattr(self.stream, name)

    def __enter__(self):
        return self

    def __exit__(self, *_exception):
        self.stream.close()
        if self.on_close:
            raise self.failure

    def write(self, document):
        if self.on_close:
            return self.stream.write(document)
        self.stream.write(document[:40])
        self.stream.flush()
        if self.replacement is not None:
            self.stream.close()
            self.replacement.replace(self.stream.name)
        raise self.failure


def arguments(database, report, output, format):
    return [
        "export",
        report["id"],
        "--db",
        str(database),
        "--format",
        format,
        "--output",
        str(output),
    ]


@pytest.mark.parametrize("format", ["json", "html"])
@pytest.mark.parametrize("fault", ["write", "close", "interrupt"])
def test_failed_export_removes_partial_output_and_allows_retry(
    evidence, tmp_path, monkeypatch, capsys, format, fault
):
    database, report = evidence
    output = tmp_path / f"saved evidence.{format}"
    before = database.read_bytes()
    failure = (
        KeyboardInterrupt()
        if fault == "interrupt"
        else OSError(errno.ENOSPC, "synthetic disk-full fault")
    )
    real_open = Path.open

    def faulty_open(path, *args, **kwargs):
        stream = real_open(path, *args, **kwargs)
        return (
            FaultyOutput(stream, failure, on_close=fault == "close") if path == output else stream
        )

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", faulty_open)
        if fault == "interrupt":
            with pytest.raises(KeyboardInterrupt) as caught:
                main(arguments(database, report, output, format))
            assert caught.value is failure
        else:
            assert main(arguments(database, report, output, format)) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "" if fault == "interrupt" else captured.err.startswith("Error:")
    assert database.read_bytes() == before
    assert not output.exists()
    assert main(arguments(database, report, output, format)) == 0
    document = output.read_text(encoding="utf-8")
    if format == "json":
        assert json.loads(document) == report
    else:
        assert report["id"] in document and document.endswith("</html>")
    assert database.read_bytes() == before


@pytest.mark.parametrize("format", ["json", "html"])
def test_export_failure_preserves_a_replacement_output(
    evidence, tmp_path, monkeypatch, capsys, format
):
    database, report = evidence
    original = database.read_bytes()
    output = tmp_path / f"evidence.{format}"
    replacement = tmp_path / "replacement.txt"
    replacement.write_bytes(b"preserve replacement evidence")
    failure = OSError(errno.ENOSPC, "synthetic write fault")
    real_open = Path.open

    def replacing_open(path, *args, **kwargs):
        stream = real_open(path, *args, **kwargs)
        return FaultyOutput(stream, failure, replacement=replacement) if path == output else stream

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", replacing_open)
        assert main(arguments(database, report, output, format)) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("Error:")
    assert output.read_bytes() == b"preserve replacement evidence"
    assert database.read_bytes() == original


def test_export_reports_cleanup_failure_without_claiming_success(
    evidence, tmp_path, monkeypatch, capsys
):
    database, report = evidence
    original = database.read_bytes()
    output = tmp_path / "evidence.json"
    failure = OSError(errno.ENOSPC, "synthetic write fault")
    real_open, real_unlink = Path.open, Path.unlink

    def faulty_open(path, *args, **kwargs):
        stream = real_open(path, *args, **kwargs)
        return FaultyOutput(stream, failure) if path == output else stream

    def refused_cleanup(path, *args, **kwargs):
        if path == output:
            raise PermissionError("synthetic cleanup denied")
        return real_unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", faulty_open)
        patch.setattr(Path, "unlink", refused_cleanup)
        assert main(arguments(database, report, output, "json")) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "synthetic cleanup denied" in captured.err
    assert database.read_bytes() == original
    assert output.exists()
