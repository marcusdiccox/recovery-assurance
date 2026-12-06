"""Configured required datasets must not disappear just because they lack evidence."""

import json
import os
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest

from recovery_assurance.core import capture, run_drill
from recovery_assurance.storage import Store


@pytest.fixture
def monitoring(tmp_path):
    source = tmp_path / "synthetic"
    source.mkdir()
    (source / "record.txt").write_bytes(b"synthetic")
    template = run_drill(capture(source), source, Store(tmp_path / "seed.db"), sample=True)
    store = Store(tmp_path / "history #100% space.db")
    config = tmp_path / "private profiles.json"
    write_config(config, ["operations", "finance"])
    cwd = tmp_path / "other working directory"
    cwd.mkdir()
    return store, template, config, cwd


def write_config(path, labels):
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "datasets": {
                    label: {
                        "name": "Synthetic profile",
                        "manifest": "absent-baseline.json",
                        "backend": "restic",
                        "backup": "rest:https://synthetic-user:synthetic-password@example.invalid/repo",
                    }
                    for label in labels
                },
            }
        ),
        encoding="utf-8-sig",
    )


def add(store, template, label, *, status="passed", age=1, **fields):
    finished = datetime.now(UTC) - timedelta(hours=age)
    store.add(
        {
            **template,
            "id": f"saved-{label}",
            "dataset": label,
            "sample": False,
            "status": status,
            "integrity_ok": status == "passed",
            "rto_met": status == "passed",
            "started_at": (finished - timedelta(minutes=1)).isoformat(),
            "finished_at": finished.isoformat(),
            **fields,
        }
    )


def cli(database, config, cwd, *, hours="24", extras=()):
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "recovery_assurance",
            "check-many",
            "--config",
            str(config),
            "--max-age-hours",
            hours,
            "--db",
            str(database),
            *extras,
        ],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        timeout=15,
        check=False,
    )


def test_configured_probe_checks_every_profile_in_order_without_opening_its_resources(monitoring):
    store, template, config, cwd = monitoring
    add(store, template, "operations")
    add(store, template, "finance")
    add(store, template, "not-configured", status="failed", age=0.5)
    original = config.read_bytes()
    result = cli(store.path, config, cwd)
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert set(data) == {"schema_version", "healthy", "max_age_hours", "results"}
    assert data["schema_version"] == 1 and data["max_age_hours"] == 24
    assert data["healthy"] is True
    assert [item["dataset"] for item in data["results"]] == ["operations", "finance"]
    assert all(item["healthy"] and item["reasons"] == [] for item in data["results"])
    assert "synthetic-password" not in result.stdout
    assert "absent-baseline" not in result.stdout
    assert result.stderr == ""
    assert config.read_bytes() == original
    assert list(cwd.iterdir()) == []
    assert len(store.list()) == 3


@pytest.mark.parametrize("problem", ["missing", "sample-only", "failed", "error", "stale"])
def test_a_required_configured_profile_cannot_be_silently_omitted(monitoring, problem):
    store, template, config, cwd = monitoring
    add(store, template, "operations")
    if problem != "missing":
        add(
            store,
            template,
            "finance",
            status=problem if problem in ("failed", "error") else "passed",
            age=25 if problem == "stale" else 1,
            sample=problem == "sample-only",
        )
    result = cli(store.path, config, cwd)
    assert result.returncode == 1, result.stderr
    data = json.loads(result.stdout)
    assert data["healthy"] is False
    assert [item["dataset"] for item in data["results"]] == ["operations", "finance"]
    expected = {"missing": "no_evidence", "sample-only": "no_evidence", "stale": "stale"}.get(
        problem, f"latest_run_{problem}"
    )
    assert data["results"][1]["reasons"] == [expected]


def test_configured_labels_preserve_case_unicode_literals_and_valid_empty_label(monitoring):
    store, template, config, cwd = monitoring
    labels = ["Finance", "finance", "équipe", "finance' OR 1=1 --", ""]
    write_config(config, labels)
    for label in labels:
        add(store, template, label)
    result = cli(store.path, config, cwd)
    assert result.returncode == 0, result.stderr
    assert [item["dataset"] for item in json.loads(result.stdout)["results"]] == labels


@pytest.mark.parametrize(
    "problem", ["missing", "malformed", "duplicate", "empty", "timeout", "nul", "unicode"]
)
def test_invalid_required_configuration_fails_before_history_lookup(monitoring, problem):
    store, _, config, cwd = monitoring
    if problem == "missing":
        config.unlink()
    elif problem == "malformed":
        config.write_text("{", encoding="utf-8")
    elif problem == "duplicate":
        config.write_text('{"schema_version":1,"datasets":{},"datasets":{}}', encoding="utf-8")
    elif problem == "empty":
        write_config(config, [])
    elif problem == "nul":
        write_config(config, ["operations", "bad\x00label"])
    elif problem == "unicode":
        write_config(config, ["operations", "\ud800"])
    else:
        document = json.loads(config.read_text(encoding="utf-8-sig"))
        document["datasets"]["finance"]["timeout"] = 0
        config.write_text(json.dumps(document), encoding="utf-8")
    missing_history = cwd / "not-created" / "runs.db"
    result = cli(missing_history, config, cwd)
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr.startswith("Error:")
    assert "Database does not exist" not in result.stderr
    assert "synthetic-password" not in result.stderr
    assert "Traceback" not in result.stderr
    assert not missing_history.parent.exists()
    assert store.list() == []


@pytest.mark.parametrize("protected", [False, True])
def test_configured_probe_preserves_prepared_history_and_profile_files(monitoring, protected):
    store, template, config, cwd = monitoring
    add(store, template, "operations")
    add(store, template, "finance")
    with closing(sqlite3.connect(store.path)) as connection:
        assert connection.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
    originals = {path: path.read_bytes() for path in (store.path, config)}
    permissions = {path: stat.S_IMODE(path.stat().st_mode) for path in originals}
    contents = sorted(store.path.parent.iterdir())
    if protected:
        for path in originals:
            path.chmod(stat.S_IREAD)
    try:
        result = cli(store.path, config, cwd)
    finally:
        for path, mode in permissions.items():
            path.chmod(mode)
    assert result.returncode == 0, result.stderr
    assert all(path.read_bytes() == value for path, value in originals.items())
    assert sorted(store.path.parent.iterdir()) == contents
    assert list(cwd.iterdir()) == []


@pytest.mark.parametrize("problem", ["missing", "empty-file", "corrupt"])
def test_valid_config_does_not_create_or_repair_unusable_history(monitoring, problem):
    _, _, config, cwd = monitoring
    database = cwd / "history.db"
    if problem == "empty-file":
        database.touch()
    elif problem == "corrupt":
        database.write_bytes(b"not SQLite")
    original = database.read_bytes() if database.exists() else None
    result = cli(database, config, cwd)
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr.startswith("Error:")
    if original is None:
        assert not database.exists()
    else:
        assert database.read_bytes() == original


def test_configuration_and_explicit_dataset_selection_are_mutually_exclusive(monitoring):
    store, _, config, cwd = monitoring
    result = cli(store.path, config, cwd, extras=("--dataset", "operations"))
    assert result.returncode == 2
    assert result.stdout == ""
    assert "not allowed" in result.stderr


def test_configured_probe_retains_the_explicit_positive_age_policy(monitoring):
    store, template, config, cwd = monitoring
    add(store, template, "operations")
    add(store, template, "finance")
    result = cli(store.path, config, cwd, hours="nan")
    assert result.returncode == 2
    assert result.stdout == ""
    assert "finite and positive" in result.stderr
