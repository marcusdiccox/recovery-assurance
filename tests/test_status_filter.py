"""Outcome filtering must find older incidents without changing saved evidence."""

import json
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from recovery_assurance.core import capture, run_drill
from recovery_assurance.storage import HistoryCursorNotFound, Store
from recovery_assurance.web import create_app


@pytest.fixture
def history(tmp_path):
    source = tmp_path / "synthetic"
    source.mkdir()
    (source / "record.txt").write_bytes(b"synthetic fixture")
    manifest = capture(source)
    fixture_store = Store(tmp_path / "fixture.db")
    templates = {
        "passed": run_drill(manifest, source, fixture_store, rto_seconds=60),
        "failed": run_drill(manifest, source, fixture_store, rto_seconds=0),
        "error": run_drill(manifest, tmp_path / "absent", fixture_store),
    }
    assert all(report["status"] == outcome for outcome, report in templates.items())
    directory = tmp_path / "archivé #100% space"
    directory.mkdir()
    path = directory / "history.db"
    Store(path)

    def report(identifier, status, dataset, started="2026-01-01"):
        return {
            **templates[status],
            "id": identifier,
            "started_at": started,
            "dataset": dataset,
        }

    reports = [report(f"f{n:03d}", "failed", "finance") for n in range(205)]
    reports += [report(f"p{n:03d}", "passed", "finance", "2026-02-01") for n in range(210)]
    reports += [report(outcome, outcome, "single") for outcome in templates]
    reports += [
        report("other-failure", "failed", "operations", "2026-01-10"),
        report("finance-error", "error", "finance", "2026-01-15"),
        report("legacy", "failed", "legacy", "2026-01-20"),
        {**report("demo", "failed", "demo", "2026-01-25"), "sample": True},
        {**report("unknown", "passed", "finance"), "status": "other"},
        {**report("null", "passed", "finance"), "status": None},
        report("missing", "passed", "finance"),
    ]
    del reports[-1]["status"]
    del reports[-5]["dataset"]  # Unlabelled legacy evidence still has an outcome.
    del reports[-5]["sample"]
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA journal_mode=DELETE")
        with connection:
            connection.executemany(
                "INSERT INTO runs VALUES (?, ?, ?)",
                [(r["id"], r["started_at"], json.dumps(r)) for r in reports],
            )
    return path


def cli_list(path, *arguments):
    return subprocess.run(
        [sys.executable, "-m", "recovery_assurance", "list", "--db", str(path), *arguments],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def page(path, interface, **selection):
    if interface == "store":
        return Store(path, read_only=True).list(**selection)
    if interface == "cli":
        arguments = [value for key, value in selection.items() for value in (f"--{key}", value)]
        result = cli_list(path, *arguments)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)
    with TestClient(create_app(path)) as client:
        response = client.get("/api/runs", params=selection)
        assert response.status_code == 200, response.text
        return response.json()


@pytest.mark.parametrize("interface", ["store", "cli", "api"])
def test_outcome_and_dataset_filter_before_pagination_limit(history, interface):
    first = page(history, interface, dataset="finance", status="failed")
    assert [r["id"] for r in first] == [f"f{n:03d}" for n in range(204, 4, -1)]
    second = page(history, interface, dataset="finance", status="failed", before="f005")
    assert [r["id"] for r in second] == ["f004", "f003", "f002", "f001", "f000"]
    assert page(history, interface, dataset="finance", status="failed", before="f000") == []


@pytest.mark.parametrize("interface", ["cli", "api"])
@pytest.mark.parametrize("outcome", ["passed", "failed", "error"])
def test_each_outcome_returns_unchanged_saved_reports(history, interface, outcome):
    result = page(history, interface, dataset="single", status=outcome)
    assert [r["id"] for r in result] == [outcome]
    assert result == [Store(history, read_only=True).get(outcome)]


def test_selected_outcome_keeps_legacy_and_demo_rows_but_excludes_unknown_status(history):
    store = Store(history, read_only=True)
    failed = store.list(status="failed")
    assert [r["id"] for r in failed[:3]] == ["demo", "legacy", "other-failure"]
    for outcome in ("passed", "failed", "error"):
        assert {r["status"] for r in store.list(1000, status=outcome)} == {outcome}
    assert len(store.list(1000)) == 425


@pytest.mark.parametrize("interface", ["store", "cli", "api"])
def test_status_cursor_can_anchor_another_outcome_or_dataset(history, interface):
    result = page(history, interface, dataset="finance", status="error", before="legacy")
    assert [r["id"] for r in result] == ["finance-error"]
    assert page(history, interface, dataset="absent", status="error") == []


@pytest.mark.parametrize("outcome", ["", "FAILED", "failed' OR 1=1 --"])
def test_invalid_outcome_is_rejected_without_initializing_cli_history(tmp_path, outcome):
    missing = tmp_path / "uncreated" / "history.db"
    result = cli_list(missing, "--status", outcome)
    assert result.returncode == 2
    assert result.stdout == ""
    assert "Traceback" not in result.stderr
    assert not missing.parent.exists()
    with pytest.raises(ValueError, match="status"):
        Store(missing, read_only=True).list(status=outcome)


@pytest.mark.parametrize("outcome", ["", "FAILED", "failed' OR 1=1 --"])
def test_invalid_api_outcome_does_not_silently_return_combined_history(history, outcome):
    with TestClient(create_app(history)) as client:
        response = client.get("/api/runs", params={"status": outcome})
    assert response.status_code == 422


@pytest.mark.parametrize("protected", [False, True])
def test_outcome_filtered_cli_preserves_prepared_archive(history, protected):
    original = history.read_bytes()
    permissions = stat.S_IMODE(history.stat().st_mode)
    if protected:
        history.chmod(stat.S_IREAD)
    try:
        result = cli_list(
            history, "--status", "error", "--dataset", "finance", "--before", "legacy"
        )
        rejected = cli_list(history, "--status", "error", "--before", "unknown-id")
    finally:
        history.chmod(permissions)
    assert result.returncode == 0, result.stderr
    assert [r["id"] for r in json.loads(result.stdout)] == ["finance-error"]
    assert rejected.returncode == 2
    assert rejected.stdout == ""
    assert "History cursor run not found" in rejected.stderr
    assert history.read_bytes() == original
    assert list(history.parent.iterdir()) == [history]


def test_status_selection_does_not_mask_missing_cursor(history):
    with pytest.raises(HistoryCursorNotFound):
        Store(history, read_only=True).list(status="error", dataset="absent", before="unknown-id")


@pytest.mark.parametrize("interface", ["store", "cli", "api"])
def test_conflicting_stored_status_keys_do_not_return_another_outcome(history, interface):
    report = Store(history, read_only=True).get("passed")
    report.update(id="ambiguous", started_at="2026-03-01")
    encoded = '{"status":"failed",' + json.dumps(report)[1:]
    with closing(sqlite3.connect(history)) as connection:
        with connection:
            connection.execute(
                "INSERT INTO runs VALUES (?, ?, ?)",
                (report["id"], report["started_at"], encoded),
            )
    if interface == "store":
        with pytest.raises(ValueError, match="inconsistent.*status"):
            Store(history, read_only=True).list(status="failed", dataset="single")
    elif interface == "cli":
        result = cli_list(history, "--status", "failed", "--dataset", "single")
        assert result.returncode == 2
        assert result.stdout == ""
        assert "inconsistent" in result.stderr
        assert "Traceback" not in result.stderr
    else:
        with TestClient(create_app(history)) as client:
            response = client.get("/api/runs", params={"status": "failed", "dataset": "single"})
        assert response.status_code == 400
        assert "inconsistent" in response.json()["detail"]
