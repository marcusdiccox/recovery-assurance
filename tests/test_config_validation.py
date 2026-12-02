"""Preflight all profile settings without starting restores or creating history."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from recovery_assurance.cli import main
from recovery_assurance.config import load_dataset


@pytest.fixture
def configuration(tmp_path):
    path = tmp_path / "private profiles" / "datasets.json"
    path.parent.mkdir()
    profiles = {
        "operations": {"manifest": "absent-baseline.json", "backup": "absent-snapshot"},
        "finance": {
            "manifest": "other-baseline.json",
            "backend": "restic",
            "backup": "rest:https://private-user:synthetic-password@example.invalid/repository",
            "snapshot": "abcdef12:/documents",
        },
    }
    path.write_text(json.dumps({"schema_version": 1, "datasets": profiles}), encoding="utf-8")
    return path, profiles


def cli(config, cwd):
    return subprocess.run(
        [sys.executable, "-m", "recovery_assurance", "validate-config", str(config)],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        timeout=15,
        check=False,
    )


def test_preflight_all_profiles_without_backups_or_history(configuration, tmp_path):
    config, profiles = configuration
    cwd = tmp_path / "other working directory"
    cwd.mkdir()
    before = config.read_bytes()
    result = cli(config, cwd)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "schema_version": 1,
        "valid": True,
        "datasets": ["operations", "finance"],
    }
    assert result.stderr == ""
    assert "synthetic-password" not in result.stdout
    assert "example.invalid" not in result.stdout
    assert "absent-baseline" not in result.stdout
    assert config.read_bytes() == before
    assert list(cwd.iterdir()) == []
    assert list(config.parent.iterdir()) == [config]
    assert load_dataset(config, "finance")["backup"] == profiles["finance"]["backup"]


@pytest.mark.parametrize(
    "settings",
    [
        {"unknown_setting": True},
        {"backend": "unknown"},
        {"manifest": None},
        {"backup": ""},
        {"timeout": 0},
        {"timeout": True},
        {"rto_seconds": -1},
        {"rto_seconds": float("inf")},
        {"name": "n" * 101},
        {"snapshot": "not-a-snapshot"},
        {"snapshot": "latest:/one\ntwo"},
    ],
)
def test_preflight_rejects_invalid_later_profile_without_partial_json(
    configuration, tmp_path, settings
):
    config, profiles = configuration
    profiles["finance"].update(settings)
    config.write_text(json.dumps({"schema_version": 1, "datasets": profiles}), encoding="utf-8")
    before = config.read_bytes()
    result = cli(config, tmp_path)
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr.startswith("Error:")
    assert "Traceback" not in result.stderr
    assert "synthetic-password" not in result.stderr
    assert "example.invalid" not in result.stderr
    assert config.read_bytes() == before
    assert not (tmp_path / "data").exists()
    # A broken unused profile must still not invalidate a selected ordinary run.
    assert load_dataset(config, "operations")["backend"] == "directory"


@pytest.mark.parametrize(
    "document",
    [
        "{",
        '{"schema_version":1,"datasets":{},"datasets":{}}',
        '{"schema_version":true,"datasets":{}}',
        '{"schema_version":1,"datasets":[]}',
        '{"schema_version":1,"datasets":{}}',
        "[]",
        '{"schema_version":1,"datasets":{"finance":{"backup":"one","backup":"two"}}}',
    ],
)
def test_preflight_rejects_unusable_documents_without_initializing_history(tmp_path, document):
    config = tmp_path / "datasets.json"
    config.write_text(document, encoding="utf-8")
    before = config.read_bytes()
    result = cli(config, tmp_path)
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr.startswith("Error:")
    assert config.read_bytes() == before
    assert list(tmp_path.iterdir()) == [config]


def test_preflight_missing_configuration_does_not_create_directories(tmp_path):
    result = cli(tmp_path / "absent" / "datasets.json", tmp_path)
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr.startswith("Error:")
    assert list(tmp_path.iterdir()) == []


def test_preflight_preserves_bom_case_unicode_and_valid_zero_rto(configuration, tmp_path):
    config, profiles = configuration
    profiles = {
        "Finance": profiles["operations"],
        "finance": {**profiles["operations"], "rto_seconds": 0},
        "équipe": {**profiles["operations"], "timeout": 0.25},
    }
    config.write_text(json.dumps({"schema_version": 1, "datasets": profiles}), encoding="utf-8-sig")
    result = cli(config, tmp_path)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["datasets"] == ["Finance", "finance", "équipe"]


def test_preflight_rejects_oversized_configuration_before_json_parsing(tmp_path):
    config = tmp_path / "oversized.json"
    config.write_bytes(b" " * (1024 * 1024 + 1))
    result = cli(config, tmp_path)
    assert result.returncode == 2
    assert result.stdout == ""
    assert "1 MiB" in result.stderr


@pytest.mark.parametrize("label", ["", "bad\x00label"])
def test_profile_labels_follow_the_existing_execution_contract(configuration, tmp_path, label):
    config, profiles = configuration
    profiles = {label: {**profiles["operations"], "name": "Explicit display name"}}
    config.write_text(json.dumps({"schema_version": 1, "datasets": profiles}), encoding="utf-8")
    result = cli(config, tmp_path)
    assert result.returncode == (2 if "\x00" in label else 0)
    if result.returncode == 0:
        assert json.loads(result.stdout)["datasets"] == [label]
    else:
        assert result.stdout == ""
        assert result.stderr.startswith("Error:")


@pytest.mark.skipif(os.name != "nt", reason="Windows drive-relative path syntax")
def test_preflight_rejects_windows_drive_relative_paths(configuration, tmp_path):
    config, profiles = configuration
    profiles["operations"]["backup"] = "C:relative-snapshot"
    config.write_text(json.dumps({"schema_version": 1, "datasets": profiles}), encoding="utf-8")
    result = cli(config, tmp_path)
    assert result.returncode == 2
    assert result.stdout == ""
    assert "drive-relative" in result.stderr


@pytest.mark.parametrize("settings", [{"name": "n" * 101}, {"snapshot": "bad-selector"}])
def test_profile_loader_uses_execution_rules_for_name_and_snapshot(configuration, settings):
    config, profiles = configuration
    profiles["finance"].update(settings)
    config.write_text(json.dumps({"schema_version": 1, "datasets": profiles}), encoding="utf-8")
    with pytest.raises(ValueError):
        load_dataset(config, "finance")


def test_example_configuration_passes_without_provisioned_resources(tmp_path):
    example = Path(__file__).resolve().parents[1] / "examples" / "datasets.example.json"
    result = cli(example, tmp_path)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["datasets"] == ["documents-directory", "documents-restic"]
    assert list(tmp_path.iterdir()) == []


def test_preflight_rejects_deep_json_without_a_traceback(tmp_path):
    config = tmp_path / "deep.json"
    config.write_bytes(b"[" * 10000 + b"0" + b"]" * 10000)
    result = cli(config, tmp_path)
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr.startswith("Error:")
    assert "Traceback" not in result.stderr


def test_preflight_rejects_a_looping_config_symlink(tmp_path):
    config = tmp_path / "loop.json"
    try:
        config.symlink_to(config.name)
    except OSError:
        pytest.skip("Symlink creation is unavailable")
    result = cli(config, tmp_path)
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr.startswith("Error:")
    assert "Traceback" not in result.stderr
    assert config.is_symlink()


def test_preflight_enforces_size_limit_when_config_grows_before_open(
    configuration, monkeypatch, capsys
):
    config, _ = configuration
    real_open = Path.open
    grown = False

    def grow_then_open(path, *args, **kwargs):
        nonlocal grown
        if path == config and not grown:
            grown = True
            with real_open(path, "ab") as stream:
                stream.write(b" " * (1024 * 1024))
        return real_open(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", grow_then_open)
        code = main(["validate-config", str(config)])
    captured = capsys.readouterr()
    assert grown
    assert code == 2
    assert captured.out == ""
    assert "1 MiB" in captured.err


def test_preflight_accepts_valid_configuration_at_exact_byte_limit(configuration, tmp_path):
    config, _ = configuration
    document = config.read_bytes()
    config.write_bytes(document + b" " * (1024 * 1024 - len(document)))
    result = cli(config, tmp_path)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["valid"] is True
