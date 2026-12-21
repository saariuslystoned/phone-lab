"""Tier 2 driver staging: 16 KiB ELF alignment, Zip-Slip-safe APK/.so scan, APK verify, run-as stage, maps check."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import stat
import struct
import sys
import tempfile
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, Sequence

from .adb import Adb, AdbError
from .evidence import (
    CLAIM_LIBRARY_LOADED,
    DEFAULT_MAX_AGE_S,
    VALID_CLAIMS,
    evaluate_evidence,
    is_fallback_library_path,
)
from .trails import PACKAGE_RE

PT_LOAD = 1
ELF_MAGIC = b"\x7fELF"
DEFAULT_MIN_ALIGN = 16384
_SAFE_REMOTE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_VENDOR_VULKAN_RE = re.compile(r"/vendor/lib(?:64)?/hw/vulkan\.[^/\s]+\.so")


class StagingError(Exception):
    """Driver staging or verification failure. Messages never include raw serials."""

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


def _validate_package(package: str) -> str:
    if not isinstance(package, str) or not PACKAGE_RE.fullmatch(package):
        raise StagingError(f"invalid package name: {package!r}")
    return package


def _validate_remote_name(name: str) -> str:
    if (
        not name
        or name in (".", "..")
        or "\x00" in name
        or "/" in name
        or "\\" in name
        or not _SAFE_REMOTE_NAME_RE.fullmatch(name)
    ):
        raise StagingError(f"unsafe remote_name: {name!r}")
    return name


def check_elf_alignment_bytes(
    data: bytes,
    *,
    min_align: int = DEFAULT_MIN_ALIGN,
    name: str = "<bytes>",
) -> dict[str, Any]:
    """Pure-Python ELF32/ELF64 `PT_LOAD` `p_align` verifier."""
    if min_align <= 0:
        raise StagingError(f"min_align must be positive, got {min_align}")
    if len(data) < 52 or data[:4] != ELF_MAGIC:
        raise StagingError(f"{name}: not a valid ELF binary")

    ei_class = data[4]
    ei_data = data[5]
    if ei_class not in (1, 2):
        raise StagingError(f"{name}: unsupported ELF class {ei_class}")
    if ei_data not in (1, 2):
        raise StagingError(f"{name}: unsupported ELF endianness {ei_data}")
    endian = "<" if ei_data == 1 else ">"

    if ei_class == 1:
        if len(data) < 52:
            raise StagingError(f"{name}: truncated ELF32 header")
        (e_phoff,) = struct.unpack_from(f"{endian}I", data, 28)
        e_phentsize, e_phnum = struct.unpack_from(f"{endian}HH", data, 42)
        min_phdr_size = 32
    else:
        if len(data) < 64:
            raise StagingError(f"{name}: truncated ELF64 header")
        (e_phoff,) = struct.unpack_from(f"{endian}Q", data, 32)
        e_phentsize, e_phnum = struct.unpack_from(f"{endian}HH", data, 54)
        min_phdr_size = 56

    if e_phnum == 0:
        raise StagingError(f"{name}: ELF has no program headers")
    if e_phentsize < min_phdr_size:
        raise StagingError(f"{name}: invalid program header size {e_phentsize}")

    alignments: list[int] = []
    for idx in range(e_phnum):
        off = e_phoff + idx * e_phentsize
        if off + e_phentsize > len(data):
            raise StagingError(f"{name}: truncated program header {idx}")
        (p_type,) = struct.unpack_from(f"{endian}I", data, off)
        if p_type != PT_LOAD:
            continue
        if ei_class == 1:
            (p_align,) = struct.unpack_from(f"{endian}I", data, off + 28)
        else:
            (p_align,) = struct.unpack_from(f"{endian}Q", data, off + 48)
        alignments.append(int(p_align))

    aligned = bool(alignments) and all(a >= min_align for a in alignments)
    return {
        "path": name,
        "is_elf": True,
        "elf_class": 64 if ei_class == 2 else 32,
        "endian": "little" if ei_data == 1 else "big",
        "min_align": min_align,
        "pt_load_alignments": alignments,
        "min_pt_load_align": min(alignments) if alignments else 0,
        "aligned": aligned,
    }


def check_elf_alignment(path: str | Path, min_align: int = DEFAULT_MIN_ALIGN) -> dict[str, Any]:
    """Verify every `PT_LOAD` segment in an ELF32/ELF64 file has `p_align >= min_align`."""
    p = Path(path)
    if not p.is_file():
        raise StagingError(f"ELF file not found: {p}")
    return check_elf_alignment_bytes(p.read_bytes(), min_align=min_align, name=str(p))


def _validate_zip_entry(info: zipfile.ZipInfo) -> None:
    name = info.filename
    if "\x00" in name:
        raise StagingError(f"zip-slip rejected: NUL byte in archive entry {name!r}")
    if "\\" in name:
        raise StagingError(f"zip-slip rejected: backslash in archive entry {name!r}")
    if name.startswith("/") or (len(name) >= 2 and name[1] == ":"):
        raise StagingError(f"zip-slip rejected: absolute path in archive entry {name!r}")
    parts = PurePosixPath(name).parts
    if ".." in parts:
        raise StagingError(f"zip-slip rejected: parent traversal in archive entry {name!r}")
    mode = (info.external_attr >> 16) & 0o170000
    if stat.S_ISLNK(mode):
        raise StagingError(f"zip-slip rejected: symlink in archive entry {name!r}")


def scan_archive_elf_alignment(archive_path: str | Path, min_align: int = DEFAULT_MIN_ALIGN) -> dict[str, Any]:
    """Zip-Slip-safe scan of `.so` members inside `.apk` or `.adpkg.zip` for `PT_LOAD` alignment."""
    p = Path(archive_path)
    if not p.is_file():
        raise StagingError(f"archive not found: {p}")
    try:
        with zipfile.ZipFile(p, "r") as zf:
            infos = zf.infolist()
            for info in infos:
                _validate_zip_entry(info)

            libraries: list[dict[str, Any]] = []
            for info in infos:
                if info.is_dir() or not info.filename.endswith(".so"):
                    continue
                raw = zf.read(info)
                libraries.append(check_elf_alignment_bytes(raw, min_align=min_align, name=info.filename))
    except zipfile.BadZipFile as exc:
        raise StagingError(f"invalid zip/apk archive {p}: {exc}") from None

    unaligned = [lib for lib in libraries if not lib["aligned"]]
    return {
        "path": str(p),
        "min_align": min_align,
        "so_count": len(libraries),
        "aligned": len(unaligned) == 0,
        "unaligned": unaligned,
        "libraries": libraries,
    }


def _adb_push(adb: Any, local_path: Path, remote_path: str, timeout: float = 60.0) -> None:
    if hasattr(adb, "push") and callable(adb.push):
        adb.push(str(local_path), remote_path)
        return
    res = adb._run(adb._prefix() + ["push", str(local_path), remote_path], timeout)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()[:200]
        raise StagingError(adb.redact(f"adb push failed: {detail}"))


def _expected_digest(value: str | None) -> str | None:
    if value is None:
        return None
    if not re.fullmatch(r"[0-9a-fA-F]{64}", value):
        raise StagingError("expected SHA-256 must be 64 hex characters", code="INVALID_SHA256")
    return value.lower()


def _parse_sha256_output(output: str) -> str:
    lines = output.strip().splitlines()
    if len(lines) == 1:
        digest = lines[0].split()[0]
        if re.fullmatch(r"[0-9a-fA-F]{64}", digest):
            return digest.lower()
    raise StagingError("could not parse sha256sum output")


def _check_digest(actual: str, expected: str, path: str | Path) -> None:
    if actual != expected:
        raise StagingError(
            f"sha256 mismatch at {path}: expected {expected}, got {actual}", code="SHA256_MISMATCH",
        )


def verify_installed_apk(
    adb: Adb,
    package: str,
    *,
    expected_sha256: str | None = None,
) -> dict[str, Any]:
    """Verify an installed package's APK path(s) via `pm path` and remote `sha256sum`."""
    pkg = _validate_package(package)
    try:
        pm_out = adb.shell("pm", "path", pkg, timeout=15.0)
    except AdbError as exc:
        raise StagingError(adb.redact(str(exc))) from None

    paths: list[str] = []
    for line in pm_out.splitlines():
        line = line.strip()
        if line.startswith("package:"):
            p = line[len("package:"):].strip()
            if p:
                paths.append(p)
    if not paths:
        raise StagingError(f"package {pkg!r} is not installed")

    hashes: dict[str, str] = {}
    for apk_path in paths:
        try:
            sha_out = adb.shell("sha256sum", shlex.quote(apk_path), timeout=30.0)
        except AdbError as exc:
            raise StagingError(adb.redact(str(exc))) from None
        hashes[apk_path] = _parse_sha256_output(sha_out)

    primary_path = next((p for p in paths if p.endswith("base.apk")), paths[0])
    primary_sha = hashes[primary_path]
    expected_norm = expected_sha256.strip().lower() if expected_sha256 else None
    matches = True if expected_norm is None else (primary_sha == expected_norm)
    return {
        "ok": matches,
        "matches": matches,
        "package": pkg,
        "primary_path": primary_path,
        "paths": paths,
        "sha256": primary_sha,
        "expected_sha256": expected_norm,
        "hashes": hashes,
    }


def _classify_run_as_error(text: str, package: str) -> StagingError | None:
    low = text.lower()
    if "not debuggable" in low:
        return StagingError(
            f"PACKAGE_NOT_DEBUGGABLE: package {package!r} is not debuggable for `run-as`",
            code="PACKAGE_NOT_DEBUGGABLE",
        )
    if "permission denied" in low or "eacces" in low or "operation not permitted" in low:
        return StagingError(
            f"EACCES: permission denied staging into {package!r}: {text.strip()[:160]}",
            code="EACCES",
        )
    return None


def stage_driver(
    adb: Adb,
    local_path: str | Path,
    *,
    dest: str = "download",
    package: str | None = None,
    remote_name: str | None = None,
    check_16k: bool = True,
    verify_sha256: bool = True,
    expected_sha256: str | None = None,
) -> dict[str, Any]:
    """Stage a `.so`, `.apk`, or `.adpkg.zip` driver with 16 KiB ELF check, SHA-256 verify, and `/data/local/tmp/` cleanup."""
    expected = _expected_digest(expected_sha256)
    if expected and not verify_sha256:
        raise StagingError("a pinned digest cannot be combined with --no-verify-sha256")
    local = Path(local_path)
    if not local.is_file():
        raise StagingError(f"local artifact not found: {local}")

    raw_bytes = local.read_bytes()
    local_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    if expected:
        _check_digest(local_sha256, expected, local)
    rname = _validate_remote_name(remote_name or local.name)

    def push(target: str) -> None:
        if not expected:
            _adb_push(adb, local, target)
            return
        # Push the exact bytes checked above, even if the source path is replaced.
        with tempfile.NamedTemporaryFile() as snapshot:
            snapshot.write(raw_bytes)
            snapshot.flush()
            _adb_push(adb, Path(snapshot.name), target)

    elf_report: dict[str, Any] | None = None
    if check_16k:
        suffix = local.suffix.lower()
        if suffix in (".apk", ".zip") or local.name.lower().endswith(".adpkg.zip"):
            elf_report = scan_archive_elf_alignment(local)
            if not elf_report["aligned"]:
                bad = ", ".join(
                    f"{lib['path']} (min p_align={lib['min_pt_load_align']})"
                    for lib in elf_report["unaligned"]
                )
                raise StagingError(f"16 KiB ELF alignment check failed: {bad}", code="ELF_ALIGNMENT_FAILED")
        elif suffix == ".so" or raw_bytes[:4] == ELF_MAGIC:
            elf_report = check_elf_alignment_bytes(raw_bytes, name=str(local))
            if not elf_report["aligned"]:
                raise StagingError(
                    f"16 KiB ELF alignment check failed for {local.name}: min p_align={elf_report['min_pt_load_align']}",
                    code="ELF_ALIGNMENT_FAILED",
                )

    dest_norm = dest.strip().lower()
    if dest_norm in ("download", "sdcard"):
        remote_target = f"/sdcard/Download/{rname}"
        try:
            push(remote_target)
            remote_sha256 = None
            if verify_sha256:
                sha_out = adb.shell("sha256sum", shlex.quote(remote_target), timeout=30.0)
                remote_sha256 = _parse_sha256_output(sha_out)
                _check_digest(remote_sha256, expected or local_sha256, remote_target)
        except AdbError as exc:
            err = _classify_run_as_error(str(exc), package or "")
            if err is not None:
                raise err from None
            raise StagingError(adb.redact(str(exc))) from None

        return {
            "ok": True,
            "dest": "download",
            "expected_sha256": expected,
            "package": package,
            "remote_path": remote_target,
            "sha256": local_sha256,
            "remote_sha256": remote_sha256,
            "verified_sha256": bool(verify_sha256),
            "checked_16k": bool(check_16k),
            "elf_report": elf_report,
        }

    if dest_norm in ("run-as", "app", "container"):
        if not package:
            raise StagingError("dest='run-as' requires package")
        pkg = _validate_package(package)
        tmp_remote = f"/data/local/tmp/phonelab_stage_{os.getpid()}_{rname}"
        app_rel = f"files/{rname}"
        remote_target = f"/data/data/{pkg}/{app_rel}"
        try:
            push(tmp_remote)
            try:
                cp_out = adb.shell(
                    "run-as", pkg, "sh", "-c",
                    shlex.quote(f"mkdir -p files && cat > {shlex.quote(app_rel)}"),
                    "<", shlex.quote(tmp_remote),
                    timeout=30.0,
                )
            except AdbError as exc:
                classified = _classify_run_as_error(str(exc), pkg)
                if classified is not None:
                    raise classified from None
                raise StagingError(adb.redact(str(exc))) from None

            classified = _classify_run_as_error(cp_out, pkg)
            if classified is not None:
                raise classified

            remote_sha256 = None
            if verify_sha256:
                try:
                    sha_out = adb.shell("run-as", pkg, "sha256sum", app_rel, timeout=30.0)
                except AdbError as exc:
                    classified = _classify_run_as_error(str(exc), pkg)
                    if classified is not None:
                        raise classified from None
                    raise StagingError(adb.redact(str(exc))) from None
                classified = _classify_run_as_error(sha_out, pkg)
                if classified is not None:
                    raise classified
                remote_sha256 = _parse_sha256_output(sha_out)
                _check_digest(remote_sha256, expected or local_sha256, remote_target)
        finally:
            try:
                adb.shell("rm", "-f", tmp_remote, timeout=5.0)
            except Exception:
                pass

        return {
            "ok": True,
            "dest": "run-as",
            "expected_sha256": expected,
            "package": pkg,
            "remote_path": remote_target,
            "sha256": local_sha256,
            "remote_sha256": remote_sha256,
            "verified_sha256": bool(verify_sha256),
            "checked_16k": bool(check_16k),
            "elf_report": elf_report,
        }

    raise StagingError(f"unsupported dest {dest!r}; expected 'download' or 'run-as'")


def pull_file(adb: Adb, remote_path: str, local_path: str | Path) -> dict[str, Any]:
    """Pull one file, publishing the host copy only after a successful transfer."""
    if not remote_path.startswith("/") or "\x00" in remote_path:
        raise StagingError("pull requires an absolute remote file path")
    local = Path(local_path)
    adb.shell("test", "-f", shlex.quote(remote_path))
    with tempfile.TemporaryDirectory(dir=local.parent) as tmp:
        copy = Path(tmp) / "download"
        result = adb._run(adb._prefix() + ["pull", remote_path, str(copy.absolute())], timeout=120)
        if result.returncode or copy.is_symlink() or not copy.is_file():
            raise StagingError(f"adb pull failed for {remote_path}")
        with copy.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        size = copy.stat().st_size
        copy.replace(local)
    return {"ok": True, "action": "pull", "remote_path": remote_path, "local_path": str(local),
            "bytes": size, "sha256": digest}


def rm_staged(adb: Adb, remote_path: str, *, expected_sha256: str | None = None) -> dict[str, Any]:
    """Remove only a single, literal, regular Download file, optionally checked by digest."""
    prefix = "/sdcard/Download/"
    if not remote_path.startswith(prefix) or ".." in remote_path:
        raise StagingError("expected /sdcard/Download/<single-filename>")
    _validate_remote_name(remote_path[len(prefix):])
    expected = _expected_digest(expected_sha256)
    adb.shell("test", "!", "-L", prefix.rstrip("/"), "&&", "test", "!", "-L", remote_path,
              "&&", "test", "-f", remote_path)
    if expected:
        digest = _parse_sha256_output(adb.shell("sha256sum", remote_path, timeout=30))
        _check_digest(digest, expected, remote_path)
    adb.shell("rm", remote_path)
    return {"ok": True, "action": "rm-staged", "remote_path": remote_path, "sha256": expected}


def _resolve_pid(adb: Adb, package: str) -> int:
    try:
        out = adb.shell("pidof", package, timeout=10.0).strip()
    except AdbError:
        out = ""
    for tok in out.split():
        if tok.isdigit():
            return int(tok)

    try:
        ps_out = adb.shell("ps", "-A", timeout=10.0)
    except AdbError as exc:
        raise StagingError(adb.redact(str(exc))) from None

    for line in ps_out.splitlines():
        parts = line.split()
        if parts and parts[-1] == package:
            for tok in parts[1:]:
                if tok.isdigit():
                    return int(tok)
    raise StagingError(f"process for {package!r} is not running", code="PROCESS_NOT_RUNNING")


def _maps_denied(text: str) -> bool:
    low = text.lower()
    return any(
        marker in low
        for marker in (
            "not debuggable",
            "permission denied",
            "eacces",
            "operation not permitted",
            "unknown package",
            "su: not found",
            "inaccessible",
        )
    )


def _is_fallback_library(path: str) -> bool:
    return is_fallback_library_path(path)


def _extract_mapped_paths(maps_text: str) -> list[str]:
    seen_paths: list[str] = []
    seen_set: set[str] = set()
    for line in maps_text.splitlines():
        parts = line.split(None, 5)
        if len(parts) < 6:
            continue
        mapped = parts[5].strip()
        if not mapped or mapped.startswith("["):
            continue
        if mapped not in seen_set:
            seen_set.add(mapped)
            seen_paths.append(mapped)
    return seen_paths


def check_maps(
    adb: Adb,
    package: str,
    lib_pattern: str,
    *,
    pid: int | None = None,
    evidence_mode: bool = False,
    claim: str = CLAIM_LIBRARY_LOADED,
    best_effort: bool = False,
    observations: Sequence[Mapping[str, Any]] | None = None,
    expected_pid: int | None = None,
    launch_id: str | None = None,
    expected_launch_id: str | None = None,
    observed_at_epoch: float | None = None,
    now_epoch: float | None = None,
    max_age_s: float = DEFAULT_MAX_AGE_S,
) -> dict[str, Any]:
    """Read `/proc/<pid>/maps`, verify `lib_pattern`, and flag fallback libs.

    Legacy mode (`evidence_mode=False`) preserves the existing `run-as -> shell -> su`
    chain and return shape. Non-root evidence mode (`evidence_mode=True`) NEVER
    escalates privileges via `su` and reports `claim`, `verdict`, and
    `evidence_tier` separately.
    """
    pkg = _validate_package(package)
    if not lib_pattern:
        raise StagingError("lib_pattern must be non-empty")
    try:
        pat_re = re.compile(lib_pattern)
    except re.error:
        pat_re = re.compile(re.escape(lib_pattern))

    if evidence_mode and observations is not None:
        return evaluate_evidence(
            package=pkg,
            lib_pattern=lib_pattern,
            claim=claim,
            pid=pid,
            expected_pid=expected_pid,
            launch_id=launch_id,
            expected_launch_id=expected_launch_id,
            access_method="external",
            observations=observations,
            now_epoch=now_epoch,
            max_age_s=max_age_s,
            best_effort=best_effort,
        )

    if evidence_mode:
        try:
            resolved_pid = pid if pid is not None else _resolve_pid(adb, pkg)
        except StagingError as exc:
            return evaluate_evidence(
                package=pkg,
                lib_pattern=lib_pattern,
                claim=claim,
                pid=None,
                expected_pid=expected_pid,
                launch_id=launch_id,
                expected_launch_id=expected_launch_id,
                access_method=None,
                denied=True,
                denial_reason=str(exc),
                observed_at_epoch=observed_at_epoch,
                now_epoch=now_epoch,
                max_age_s=max_age_s,
                best_effort=best_effort,
            )
        if isinstance(resolved_pid, bool) or not isinstance(resolved_pid, int) or resolved_pid <= 0:
            raise StagingError(f"invalid pid: {resolved_pid!r}")

        maps_path = f"/proc/{resolved_pid}/maps"
        # Non-root evidence mode NEVER attempts `su` privilege escalation.
        non_root_attempts: list[tuple[str, tuple[str, ...]]] = [
            ("run-as", ("run-as", pkg, "cat", maps_path)),
            ("shell", ("cat", maps_path)),
        ]
        maps_text: str | None = None
        access_method: str | None = None
        for method, cmd in non_root_attempts:
            try:
                out = adb.shell(*cmd, timeout=15.0)
            except AdbError:
                continue
            if out and not _maps_denied(out):
                maps_text = out
                access_method = method
                break

        if maps_text is None or access_method is None:
            return evaluate_evidence(
                package=pkg,
                lib_pattern=lib_pattern,
                claim=claim,
                pid=resolved_pid,
                expected_pid=expected_pid,
                launch_id=launch_id,
                expected_launch_id=expected_launch_id,
                access_method=None,
                denied=True,
                denial_reason=(
                    f"non-root access denied for {maps_path} ({pkg}) via run-as/shell; "
                    "privilege escalation is disabled"
                ),
                observed_at_epoch=observed_at_epoch,
                now_epoch=now_epoch,
                max_age_s=max_age_s,
                best_effort=best_effort,
            )

        seen_paths = _extract_mapped_paths(maps_text)
        matched_paths = [p for p in seen_paths if pat_re.search(p)]
        fallback_libraries = [p for p in seen_paths if _is_fallback_library(p)]
        return evaluate_evidence(
            package=pkg,
            lib_pattern=lib_pattern,
            claim=claim,
            pid=resolved_pid,
            expected_pid=expected_pid,
            launch_id=launch_id,
            expected_launch_id=expected_launch_id,
            access_method=access_method,
            source="proc_maps",
            matched_paths=matched_paths,
            fallback_libraries=fallback_libraries,
            observed_at_epoch=observed_at_epoch,
            now_epoch=now_epoch,
            max_age_s=max_age_s,
            best_effort=best_effort,
        )

    resolved_pid = pid if pid is not None else _resolve_pid(adb, pkg)
    if isinstance(resolved_pid, bool) or not isinstance(resolved_pid, int) or resolved_pid <= 0:
        raise StagingError(f"invalid pid: {resolved_pid!r}")

    maps_path = f"/proc/{resolved_pid}/maps"
    attempts: list[tuple[str, tuple[str, ...]]] = [
        ("run-as", ("run-as", pkg, "cat", maps_path)),
        ("shell", ("cat", maps_path)),
        ("su", ("su", "-c", shlex.quote(f"cat {maps_path}"))),
    ]

    maps_text = None
    access_method = None
    for method, cmd in attempts:
        try:
            out = adb.shell(*cmd, timeout=15.0)
        except AdbError:
            continue
        if out and not _maps_denied(out):
            maps_text = out
            access_method = method
            break

    if maps_text is None or access_method is None:
        raise StagingError(
            f"MAPS_ACCESS_DENIED: cannot read {maps_path} for {pkg} via run-as, shell, or su",
            code="MAPS_ACCESS_DENIED",
        )

    seen_paths = _extract_mapped_paths(maps_text)
    matched_paths = [p for p in seen_paths if pat_re.search(p)]
    fallback_libraries = [p for p in seen_paths if _is_fallback_library(p)]
    loaded = bool(matched_paths)
    fallback_detected = bool(fallback_libraries)

    return {
        "ok": loaded and not fallback_detected,
        "package": pkg,
        "pid": resolved_pid,
        "lib_pattern": lib_pattern,
        "access_method": access_method,
        "loaded": loaded,
        "matched_paths": matched_paths,
        "fallback_detected": fallback_detected,
        "fallback_libraries": fallback_libraries,
    }


def _add_json_flag(parser: argparse.ArgumentParser) -> None:
    if "--json" not in parser._option_string_actions:
        parser.add_argument("--json", action="store_true", help="emit JSON output")


def register_staging_cli(subparsers: Any, device_parent: argparse.ArgumentParser) -> None:
    """Register file transfer, cleanup and verification commands."""
    sp = subparsers.add_parser("stage-driver", help="stage a driver .so/.apk/.adpkg.zip with 16 KiB + SHA-256 checks", parents=[device_parent])
    sp.add_argument("local_path", help="local .so, .apk, or .adpkg.zip path")
    sp.add_argument("--dest", choices=("download", "run-as", "app"), default="download", help="destination (default download)")
    sp.add_argument("--package", help="target package name (required for --dest run-as)")
    sp.add_argument("--remote-name", help="override remote filename")
    sp.add_argument("--no-16k-check", action="store_true", help="skip 16 KiB ELF PT_LOAD alignment check")
    sp.add_argument("--no-verify-sha256", action="store_true", help="skip remote SHA-256 verification")
    sp.add_argument("--expected-sha256", "--verified-sha256", help="pin local and remote SHA-256 (64 hex digits)")
    _add_json_flag(sp)

    pp = subparsers.add_parser("pull", help="copy a device file to the host and report SHA-256", parents=[device_parent])
    pp.add_argument("remote_path")
    pp.add_argument("local_path")
    _add_json_flag(pp)

    rp = subparsers.add_parser("rm-staged", help="remove one file from /sdcard/Download/", parents=[device_parent])
    rp.add_argument("remote_path")
    rp.add_argument("--expected-sha256", help="require this SHA-256 before removal (64 hex digits)")
    _add_json_flag(rp)

    mp = subparsers.add_parser("check-maps", help="verify loaded driver library in /proc/<pid>/maps", parents=[device_parent])
    mp.add_argument("package", help="target package name")
    mp.add_argument("lib_pattern", help="regex or substring matching expected driver .so")
    mp.add_argument("--pid", type=int, help="explicit process pid (default: resolved via pidof)")
    mp.add_argument(
        "--evidence",
        action="store_true",
        help="non-root evidence mode (never runs su; separates claim, verdict, and evidence_tier)",
    )
    mp.add_argument(
        "--claim",
        choices=VALID_CLAIMS,
        default=CLAIM_LIBRARY_LOADED,
        help="claim to verify in --evidence mode (default: library_loaded)",
    )
    mp.add_argument(
        "--best-effort",
        action="store_true",
        help="in --evidence mode, exit 0 on unavailable while keeping verified=false (fallback still fails)",
    )
    _add_json_flag(mp)

    vp = subparsers.add_parser("verify-apk", help="verify installed APK path and SHA-256 on device", parents=[device_parent])
    vp.add_argument("package", help="installed Android package name")
    vp.add_argument("--expected-sha256", help="expected lowercase/uppercase SHA-256 hex digest")
    _add_json_flag(vp)


def handle_staging_cli(args: argparse.Namespace, adb: Adb, device_dir: Path | None = None) -> int | None:
    """Handle file and verification commands, returning None if unhandled."""
    cmd = getattr(args, "command", None)
    if cmd not in ("stage-driver", "pull", "rm-staged", "check-maps", "verify-apk"):
        return None

    try:
        if cmd == "stage-driver":
            res = stage_driver(
                adb,
                args.local_path,
                dest=args.dest,
                package=args.package,
                remote_name=args.remote_name,
                check_16k=not args.no_16k_check,
                verify_sha256=not args.no_verify_sha256,
                expected_sha256=args.expected_sha256,
            )
        elif cmd == "pull":
            res = pull_file(adb, args.remote_path, args.local_path)
        elif cmd == "rm-staged":
            res = rm_staged(adb, args.remote_path, expected_sha256=args.expected_sha256)
        elif cmd == "check-maps":
            res = check_maps(
                adb,
                args.package,
                args.lib_pattern,
                pid=args.pid,
                evidence_mode=bool(getattr(args, "evidence", False)),
                claim=getattr(args, "claim", CLAIM_LIBRARY_LOADED),
                best_effort=bool(getattr(args, "best_effort", False)),
            )
        else:
            res = verify_installed_apk(adb, args.package, expected_sha256=args.expected_sha256)
        print(adb.redact(json.dumps(res, indent=2)))
        if cmd == "check-maps":
            if res.get("verdict") == "unavailable" and res.get("source") == "denied":
                from .registry import note_invocation_outcome

                note_invocation_outcome("maps_denied")
            if "exit_code" in res:
                return int(res["exit_code"])
        return 0 if res["ok"] else 1
    except (StagingError, AdbError, OSError) as exc:
        err_msg = adb.redact(str(exc))
        code = getattr(exc, "code", None)
        if cmd == "check-maps" and code == "MAPS_ACCESS_DENIED":
            from .registry import note_invocation_outcome

            note_invocation_outcome("maps_denied")
        if getattr(args, "json", False):
            payload: dict[str, Any] = {"ok": False, "error": err_msg}
            if code:
                payload["code"] = code
            print(json.dumps(payload, indent=2))
        else:
            print(f"error: {err_msg}", file=sys.stderr)
        return 1
