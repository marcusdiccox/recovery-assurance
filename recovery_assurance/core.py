"""Capture baselines, restore into isolation, and produce measured evidence."""

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from .output import new_text_output
from .storage import Store


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _files(root: Path) -> list[Path]:
    root = Path(root)
    if _is_link(root):
        raise ValueError("Symbolic links and junctions are not supported")
    if not root.is_dir():
        raise ValueError("Expected an existing directory")
    files = []

    def fail(error):
        raise error

    for directory, dirs, names in os.walk(root, followlinks=False, onerror=fail):
        for name in dirs + names:
            path = Path(directory) / name
            if _is_link(path):
                raise ValueError("Symbolic links and junctions are not supported")
        for name in names:
            path = Path(directory) / name
            if not path.is_file():
                raise ValueError("Only regular files are supported")
            files.append(path)
    return sorted(files)


def _file_state(info) -> tuple:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _fingerprint(path: Path) -> dict:
    digest = hashlib.sha256()
    before = _file_state(path.stat())
    with path.open("rb") as stream:
        if _file_state(os.fstat(stream.fileno())) != before:
            raise ValueError("File changed during capture; use a stable snapshot")
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
        finished = _file_state(os.fstat(stream.fileno()))
    after = path.stat()
    if finished != before or _file_state(after) != before:
        raise ValueError("File changed during capture; use a stable snapshot")
    return {"size": after.st_size, "sha256": digest.hexdigest()}


def capture(source: Path) -> dict:
    """Record a nonempty directory without including absolute machine paths."""
    source = Path(source)
    files = {path.relative_to(source).as_posix(): _fingerprint(path) for path in _files(source)}
    manifest = {"schema_version": 1, "created_at": _now(), "files": files}
    _validate(manifest)
    return manifest


def _validate(manifest: dict) -> None:
    if (
        not isinstance(manifest, dict)
        or type(manifest.get("schema_version")) is not int
        or manifest["schema_version"] != 1
    ):
        raise ValueError("Unsupported manifest schema")
    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        raise ValueError("A baseline cannot be empty")
    for name, info in files.items():
        if (
            not isinstance(name, str)
            or not name
            or "\\" in name
            or ":" in name
            or PurePosixPath(name).is_absolute()
            or any(part in ("", ".", "..") for part in name.split("/"))
        ):
            raise ValueError("Manifest paths must be safe, relative POSIX paths")
        if (
            not isinstance(info, dict)
            or type(info.get("size")) is not int
            or info["size"] < 0
            or not isinstance(info.get("sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", info["sha256"])
        ):
            raise ValueError("Each manifest entry needs a size and SHA-256 digest")


def save_manifest(manifest: dict, path: Path) -> None:
    _validate(manifest)
    with new_text_output(path) as stream:
        json.dump(manifest, stream, indent=2, allow_nan=False)


def _unique_manifest_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate manifest key")
        result[key] = value
    return result


def load_manifest(path: Path) -> dict:
    limit = 32 * 1024 * 1024
    encoded = bytearray()
    with Path(path).open("rb", buffering=0) as stream:
        while len(encoded) <= limit:
            block = stream.read(limit + 1 - len(encoded))
            if not block:
                break
            encoded.extend(block)
    if len(encoded) > limit:
        raise ValueError("Manifest exceeds 32 MiB limit")
    try:
        manifest = json.loads(encoded.decode("utf-8-sig"), object_pairs_hook=_unique_manifest_keys)
    except RecursionError:
        raise ValueError("Manifest nesting exceeds supported depth") from None
    _validate(manifest)
    return manifest


def manifest_fingerprint(manifest: dict) -> str:
    """Hash the validated full baseline, independent of JSON presentation."""
    _validate(manifest)
    try:
        encoded = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")
    except RecursionError:
        raise ValueError("Manifest nesting exceeds supported depth") from None
    return hashlib.sha256(encoded).hexdigest()


def compare(manifest: dict, restored: Path) -> dict:
    _validate(manifest)
    restored = Path(restored)
    actual = {p.relative_to(restored).as_posix(): _fingerprint(p) for p in _files(restored)}
    expected = manifest["files"]
    common = set(expected) & set(actual)
    changed = sorted(
        name
        for name in common
        if any(expected[name][key] != actual[name][key] for key in ("size", "sha256"))
    )
    return {
        "matched": len(common) - len(changed),
        "changed": changed,
        "missing": sorted(set(expected) - set(actual)),
        "unexpected": sorted(set(actual) - set(expected)),
        "expected_files": len(expected),
        "restored_files": len(actual),
        "expected_bytes": sum(entry["size"] for entry in expected.values()),
    }


def _resolve_restic_snapshot(backup: Path | str, selector: str, timeout: float) -> str:
    """Resolve once, retaining only the immutable ID from restic's private metadata."""
    binary = shutil.which("restic")
    if binary is None:
        raise ValueError("restic is not installed or is not on PATH")
    result = subprocess.run(
        [binary, "--repo", str(backup), "snapshots", "--json", selector],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=timeout,
        check=True,
    )
    snapshots = json.loads(result.stdout)
    if not isinstance(snapshots, list) or len(snapshots) != 1 or not isinstance(snapshots[0], dict):
        raise ValueError("Snapshot selector must resolve to exactly one snapshot")
    resolved = snapshots[0].get("id")
    if (
        not isinstance(resolved, str)
        or not re.fullmatch(r"[0-9a-f]{64}", resolved)
        or (selector != "latest" and not resolved.startswith(selector.lower()))
    ):
        raise ValueError("Invalid resolved snapshot ID")
    return resolved


def _restore(backend: str, backup: Path | str, target: Path, snapshot: str, timeout: float) -> None:
    if backend == "directory":
        # Validate the entire tree before copying: never follow source links.
        backup = Path(backup)
        if target.resolve().is_relative_to(backup.resolve()):
            raise ValueError("Restore destination must be outside the backup snapshot")
        _files(backup)
        shutil.copytree(backup, target, dirs_exist_ok=True, symlinks=True)
    else:
        binary = shutil.which("restic")
        if binary is None:
            raise ValueError("restic is not installed or is not on PATH")
        # No shell. Credentials come from restic's environment, never the database.
        subprocess.run(
            [binary, "--repo", str(backup), "restore", snapshot, "--target", str(target)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=True,
        )


def validate_drill_options(
    *,
    name: str,
    rto_seconds: float,
    backend: str,
    snapshot: str,
    timeout: float,
    dataset: str | None = None,
) -> None:
    """Check execution settings without accessing a baseline, backup or history."""
    if dataset is not None and (not isinstance(dataset, str) or "\x00" in dataset):
        raise ValueError("Dataset must be a string without NUL characters")
    if dataset is not None:
        try:
            dataset.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError("Dataset must be valid UTF-8 text") from None
    if not math.isfinite(rto_seconds) or rto_seconds < 0:
        raise ValueError("Recovery-time objective must be finite and nonnegative")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Restore timeout must be finite and positive")
    if backend not in ("directory", "restic"):
        raise ValueError("Unknown restore backend")
    if not re.fullmatch(r"(?:latest|[a-fA-F0-9]{8,64})(?::/[^\r\n]*)?", snapshot):
        raise ValueError("Use a restic snapshot ID or latest, optionally with :/subfolder")
    if not name.strip() or len(name) > 100:
        raise ValueError("Drill name must contain 1–100 characters")


def run_drill(
    manifest: dict,
    backup: Path | str,
    store: Store,
    *,
    name: str = "Recovery drill",
    rto_seconds: float = 60,
    backend: str = "directory",
    snapshot: str = "latest",
    timeout: float = 600,
    sample: bool = False,
    dataset: str | None = None,
) -> dict:
    """RTO covers restore + integrity verification, excluding report persistence."""
    baseline_sha256 = manifest_fingerprint(manifest)
    validate_drill_options(
        name=name,
        rto_seconds=rto_seconds,
        backend=backend,
        snapshot=snapshot,
        timeout=timeout,
        dataset=dataset,
    )
    report = {
        "schema_version": 1,
        "id": uuid.uuid4().hex,
        "name": name.strip(),
        "dataset": dataset,
        "started_at": _now(),
        "backend": backend,
        "sample": sample,
        "baseline_created_at": manifest.get("created_at"),
        "baseline_sha256": baseline_sha256,
        "snapshot": snapshot.split(":", 1)[0] if backend == "restic" else None,
        "resolved_snapshot": None,
        "rto_seconds": rto_seconds,
        "status": "error",
        "integrity_ok": False,
        "rto_met": False,
        "restore_seconds": 0.0,
        "verify_seconds": 0.0,
        "comparison": None,
        "error": None,
    }
    started = time.perf_counter()
    try:
        with tempfile.TemporaryDirectory(prefix="recovery-drill-") as directory:
            target = Path(directory)
            restore_snapshot = snapshot
            restore_timeout = timeout
            if backend == "restic":
                selector, separator, subfolder = snapshot.partition(":")
                deadline = time.perf_counter() + timeout
                resolved = _resolve_restic_snapshot(backup, selector, timeout)
                report["resolved_snapshot"] = resolved
                restore_snapshot = resolved + (separator + subfolder if separator else "")
                restore_timeout = deadline - time.perf_counter()
                if restore_timeout <= 0:
                    raise subprocess.TimeoutExpired("restic", timeout)
            _restore(backend, backup, target, restore_snapshot, restore_timeout)
            report["restore_seconds"] = time.perf_counter() - started
            verify_start = time.perf_counter()
            report["comparison"] = compare(manifest, target)
            report["verify_seconds"] = time.perf_counter() - verify_start
            result = report["comparison"]
            report["integrity_ok"] = not any(
                result[key] for key in ("changed", "missing", "unexpected")
            )
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        # Do not persist stderr, credentials, source paths, or file contents.
        report["error"] = f"Restore or verification failed ({type(error).__name__}). See runbook."
    report["total_seconds"] = time.perf_counter() - started
    if report["error"] is None:
        report["rto_met"] = report["total_seconds"] <= rto_seconds
        report["status"] = "passed" if report["integrity_ok"] and report["rto_met"] else "failed"
    report["finished_at"] = _now()
    store.add(report)
    return report
