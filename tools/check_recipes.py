#!/usr/bin/env python3
"""Stdlib-only validator for `docs/recipes/` and for proof manifests.

Usage:
    python3 tools/check_recipes.py                    # validate docs/recipes/recipes.json
    python3 tools/check_recipes.py --manifest <path>  # validate a proof manifest, including expiry

The JSON Schemas in `docs/recipes/` are the source of truth for structure. This module adds the
rules a schema cannot express. It validates records only: it never opens the listed helper files
and cannot tell whether a linked issue is still open.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
RECIPES_REL = "docs/recipes/recipes.json"
RECIPES_SCHEMA_REL = "docs/recipes/recipes.schema.json"
MANIFEST_SCHEMA_REL = "docs/recipes/proof-manifest.schema.json"

# Commands that run arbitrary child commands or change/provision a device: never `personal`.
LAB_ONLY_COMMANDS = frozenset(
    {
        "bench",
        "exec",
        "fastboot",
        "faults wrap",
        "lock run",
        "provision-android",
        "rm-staged",
        "stage-driver",
    }
)

_TYPES: dict[str, type] = {"object": dict, "array": list, "string": str}
_ANNOTATIONS = frozenset({"$schema", "$defs", "title", "description", "format"})
_KEYWORDS = frozenset(
    {
        "$ref",
        "additionalProperties",
        "const",
        "enum",
        "items",
        "maxLength",
        "minItems",
        "minLength",
        "pattern",
        "properties",
        "required",
        "type",
        "uniqueItems",
    }
)


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate JSON key {key!r}")
        out[key] = value
    return out


def load_json(path: str | Path) -> Any:
    """Load UTF-8 JSON, rejecting duplicate keys (they could hide an expired entry)."""
    return json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=_reject_duplicate_keys)


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True)


def _pattern_matches(pattern: str, value: str) -> bool:
    # Python's `$` also matches before a trailing newline; JSON Schema's does not.
    if pattern.endswith("$"):
        pattern = pattern[:-1] + r"\Z"
    return re.search(pattern, value) is not None


def schema_errors(value: Any, schema: Mapping[str, Any], root: Mapping[str, Any], where: str = "$") -> list[str]:
    """Check `value` against the JSON Schema subset used in `docs/recipes/`.

    Messages name the location and rule but not the value, because manifests can be private.
    An unsupported keyword raises instead of being ignored.
    """
    unknown = set(schema) - _KEYWORDS - _ANNOTATIONS
    if unknown:
        raise ValueError(f"unsupported schema keyword(s): {sorted(unknown)}")
    if "$ref" in schema:
        name = schema["$ref"].removeprefix("#/$defs/")
        return schema_errors(value, root["$defs"][name], root, where)
    if "const" in schema and _canonical(value) != _canonical(schema["const"]):
        return [f"{where}: must be {schema['const']!r}"]
    if "enum" in schema and _canonical(value) not in {_canonical(v) for v in schema["enum"]}:
        return [f"{where}: must be one of {schema['enum']}"]
    if "type" in schema and not isinstance(value, _TYPES[schema["type"]]):
        return [f"{where}: must be of type {schema['type']}"]

    errors: list[str] = []
    if isinstance(value, dict):
        props = schema.get("properties", {})
        errors += [f"{where}: missing required field {k!r}" for k in schema.get("required", ()) if k not in value]
        if schema.get("additionalProperties") is False and set(value) - set(props):
            errors.append(f"{where}: has {len(set(value) - set(props))} unknown field(s)")
        for key, sub in props.items():
            if key in value:
                errors += schema_errors(value[key], sub, root, f"{where}.{key}")
    elif isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            errors.append(f"{where}: needs at least {schema['minItems']} item(s)")
        if schema.get("uniqueItems") and len({_canonical(v) for v in value}) != len(value):
            errors.append(f"{where}: items must be unique")
        for idx, item in enumerate(value):
            errors += schema_errors(item, schema.get("items", {}), root, f"{where}[{idx}]")
    elif isinstance(value, str):
        if len(value) < schema.get("minLength", 0) or len(value) > schema.get("maxLength", len(value)):
            errors.append(f"{where}: invalid length")
        if "pattern" in schema and not _pattern_matches(schema["pattern"], value):
            errors.append(f"{where}: does not match the required format")
    return errors


def validate_manifest(
    manifest: Any,
    schema: Mapping[str, Any],
    *,
    now: dt.datetime | None = None,
) -> list[str]:
    """Return every reason `manifest` is invalid at `now` (default: current UTC time)."""
    errors = schema_errors(manifest, schema, schema)
    if errors:
        return errors
    now = now or dt.datetime.now(dt.timezone.utc)
    seen: set[tuple[str, str]] = set()
    for idx, entry in enumerate(manifest["entries"]):
        where = f"$.entries[{idx}]"
        try:
            expiry = dt.datetime.strptime(entry["expiry"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
        except ValueError:
            errors.append(f"{where}.expiry: is not a real UTC date and time")
        else:
            if now >= expiry:
                errors.append(f"{where}.expiry: exception has expired")
        key = (entry["relative_path"], entry["operation"])
        if key in seen:
            errors.append(f"{where}: duplicates an earlier entry for the same path and operation")
        seen.add(key)
    return errors


def _operation_errors(op: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    where = f"operation {op['id']}"
    allowed = set(op["allowed_roles"])
    for cmd in op["commands"]:
        name, roles = cmd["command"], set(cmd["roles"])
        if roles - allowed:
            errors.append(f"{where}: `{name}` allows a role the operation does not")
        lab_only = name in LAB_ONLY_COMMANDS
        if "personal" in roles and (lab_only or "--" in cmd["example"].split()):
            errors.append(f"{where}: `{name}` must not be available to role personal")
        if (cmd["role_enforcement"] == "none") == (roles == {"lab"}):
            errors.append(f"{where}: `{name}` role_enforcement does not match its roles")
    if "personal" in allowed and not op["personal_conditions"]:
        errors.append(f"{where}: role personal needs personal_conditions")
    codes = [f["exit_code"] for f in op["failure_policy"]["exit_codes"]]
    if len(codes) != len(set(codes)):
        errors.append(f"{where}: duplicate exit code in failure_policy")
    if not codes and not op["failure_policy"]["states"]:
        errors.append(f"{where}: failure_policy is empty")
    return errors


def _disposition_errors(cluster_id: str, item: Mapping[str, Any]) -> list[str]:
    where = f"cluster {cluster_id}: {item['operation_class']!r}"
    needs_cover = item["disposition"] in ("REUSE", "EXTEND")
    if needs_cover and not item["related_operations"]:
        return [f"{where}: {item['disposition']} must name an operation in related_operations"]
    if not needs_cover and item["related_operations"]:
        return [f"{where}: {item['disposition']} must not claim coverage"]
    return []


def validate_recipes(recipes: Any, schema: Mapping[str, Any]) -> list[str]:
    """Return every reason the canonical recipes are invalid or incomplete."""
    errors = schema_errors(recipes, schema, schema)
    if errors:
        return errors
    for section, def_name in (("operations", "operation_id"), ("clusters", None)):
        ids = [row["id"] for row in recipes[section]]
        expected = (
            schema["$defs"][def_name]["enum"] if def_name else schema["$defs"]["cluster"]["properties"]["id"]["enum"]
        )
        if sorted(ids) != sorted(expected):
            errors.append(f"$.{section}: must list each of {expected} exactly once")
    for op in recipes["operations"]:
        errors += _operation_errors(op)
    for cluster in recipes["clusters"]:
        for item in cluster["items"]:
            errors += _disposition_errors(cluster["id"], item)
    return errors


def load_recipes(root: str | Path = REPO_ROOT) -> tuple[dict[str, Any], list[str]]:
    """Load and validate `docs/recipes/recipes.json` under `root`."""
    base = Path(root)
    try:
        recipes = load_json(base / RECIPES_REL)
        errors = validate_recipes(recipes, load_json(base / RECIPES_SCHEMA_REL))
    except OSError as exc:
        return {}, [f"missing recipe input: {Path(str(exc.filename)).name}"]
    except ValueError as exc:
        return {}, [f"invalid recipe input: {exc}"]
    return ({}, errors) if errors else (recipes, [])


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Validate the canonical recipes, or one proof manifest.")
    ap.add_argument("--manifest", help="proof manifest JSON to validate instead of the recipes")
    args = ap.parse_args(argv)

    if args.manifest is None:
        label = "recipes"
        _, errors = load_recipes()
    else:
        label = "proof manifest"
        try:
            errors = validate_manifest(load_json(args.manifest), load_json(REPO_ROOT / MANIFEST_SCHEMA_REL))
        except OSError as exc:
            errors = [f"cannot read file: {exc.strerror}"]
        except ValueError as exc:
            errors = [f"invalid JSON: {exc}"]
    for err in errors:
        print(f"{label}: {err}", file=sys.stderr)
    if errors:
        print(f"{label} check FAILED ({len(errors)} error(s))", file=sys.stderr)
        return 1
    print(f"{label} check ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
