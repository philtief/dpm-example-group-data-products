#!/usr/bin/env python3
"""Run one contract CI check from the caller repository root."""

import argparse
import json
import os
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


def _load_repositories(root, group_path, owner, group_ref):
    if group_path is not None and (group_path / "repositories.yaml").is_file():
        data = read_yaml(group_path / "repositories.yaml")
    elif (root / "repositories.yaml").is_file():
        data = read_yaml(root / "repositories.yaml")
    else:
        url = "/".join(("https:", "", "raw.githubusercontent.com", quote(owner, safe=""),
                        GROUP, quote(group_ref, safe=""), "repositories.yaml"))
        with urllib.request.urlopen(url, timeout=30) as response:
            data = yaml.safe_load(response.read())
    repos = (data or {}).get("repositories")
    if not isinstance(repos, list) or not repos:
        raise ValueError("repositories.yaml must declare a non-empty repositories list")
    return repos


def product_ids_check(root, group_path, owner, group_ref, repo_name=None):
    """Enforce globally unique data product IDs via per-repository BU namespace prefixes."""
    repos = _load_repositories(root, group_path, owner, group_ref)
    errors = []
    prefixes = []
    by_key = {}
    for entry in repos:
        rid = str(entry.get("id") or "").strip()
        gh = str(entry.get("github") or "").strip()
        prefix = str(entry.get("id_prefix") or "").strip()
        if not re.fullmatch(r"[a-z0-9][a-z0-9_]*_", prefix):
            errors.append(f"repositories.yaml: {rid or '<unknown>'}: invalid id_prefix {prefix!r} (expected lowercase ending with '_')")
        else:
            prefixes.append((rid, prefix))
        if rid:
            by_key[rid.lower()] = entry
        if gh:
            by_key[gh.lower()] = entry
            by_key[gh.rsplit("/", 1)[-1].lower()] = entry
    for i, (r1, p1) in enumerate(prefixes):
        for r2, p2 in prefixes[i + 1:]:
            if p1 == p2 or p1.startswith(p2) or p2.startswith(p1):
                errors.append(f"repositories.yaml: overlapping id_prefix {p1!r} ({r1}) and {p2!r} ({r2})")

    caller = (repo_name or os.getenv("GITHUB_REPOSITORY") or root.name).strip().lower()
    entry = by_key.get(caller) or by_key.get(caller.rsplit("/", 1)[-1])
    if entry is None:
        return 0, errors + [f"Caller repository {caller!r} is not registered in repositories.yaml"]
    prefix = str(entry.get("id_prefix") or "").strip()
    expected_bu = str(entry.get("bu") or "").strip()
    id_pattern = re.compile(rf"^{re.escape(prefix)}[a-z0-9][a-z0-9_]*$")

    seen_products = {}
    seen_contracts = {}
    count = 0
    for path, kind, doc in documents(root):
        if kind != "DataProduct" or not isinstance(doc, dict):
            continue
        count += 1
        pid = str(doc.get("id") or "")
        if not id_pattern.fullmatch(pid):
            errors.append(f"{path}: id {pid!r} must match '{prefix}<name>' (lowercase alphanumeric and underscores)")
        elif pid in seen_products:
            errors.append(f"{path}: duplicate product id {pid!r} (already declared in {seen_products[pid]})")
        else:
            seen_products[pid] = path
        tenant = str(doc.get("tenant") or "")
        if expected_bu and expected_bu != "GROUP" and tenant != expected_bu:
            errors.append(f"{path}: tenant {tenant!r} does not match repository BU {expected_bu!r}")
        for port in doc.get("outputPorts") or []:
            if not isinstance(port, dict):
                continue
            cid = str(port.get("contractId") or "")
            if pid and cid and not cid.startswith(f"{pid}-"):
                errors.append(f"{path}: output port {port.get('id')!r} contractId {cid!r} must start with '{pid}-'")
            if cid:
                if cid in seen_contracts:
                    errors.append(f"{path}: duplicate contractId {cid!r} (already used in {seen_contracts[cid]})")
                else:
                    seen_contracts[cid] = path
            contract_file = root / path.parent / "contracts" / f"{port.get('id')}.odcs.yaml"
            if contract_file.is_file():
                cdoc = read_yaml(contract_file)
                if isinstance(cdoc, dict) and cid and cdoc.get("id") != cid:
                    errors.append(f"{contract_file.relative_to(root)}: contract id {cdoc.get('id')!r} must match ODPS contractId {cid!r}")

    if expected_bu == "GROUP" and (root / "listings").is_dir():
        seen_listings = {}
        for lpath in sorted((root / "listings").glob("*.yaml")):
            count += 1
            ldoc = read_yaml(lpath)
            if not isinstance(ldoc, dict):
                errors.append(f"{lpath.relative_to(root)}: listing must be a mapping")
                continue
            lid = str(ldoc.get("id") or "")
            src_repo = str((ldoc.get("source") or {}).get("repository") or "").strip().lower()
            src_entry = by_key.get(src_repo)
            if src_entry is None:
                errors.append(f"{lpath.relative_to(root)}: unknown source.repository {src_repo!r}")
                continue
            src_prefix = str(src_entry.get("id_prefix") or "")
            if not lid.startswith(src_prefix):
                errors.append(f"{lpath.relative_to(root)}: listing id {lid!r} must start with {src_prefix!r} for {src_repo}")
            elif lid in seen_listings:
                errors.append(f"{lpath.relative_to(root)}: duplicate listing id {lid!r} (already in {seen_listings[lid]})")
            else:
                seen_listings[lid] = lpath.relative_to(root)
    return count, errors


def main(argv=None):
    config_path = CHECKS / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8")) if config_path.is_file() else {}
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", choices=("schema", "lint", "breaking", "conformance", "product-ids"), required=True)
    parser.add_argument("--base", help="Base Git ref; empty or all-zero means an initial push")
    parser.add_argument("--owner", default=config.get("owner", "philtief"))
    parser.add_argument("--group-ref", default=config.get("group_ref", "main"))
    parser.add_argument("--group-path", type=Path, help="Use a local group repository instead of fetching targets")
    parser.add_argument("--repo", help="Caller repository name or owner/repo (default: GITHUB_REPOSITORY or cwd name)")
    args = parser.parse_args(argv)
    try:
        root = Path.cwd()
        if args.check == "schema":
            count, errors = schema_check(root)
        elif args.check == "conformance":
            count, errors = conformance_check(root, args.group_path, args.owner, args.group_ref)
        elif args.check == "product-ids":
            count, errors = product_ids_check(root, args.group_path, args.owner, args.group_ref, args.repo)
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
