#!/usr/bin/env python3
"""Run one contract CI check from the caller repository root."""

import argparse
import json
import re
import subprocess
import tempfile
import urllib.request
from pathlib import Path
from urllib.parse import quote

import yaml
from jsonschema.validators import validator_for

GROUP = "dpm-example-group-data-products"
CHECKS = Path(__file__).resolve().parent
SCHEMAS = {
    "DataProduct": "odps-json-schema-v1.1.0.json",
    "DataContract": "odcs-json-schema-v3.2.0.json",
}
EXCLUDED = {".git", ".github", ".contract-ci", "checks", ".venv"}


def read_yaml(path):
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as error:
        raise ValueError(f"{path.name}: invalid YAML: {error}") from error


def yaml_paths(root):
    return [p.relative_to(root) for p in sorted(root.rglob("*"))
            if p.is_file() and p.suffix in {".yaml", ".yml"}
            and not EXCLUDED.intersection(p.relative_to(root).parts)]


def document_kind(path, doc):
    if path.name == "odps.yaml":
        return "DataProduct"
    if path.name.endswith(".odcs.yaml") or path.name == "odcs-template.yaml":
        return "DataContract"
    return doc.get("kind") if isinstance(doc, dict) else None


def documents(root, paths=None):
    for path in yaml_paths(root) if paths is None else paths:
        if not (root / path).is_file():
            continue
        doc = read_yaml(root / path)
        kind = document_kind(path, doc)
        if kind in SCHEMAS:
            yield path, kind, doc


def schema_check(root):
    validators = {}
    for kind, filename in SCHEMAS.items():
        schema = json.loads((CHECKS / "schemas" / filename).read_text(encoding="utf-8"))
        validators[kind] = validator_for(schema)(schema)
    errors = []
    count = 0
    for path, kind, doc in documents(root):
        count += 1
        for error in validators[kind].iter_errors(doc):
            location = ".".join(str(p) for p in error.absolute_path) or "$"
            errors.append(f"{path}: {location}: {error.message}")
    return count, errors


def git(root, *args, missing_ok=False):
    result = subprocess.run(["git", *args], check=False, cwd=root, text=True, capture_output=True)
    if result.returncode:
        if missing_ok:
            return None
        raise ValueError(result.stderr.strip() or "Git command failed")
    return result.stdout


def changes(root, base):
    if not base or not base.strip("0"):
        return None, yaml_paths(root)
    try:
        resolved = git(root, "rev-parse", "--verify", "--end-of-options", base + "^{commit}").strip()
    except ValueError as error:
        raise ValueError(f"Invalid base ref {base}: {error}") from error
    base = resolved
    changed = git(root, "diff", "--name-only", "--no-renames", "-z", base, "--")
    untracked = git(root, "ls-files", "--others", "--exclude-standard", "-z")
    paths = sorted({Path(p) for p in (changed + untracked).split("\0") if p})
    return base, [p for p in paths if p.suffix in {".yaml", ".yml"} and not EXCLUDED.intersection(p.parts)]


def cli_check(root, check, base):
    base, paths = changes(root, base)
    errors = []
    count = 0
    for path in paths:
        before = git(root, "show", f"{base}:{path.as_posix()}", missing_ok=True) if base else None
        old_doc = yaml.safe_load(before) if before else None
        exists = (root / path).is_file()
        after = read_yaml(root / path) if exists else None
        if document_kind(path, after) != "DataContract" and document_kind(path, old_doc) != "DataContract":
            continue
        if check == "lint" and exists:
            args = ["datacontract", "lint", str(root / path), "--no-inline-references",
                    "--json-schema", str(CHECKS / "schemas" / SCHEMAS["DataContract"])]
        elif check == "breaking" and before is not None:
            if not exists:
                errors.append(f"{path}: deleted contract is breaking")
                count += 1
                continue
            with tempfile.TemporaryDirectory(prefix="contract-base-") as temp:
                old_path = Path(temp) / "base.odcs.yaml"
                old_path.write_text(before, encoding="utf-8")
                result = subprocess.run([
                    "datacontract", "breaking", str(old_path), str(root / path), "--no-inline-references",
                ], check=False, capture_output=True, text=True)
            count += 1
            if result.returncode:
                errors.append(f"{path}: " + (result.stdout + result.stderr).strip()[-1000:])
            continue
        else:
            continue
        result = subprocess.run(args, check=False, capture_output=True, text=True)
        count += 1
        if result.returncode:
            errors.append(f"{path}: " + (result.stdout + result.stderr).strip()[-1000:])
    return count, errors


def has_requirements(node):
    nested = [*node.get("properties", []), *node.get("map", {}).values()]
    if isinstance(node.get("items"), dict):
        nested = [*nested, node["items"]]
    return bool(node.get("required") or node.get("quality") or node.get("logicalTypeOptions", {}).get("required")
                or any(has_requirements(p) for p in nested))


def compare_node(expected, actual, location):
    """Keep required columns, nested column types, and quality rules at each level."""
    errors = []
    if expected.get("required") and not actual.get("required"):
        errors.append(f"{location}: property must remain required")
    if "logicalType" in expected and actual.get("logicalType") != expected["logicalType"]:
        errors.append(f"{location}: logicalType must be {expected['logicalType']}")
    for rule in expected.get("quality", []):
        if rule not in actual.get("quality", []):
            errors.append(f"{location}: missing quality rule {rule.get('id', rule.get('metric', rule.get('type')))}")
    properties = {p["name"]: p for p in actual.get("properties", [])}
    required = set(expected.get("logicalTypeOptions", {}).get("required", []))
    actual_required = set(actual.get("logicalTypeOptions", {}).get("required", []))
    for name in sorted(required):
        if name not in properties:
            errors.append(f"{location}.{name}: missing required property")
        elif name not in actual_required and not properties[name].get("required"):
            errors.append(f"{location}.{name}: property must remain required")
    for prop in expected.get("properties", []):
        name = prop["name"]
        if name in properties:
            actual_prop = {**properties[name], "required": bool(properties[name].get("required") or name in actual_required)}
            errors.extend(compare_node(prop, actual_prop, f"{location}.{name}"))
        elif has_requirements(prop) and name not in required:
            errors.append(f"{location}.{name}: missing required property or quality rule")
    if isinstance(expected.get("items"), dict):
        errors.extend(compare_node(expected["items"], actual.get("items", {}), location + "[]"))
    for side, node in expected.get("map", {}).items():
        errors.extend(compare_node(node, actual.get("map", {}).get(side, {}), f"{location}.map.{side}"))
    return errors


def conformance_errors(doc, target):
    errors = compare_node(target, doc, "contract")
    models = {model["name"]: model for model in doc.get("schema", [])}
    for model in target.get("schema", []):
        name = model["name"]
        if name not in models:
            errors.append(f"{name}: missing schema object")
        else:
            errors.extend(compare_node(model, models[name], name))
    return errors


def conformance_check(root, group_path, owner, group_ref):
    targets = {}
    errors = []
    count = 0
    if group_path is None and ((root / "repositories.yaml").is_file() or root.name == GROUP):
        group_path = root
    for path, kind, doc in documents(root):
        if kind != "DataContract":
            continue
        if not isinstance(doc, dict):
            errors.append(f"{path}: contract must be a mapping")
            continue
        for prop in doc.get("customProperties", []):
            if prop["property"] != "implementsContract":
                continue
            count += 1
            try:
                if not isinstance(prop.get("value"), str):
                    raise TypeError("implementsContract must be a string")
                contract_id, version = prop["value"].rsplit("@", 1)
                if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", contract_id) or not version:
                    raise ValueError("Invalid implementsContract reference")
                if contract_id not in targets:
                    filename = contract_id + ".odcs.yaml"
                    if group_path is not None:
                        target = read_yaml(group_path / "part-contracts" / filename)
                    else:
                        url = "/".join(("https:", "", "raw.githubusercontent.com", quote(owner, safe=""),
                                        GROUP, quote(group_ref, safe=""), "part-contracts", filename))
                        with urllib.request.urlopen(url, timeout=30) as response:
                            target = yaml.safe_load(response.read())
                    targets[contract_id] = target
                target = targets[contract_id]
                if target["id"] != contract_id or target["version"] != version:
                    raise ValueError(f"Target must be {contract_id}@{version}, found {target['id']}@{target['version']}")
                errors.extend(f"{path}: {error}" for error in conformance_errors(doc, target))
            except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError) as error:
                errors.append(f"{path}: {error}")
    return count, errors


def main(argv=None):
    config_path = CHECKS / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8")) if config_path.is_file() else {}
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", choices=("schema", "lint", "breaking", "conformance"), required=True)
    parser.add_argument("--base", help="Base Git ref; empty or all-zero means an initial push")
    parser.add_argument("--owner", default=config.get("owner", "philtief"))
    parser.add_argument("--group-ref", default=config.get("group_ref", "main"))
    parser.add_argument("--group-path", type=Path, help="Use a local group repository instead of fetching targets")
    args = parser.parse_args(argv)
    try:
        root = Path.cwd()
        if args.check == "schema":
            count, errors = schema_check(root)
        elif args.check == "conformance":
            count, errors = conformance_check(root, args.group_path, args.owner, args.group_ref)
        else:
            count, errors = cli_check(root, args.check, args.base)
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError) as error:
        count, errors = 0, [str(error)]
    print(f"{'FAIL' if errors else 'PASS'} {args.check}: {count} checked, {len(errors)} failures")
    for error in errors[:20]:
        print(error)
    if len(errors) > 20:
        print(f"... {len(errors) - 20} more failures")
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
