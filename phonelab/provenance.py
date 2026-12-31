"""Runtime provenance collection, validation, and verification (D2).

Provides read-only, stdlib-only checks that record which Python executable,
package root, and git checkout produced a phone-lab session or receipt without
ever mutating git state or auto-pulling.
"""
from __future__ import annotations

import hashlib
import os
import platform
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Mapping

from .adb import redact_text

RUNTIME_PROVENANCE_SCHEMA = "phonelab.runtime-provenance.v1"
VALID_CHECKOUT_STATUSES: tuple[str, ...] = ("clean", "dirty", "unverifiable")

_HOST_PATH_RE = re.compile(r"/(?:Users|home)/(?!<)[A-Za-z0-9._-]+(?:/[^\s'\",;)]*)?")
_HEX_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


class ProvenanceError(ValueError):
    """Raised when runtime provenance verification fails closed."""

    def __init__(self, message: str, reason: str = "unverifiable_checkout") -> None:
        super().__init__(message)
        self.reason = str(reason)


def _scrub_paths(obj: Any) -> Any:
    if isinstance(obj, str):
        return _HOST_PATH_RE.sub("<host-path>", redact_text(obj))
    if isinstance(obj, Mapping):
        return {_scrub_paths(str(k)) if isinstance(k, str) else k: _scrub_paths(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_scrub_paths(v) for v in obj]
    if isinstance(obj, tuple):
        return [_scrub_paths(v) for v in obj]
    return obj


def _run_git_readonly(
    repo_root: str,
    args: list[str],
    *,
    timeout: float,
) -> subprocess.CompletedProcess[str] | None:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")
    }
    env["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        return subprocess.run(
            ["git", "-C", repo_root, *args],
            capture_output=True,
            text=True,
            env=env,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None


def collect_runtime_provenance(
    *,
    package_root: str | Path | None = None,
    executable: str | None = None,
    redact_paths: bool = False,
    git_timeout_s: float = 3.0,
) -> dict[str, Any]:
    """Collect read-only runtime provenance for the active executable and package root."""
    canonical_exec = os.path.realpath(executable or sys.executable)
    raw_root = package_root if package_root is not None else Path(__file__).resolve().parent.parent
    canonical_root = os.path.realpath(raw_root)

    executable_path_sha256 = hashlib.sha256(canonical_exec.encode("utf-8")).hexdigest()
    package_root_sha256 = hashlib.sha256(canonical_root.encode("utf-8")).hexdigest()
    executable_name = Path(canonical_exec).name

    git_sha: str | None = None
    git_dirty: bool | None = None
    checkout_status = "unverifiable"

    top_proc = _run_git_readonly(
        canonical_root,
        ["rev-parse", "--show-toplevel"],
        timeout=git_timeout_s,
    )
    if top_proc is not None and top_proc.returncode == 0:
        top_out = top_proc.stdout.strip()
        if top_out and os.path.realpath(top_out) == canonical_root:
            head_proc = _run_git_readonly(
                canonical_root,
                ["rev-parse", "HEAD"],
                timeout=git_timeout_s,
            )
            if head_proc is not None and head_proc.returncode == 0:
                head_sha = head_proc.stdout.strip()
                if len(head_sha) == 40 and _HEX_SHA_RE.fullmatch(head_sha):
                    status_proc = _run_git_readonly(
                        canonical_root,
                        ["status", "--porcelain", "--untracked-files=normal"],
                        timeout=git_timeout_s,
                    )
                    if status_proc is not None and status_proc.returncode == 0:
                        git_sha = head_sha
                        git_dirty = bool(status_proc.stdout.strip())
                        checkout_status = "dirty" if git_dirty else "clean"

    safe_path_isolated = bool(
        getattr(sys.flags, "safe_path", False) or getattr(sys.flags, "isolated", False)
    )
    python_version = platform.python_version()

    out_exec_path = _scrub_paths(canonical_exec) if redact_paths else canonical_exec
    out_pkg_root = _scrub_paths(canonical_root) if redact_paths else canonical_root

    return {
        "schema": RUNTIME_PROVENANCE_SCHEMA,
        "executable_path": out_exec_path,
        "executable_name": executable_name,
        "executable_path_sha256": executable_path_sha256,
        "package_root": out_pkg_root,
        "package_root_sha256": package_root_sha256,
        "git_sha": git_sha,
        "git_dirty": git_dirty,
        "checkout_status": checkout_status,
        "safe_path_isolated": safe_path_isolated,
        "python_version": python_version,
    }


def validate_runtime_provenance(
    prov: Mapping[str, Any],
    *,
    scrub_paths: bool = True,
) -> dict[str, Any]:
    """Validate and optionally scrub a `phonelab.runtime-provenance.v1` mapping."""
    if not isinstance(prov, Mapping):
        raise ValueError("runtime_provenance must be a mapping")

    out = dict(prov)

    schema = out.get("schema")
    if "schema" in out and schema is not None:
        if schema != RUNTIME_PROVENANCE_SCHEMA:
            raise ValueError(
                f"invalid runtime_provenance schema {schema!r}; expected {RUNTIME_PROVENANCE_SCHEMA!r}"
            )
    else:
        out["schema"] = RUNTIME_PROVENANCE_SCHEMA

    checkout_status = out.get("checkout_status")
    if not isinstance(checkout_status, str) or checkout_status not in VALID_CHECKOUT_STATUSES:
        raise ValueError(
            f"invalid checkout_status {checkout_status!r}; expected one of {VALID_CHECKOUT_STATUSES}"
        )

    git_sha = out.get("git_sha")
    if git_sha is not None:
        if not isinstance(git_sha, str):
            raise ValueError("runtime_provenance.git_sha must be a hex string or None")
        cleaned_sha = git_sha.strip()
        if not _HEX_SHA_RE.fullmatch(cleaned_sha):
            raise ValueError(f"invalid runtime_provenance.git_sha {git_sha!r}")
        out["git_sha"] = cleaned_sha

    git_dirty = out.get("git_dirty")
    if checkout_status == "clean":
        if git_dirty is not False:
            raise ValueError("runtime_provenance.git_dirty must be False when checkout_status == 'clean'")
        if out.get("git_sha") is None:
            raise ValueError("runtime_provenance.git_sha must be set when checkout_status == 'clean'")
    elif checkout_status == "dirty":
        if git_dirty is not True:
            raise ValueError("runtime_provenance.git_dirty must be True when checkout_status == 'dirty'")
        if out.get("git_sha") is None:
            raise ValueError("runtime_provenance.git_sha must be set when checkout_status == 'dirty'")
    else:
        if git_dirty is not None:
            raise ValueError("runtime_provenance.git_dirty must be None when checkout_status == 'unverifiable'")
        if out.get("git_sha") is not None:
            raise ValueError("runtime_provenance.git_sha must be None when checkout_status == 'unverifiable'")

    for sha_key in ("executable_path_sha256", "package_root_sha256"):
        if sha_key in out and out[sha_key] is not None:
            val = out[sha_key]
            if not isinstance(val, str) or not _HEX64_RE.fullmatch(val.strip()):
                raise ValueError(
                    f"runtime_provenance.{sha_key} must be a 64-hex sha256 digest, got {val!r}"
                )
            out[sha_key] = val.strip()

    for str_key in ("executable_path", "executable_name", "package_root", "python_version"):
        if str_key in out and not isinstance(out[str_key], str):
            raise ValueError(f"runtime_provenance.{str_key} must be a string")

    if "safe_path_isolated" in out and not isinstance(out["safe_path_isolated"], bool):
        raise ValueError("runtime_provenance.safe_path_isolated must be a bool")

    if scrub_paths:
        out = _scrub_paths(out)

    return out


def verify_runtime_provenance(
    *,
    min_git_sha: str | None = None,
    require_clean: bool = False,
    expected_package_root: str | Path | None = None,
    package_root: str | Path | None = None,
    executable: str | None = None,
    git_timeout_s: float = 3.0,
) -> dict[str, Any]:
    """Fail closed unless runtime provenance satisfies root, cleanliness, and ancestry gates."""
    prov = collect_runtime_provenance(
        package_root=package_root,
        executable=executable,
        redact_paths=False,
        git_timeout_s=git_timeout_s,
    )

    if expected_package_root is not None:
        expected_real = os.path.realpath(expected_package_root)
        if expected_real != prov["package_root"]:
            raise ProvenanceError(
                f"package_root mismatch: expected {expected_real!r}, got {prov['package_root']!r}",
                reason="package_root_mismatch",
            )

    if require_clean:
        if prov["checkout_status"] == "dirty":
            raise ProvenanceError(
                "runtime checkout has uncommitted changes",
                reason="dirty_checkout",
            )
        if prov["checkout_status"] != "clean":
            raise ProvenanceError(
                "runtime checkout provenance is unverifiable",
                reason="unverifiable_checkout",
            )

    if min_git_sha is not None:
        if not isinstance(min_git_sha, str):
            raise ProvenanceError(
                f"invalid min_git_sha {min_git_sha!r}",
                reason="stale_checkout",
            )
        cleaned_min = min_git_sha.strip().lower()
        if not _HEX_SHA_RE.fullmatch(cleaned_min):
            raise ProvenanceError(
                f"invalid min_git_sha {min_git_sha!r}",
                reason="stale_checkout",
            )
        if prov["git_sha"] is None:
            raise ProvenanceError(
                "cannot verify min_git_sha on unverifiable checkout",
                reason="unverifiable_checkout",
            )
        anc_proc = _run_git_readonly(
            prov["package_root"],
            ["merge-base", "--is-ancestor", cleaned_min, "HEAD"],
            timeout=git_timeout_s,
        )
        if anc_proc is None:
            raise ProvenanceError(
                "git merge-base check failed or timed out",
                reason="unverifiable_checkout",
            )
        if anc_proc.returncode != 0:
            raise ProvenanceError(
                f"checkout HEAD {prov['git_sha']} does not contain required commit {cleaned_min}",
                reason="stale_checkout",
            )

    return {"ok": True, "provenance": prov}
