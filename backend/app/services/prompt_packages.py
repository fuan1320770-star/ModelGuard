from __future__ import annotations

import base64
import binascii
import contextlib
import hashlib
import io
import json
import mimetypes
import os
import re
import secrets
import shutil
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import Settings

PACKAGE_REF_PREFIX = "pkg/"
_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_WINDOWS_RESERVED = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{index}" for index in range(1, 10)),
    *(f"LPT{index}" for index in range(1, 10)),
}


class PromptPackageError(ValueError):
    """Raised when a skill package fails validation, integrity or storage checks."""


@dataclass(frozen=True)
class PackageFile:
    path: str
    data: bytes
    executable: bool = False


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_json_sha256(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return _sha256_bytes(encoded)


def packages_root(settings: Settings) -> Path:
    return settings.data_dir / "prompt_packages"


def package_ref_for(package_hash: str) -> str:
    return f"{PACKAGE_REF_PREFIX}{package_hash}"


def package_hash_from_ref(package_ref: str) -> str:
    if not isinstance(package_ref, str) or not package_ref.startswith(PACKAGE_REF_PREFIX):
        raise PromptPackageError(f"invalid package reference: {package_ref!r}")
    package_hash = package_ref[len(PACKAGE_REF_PREFIX) :]
    if not _HASH_RE.match(package_hash):
        raise PromptPackageError(f"invalid package reference: {package_ref!r}")
    return package_hash


def normalize_package_path(raw: Any, *, max_length: int) -> str:
    if not isinstance(raw, str) or not raw:
        raise PromptPackageError("package file path must be a non-empty string")
    path = raw
    if len(path) > max_length:
        raise PromptPackageError(f"package file path exceeds {max_length} characters: {raw!r}")
    if any(ord(char) < 32 or ord(char) == 127 for char in path):
        raise PromptPackageError(f"package file path contains control characters: {raw!r}")
    if "\\" in path:
        raise PromptPackageError(f"package file path must use '/' separators: {raw!r}")
    if path.startswith("/") or _DRIVE_RE.match(path):
        raise PromptPackageError(f"absolute package file paths are not allowed: {raw!r}")
    segments = path.split("/")
    for segment in segments:
        if segment in ("", ".", ".."):
            raise PromptPackageError(f"package file path contains an unsafe segment: {raw!r}")
        if segment != segment.strip():
            raise PromptPackageError(f"package file path segment has leading/trailing whitespace: {raw!r}")
        if ":" in segment:
            raise PromptPackageError(f"package file path contains ':': {raw!r}")
        stem = segment.split(".", 1)[0].upper()
        if stem in _WINDOWS_RESERVED:
            raise PromptPackageError(f"package file path uses a reserved device name: {raw!r}")
    return path


def _decode_file_bytes(item: dict[str, Any], path: str) -> bytes:
    content = item.get("content")
    encoded = item.get("content_base64")
    if (content is None) == (encoded is None):
        raise PromptPackageError(f"package file {path!r} must provide exactly one of content or content_base64")
    if content is not None:
        if not isinstance(content, str):
            raise PromptPackageError(f"package file {path!r} content must be a string")
        data = content.encode("utf-8")
    else:
        if not isinstance(encoded, str):
            raise PromptPackageError(f"package file {path!r} content_base64 must be a string")
        try:
            data = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise PromptPackageError(f"package file {path!r} has invalid base64 content") from exc
    declared_sha = item.get("sha256")
    if declared_sha and (not isinstance(declared_sha, str) or declared_sha.lower() != _sha256_bytes(data)):
        raise PromptPackageError(f"package file {path!r} sha256 does not match its content")
    return data


def normalize_package_files(items: list[dict[str, Any]], settings: Settings) -> list[PackageFile]:
    """Validate uploaded package entries: paths, entry kinds, count and size limits."""
    if not items:
        raise PromptPackageError("skill package must contain at least one file")
    if len(items) > settings.prompt_package_max_files:
        raise PromptPackageError(f"package contains more than {settings.prompt_package_max_files} files")
    files: list[PackageFile] = []
    seen: set[str] = set()
    total = 0
    for item in items:
        if not isinstance(item, dict):
            raise PromptPackageError("package files must be objects")
        raw_path = item.get("path")
        kind = str(item.get("kind") or "file")
        if kind != "file":
            raise PromptPackageError(
                f"unsupported package entry kind {kind!r} for {raw_path!r}: symlinks and special files are not allowed"
            )
        path = normalize_package_path(raw_path, max_length=settings.prompt_package_max_path_length)
        if path in seen:
            raise PromptPackageError(f"duplicate package file path: {path!r}")
        seen.add(path)
        data = _decode_file_bytes(item, path)
        if len(data) > settings.prompt_package_max_file_bytes:
            raise PromptPackageError(f"package file {path!r} exceeds {settings.prompt_package_max_file_bytes} bytes")
        total += len(data)
        if total > settings.prompt_package_max_total_bytes:
            raise PromptPackageError(f"package total size exceeds {settings.prompt_package_max_total_bytes} bytes")
        files.append(PackageFile(path=path, data=data, executable=bool(item.get("executable"))))
    files.sort(key=lambda entry: entry.path)
    return files


def build_manifest(files: list[PackageFile]) -> tuple[list[dict[str, Any]], str]:
    """Build the canonical, path-sorted manifest and the package hash derived from it."""
    manifest: list[dict[str, Any]] = []
    for file in sorted(files, key=lambda entry: entry.path):
        media_type = mimetypes.guess_type(file.path)[0] or "application/octet-stream"
        manifest.append(
            {
                "path": file.path,
                "size": len(file.data),
                "sha256": _sha256_bytes(file.data),
                "media_type": media_type,
                "executable": file.executable,
            }
        )
    return manifest, canonical_json_sha256(manifest)


def _is_ignored_zip_member(name: str) -> bool:
    parts = name.split("/")
    return parts[0] == "__MACOSX" or parts[-1] in {".DS_Store", "Thumbs.db"}


def _strip_common_zip_prefix(names: list[str]) -> list[str]:
    if not names or any("/" not in name for name in names):
        return names
    first = names[0].split("/", 1)[0]
    if not first or any(name.split("/", 1)[0] != first for name in names):
        return names
    return [name.split("/", 1)[1] for name in names]


def package_files_from_zip(data: bytes, settings: Settings) -> list[dict[str, Any]]:
    """Parse a ZIP upload into validated package file entries without writing to disk."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise PromptPackageError("uploaded file is not a valid ZIP archive") from exc

    entries: list[tuple[zipfile.ZipInfo, str]] = []
    total = 0
    with archive:
        for info in archive.infolist():
            if info.is_dir() or _is_ignored_zip_member(info.filename):
                continue
            if info.flag_bits & 0x1:
                raise PromptPackageError(f"encrypted ZIP member is not supported: {info.filename!r}")
            mode = (info.external_attr >> 16) & 0o170000
            if mode == 0o120000:
                raise PromptPackageError(f"symbolic links are not allowed in skill packages: {info.filename!r}")
            normalize_package_path(info.filename, max_length=settings.prompt_package_max_path_length)
            if len(entries) >= settings.prompt_package_max_files:
                raise PromptPackageError(f"package contains more than {settings.prompt_package_max_files} files")
            if info.file_size > settings.prompt_package_max_file_bytes:
                raise PromptPackageError(
                    f"package file {info.filename!r} exceeds {settings.prompt_package_max_file_bytes} bytes"
                )
            total += int(info.file_size)
            if total > settings.prompt_package_max_total_bytes:
                raise PromptPackageError(f"package total size exceeds {settings.prompt_package_max_total_bytes} bytes")
            entries.append((info, info.filename))
        if not entries:
            raise PromptPackageError("skill package must contain at least one file")

        stripped = _strip_common_zip_prefix([name for _, name in entries])
        files: list[dict[str, Any]] = []
        seen: set[str] = set()
        actual_total = 0
        for (info, _), member_name in zip(entries, stripped, strict=True):
            path = normalize_package_path(member_name, max_length=settings.prompt_package_max_path_length)
            if path in seen:
                raise PromptPackageError(f"duplicate package file path: {path!r}")
            seen.add(path)
            content = archive.read(info)
            if len(content) > settings.prompt_package_max_file_bytes:
                raise PromptPackageError(
                    f"package file {path!r} exceeds {settings.prompt_package_max_file_bytes} bytes"
                )
            actual_total += len(content)
            if actual_total > settings.prompt_package_max_total_bytes:
                raise PromptPackageError(f"package total size exceeds {settings.prompt_package_max_total_bytes} bytes")
            files.append(
                {
                    "path": path,
                    "content_base64": base64.b64encode(content).decode("ascii"),
                    "size": len(content),
                    "sha256": _sha256_bytes(content),
                    "kind": "file",
                    "executable": bool((info.external_attr >> 16) & 0o111),
                }
            )
    files.sort(key=lambda item: item["path"])
    return files


def _package_dir(settings: Settings, package_ref: str) -> Path:
    package_hash = package_hash_from_ref(package_ref)
    return packages_root(settings) / "pkg" / package_hash


def _verify_package_dir(directory: Path, manifest: list[dict[str, Any]]) -> list[str]:
    problems: list[str] = []
    if directory.is_symlink() or not directory.is_dir():
        return [f"package directory is missing or not a directory: {directory.name}"]
    expected = {entry["path"]: entry for entry in manifest}
    found: set[str] = set()
    root = directory.resolve()
    for current_root, dirnames, filenames in os.walk(directory, followlinks=False):
        current = Path(current_root)
        for name in dirnames:
            candidate = current / name
            if candidate.is_symlink():
                problems.append(f"unexpected symlink in package: {candidate.relative_to(directory).as_posix()}")
        for name in filenames:
            candidate = current / name
            relative = candidate.relative_to(directory).as_posix()
            if candidate.is_symlink():
                problems.append(f"unexpected symlink in package: {relative}")
                continue
            try:
                candidate.resolve().relative_to(root)
            except ValueError:
                problems.append(f"package file escapes package root: {relative}")
                continue
            found.add(relative)
    if found - set(expected):
        extras = ", ".join(sorted(found - set(expected))[:5])
        problems.append(f"package contains unexpected files: {extras}")
    for path, entry in expected.items():
        candidate = directory / path
        if path not in found:
            problems.append(f"package file missing: {path}")
            continue
        if candidate.is_symlink():
            problems.append(f"package file is a symlink: {path}")
            continue
        data = candidate.read_bytes()
        if len(data) != entry["size"]:
            problems.append(f"package file size mismatch: {path}")
        elif _sha256_bytes(data) != entry["sha256"]:
            problems.append(f"package file hash mismatch: {path}")
    return problems


def _make_readonly(directory: Path) -> None:
    for current_root, dirnames, filenames in os.walk(directory, topdown=False):
        current = Path(current_root)
        for name in filenames:
            with contextlib.suppress(OSError):
                os.chmod(current / name, 0o444)
        for name in dirnames:
            with contextlib.suppress(OSError):
                os.chmod(current / name, 0o555)
    with contextlib.suppress(OSError):
        os.chmod(directory, 0o555)


def _make_writable_tree(directory: Path) -> None:
    for current_root, _dirnames, filenames in os.walk(directory, topdown=True):
        current = Path(current_root)
        for name in filenames:
            with contextlib.suppress(OSError):
                os.chmod(current / name, 0o644)
        with contextlib.suppress(OSError):
            os.chmod(current, 0o755)


def store_package(
    settings: Settings, files: list[PackageFile], manifest: list[dict[str, Any]], package_hash: str
) -> str:
    """Persist an immutable, content-addressed package and return its package_ref."""
    package_ref = package_ref_for(package_hash)
    pkg_root = packages_root(settings) / "pkg"
    pkg_root.mkdir(parents=True, exist_ok=True)
    final_dir = pkg_root / package_hash
    if final_dir.exists():
        problems = _verify_package_dir(final_dir, manifest)
        if not problems:
            return package_ref
        raise PromptPackageError(f"stored package {package_hash} failed integrity verification: {problems[0]}")

    tmp_dir = pkg_root / f".tmp-{package_hash[:12]}-{secrets.token_hex(6)}"
    tmp_dir.mkdir(parents=True)
    try:
        base = tmp_dir.resolve()
        for file in files:
            target = (tmp_dir / file.path).resolve()
            target.relative_to(base)
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists() and target.is_symlink():
                raise PromptPackageError(f"refusing to write through a symlink: {file.path}")
            with open(target, "xb") as handle:
                handle.write(file.data)
        try:
            os.replace(tmp_dir, final_dir)
        except OSError as exc:
            if not final_dir.exists():
                raise
            problems = _verify_package_dir(final_dir, manifest)
            if problems:
                raise PromptPackageError(
                    f"stored package {package_hash} failed integrity verification: {problems[0]}"
                ) from exc
            return package_ref
        _make_readonly(final_dir)
        return package_ref
    finally:
        if tmp_dir.exists():
            _make_writable_tree(tmp_dir)
            shutil.rmtree(tmp_dir, ignore_errors=True)


def read_package(
    settings: Settings, package_ref: str, manifest: list[dict[str, Any]], *, verify: bool = True
) -> dict[str, bytes]:
    """Read a stored package back, refusing tampered or escaping files."""
    directory = _package_dir(settings, package_ref)
    if verify:
        problems = _verify_package_dir(directory, manifest)
        if problems:
            raise PromptPackageError(f"stored package failed integrity verification: {problems[0]}")
    result: dict[str, bytes] = {}
    root = directory.resolve()
    for entry in manifest:
        path = normalize_package_path(entry["path"], max_length=settings.prompt_package_max_path_length)
        candidate = directory / path
        if candidate.is_symlink():
            raise PromptPackageError(f"package file is a symlink: {path}")
        try:
            candidate.resolve().relative_to(root)
        except ValueError as exc:
            raise PromptPackageError(f"package file escapes package root: {path}") from exc
        if not candidate.is_file():
            raise PromptPackageError(f"package file missing: {path}")
        result[path] = candidate.read_bytes()
    return result


def export_package(settings: Settings, package_ref: str, manifest: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return every file of a stored package for download/export."""
    data_by_path = read_package(settings, package_ref, manifest)
    files: list[dict[str, Any]] = []
    for entry in manifest:
        data = data_by_path[entry["path"]]
        try:
            text: str | None = data.decode("utf-8")
        except UnicodeDecodeError:
            text = None
        files.append(
            {
                "path": entry["path"],
                "size": len(data),
                "sha256": entry["sha256"],
                "media_type": entry.get("media_type", "application/octet-stream"),
                "executable": bool(entry.get("executable")),
                "content_base64": base64.b64encode(data).decode("ascii"),
                "text": text,
            }
        )
    return files


def collect_orphan_packages(
    db: Session,
    settings: Settings,
    *,
    referenced_refs: set[str] | None = None,
    min_age_seconds: int | None = None,
) -> list[str]:
    """Delete stored packages no prompt version references, honouring a minimum age.

    Packages referenced by any version (including archived assets) are never removed.
    """
    if referenced_refs is None:
        from ..models import PromptVersion

        referenced_refs = {
            ref
            for ref in db.scalars(select(PromptVersion.package_ref).where(PromptVersion.package_ref.is_not(None)))
            if ref
        }
    if min_age_seconds is None:
        min_age_seconds = settings.prompt_package_orphan_min_age_seconds
    pkg_root = packages_root(settings) / "pkg"
    if not pkg_root.is_dir():
        return []
    now = time.time()
    removed: list[str] = []
    for candidate in sorted(pkg_root.iterdir()):
        if not candidate.is_dir() or candidate.is_symlink():
            continue
        name = candidate.name
        if not _HASH_RE.match(name):
            continue
        ref = package_ref_for(name)
        if ref in referenced_refs:
            continue
        try:
            age = now - candidate.stat().st_mtime
        except OSError:
            continue
        if age < min_age_seconds:
            continue
        _make_writable_tree(candidate)
        shutil.rmtree(candidate, ignore_errors=True)
        if not candidate.exists():
            removed.append(ref)
    return removed
