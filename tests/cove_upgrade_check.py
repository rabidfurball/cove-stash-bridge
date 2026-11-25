#!/usr/bin/env python3
"""Did a Cove update change the REST API the TV bridge relies on?

Cove's REST API has no version promise, and the bridge was built against one version (app/config.py
TESTED_COVE). This compares the API description of a Cove instance with the one saved from the tested
version, for exactly the endpoints the bridge calls, and then runs the read-only smoke test against the
bridge. Run it right after a Cove update, or beforehand against any other Cove instance or a saved API description.

    python3 tests/cove_upgrade_check.py                      # live Cove + smoke test of the live bridge
    python3 tests/cove_upgrade_check.py --cove http://host:5073
    python3 tests/cove_upgrade_check.py --openapi new.json   # a saved /openapi/v1.json, no smoke test
    python3 tests/cove_upgrade_check.py --write-baseline     # after testing the bridge on a new version

Reads nothing but the API description and /api/system/status from Cove. Exit code 1 = something the bridge
uses was removed or changed type, or the smoke test failed. Added fields are only counted (--verbose lists
them). Which operations count as "used" is taken from the bridge's own source, so the list cannot go stale.
"""
import argparse
import glob
import json
import os
import re
import subprocess
import sys
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(os.path.dirname(HERE), "app")
BASELINE = os.path.join(HERE, "cove-api-baseline.json")
METHODS = ("get", "post", "put", "patch", "delete")
DEPTH = 3  # how far into nested objects fields are compared
# Path pieces in the source that are prefixes or bases of other paths, not endpoints of their own.
NOT_ENDPOINTS = {"/api/stream/video/{}/hls/"}
# Paths the source builds from parts (f"/api/{kind}s/find", _by_ids(cove, "/api/groups", ...)).
BUILT_FROM_PARTS = [("POST", f"/api/{kind}/find") for kind in ("videos", "performers", "studios", "tags", "groups", "galleries", "images")] \
    + [("GET", f"/api/{kind}/{{}}") for kind in ("performers", "studios", "groups")]


def secret(name: str) -> str:
    if os.environ.get(name):
        return os.environ[name]
    env_file = os.environ.get("BRIDGE_ENV_FILE", ".env")  # optional KEY=value file, e.g. the one docker compose reads
    try:
        for line in open(env_file):
            if line.startswith(name + "="):
                return line.split("=", 1)[1].strip().strip("'\"")
    except FileNotFoundError:
        pass
    sys.exit(f"{name} is not set (environment variable, or a line in {env_file})")


def normal(path: str) -> str:
    return re.sub(r"\{[^}]*\}", "{}", path.split("?")[0])


def used_operations() -> list[tuple[str, str]]:
    """(method, path) for every "/api/..." literal in the bridge source, {placeholders} made anonymous.
    Writes are always cove.send("METHOD", path); cove.post(path) is a search; everything else is a GET."""
    found = set(BUILT_FROM_PARTS)
    for name in glob.glob(os.path.join(APP, "*.py")):
        text = open(name, encoding="utf-8").read()
        for pattern, method in ((r'send\(\s*"(POST|PUT|PATCH|DELETE)",\s*f?"(/api/[^"\s]*)"', None), (r'\.post\(\s*f?"(/api/[^"\s]*)"', "POST")):
            for m in re.finditer(pattern, text):
                found.add((method or m.group(1), normal(m.group(m.lastindex))))
            text = re.sub(pattern, "", text)
        found.update(("GET", normal(p)) for p in re.findall(r'"(/api/[^"\s]*)"', text))
    return sorted((m, p) for m, p in found if p not in NOT_ENDPOINTS)


def matches(template: str, path: str) -> bool:
    """Does a path from the source fit a path template of the API description? ("/x/{}" fits "/x/video")"""
    a, b = template.strip("/").split("/"), path.strip("/").split("/")
    return len(a) == len(b) and all(x == y or "{}" in x or "{}" in y for x, y in zip(a, b))


def fetch(base: str, path: str, token: str):
    req = urllib.request.Request(base.rstrip("/") + path, headers={"Authorization": f"Bearer {token}"})
    return json.load(urllib.request.urlopen(req, timeout=60))


# ---- reducing the API description to what can be compared ---------------------------------------------


def flat(spec: dict, schema, depth: int = DEPTH, prefix: str = "", seen: tuple = ()) -> dict[str, str]:
    """A JSON schema as {field path: type}. Lists show as "name[]", nested objects as "name.field"."""
    out: dict[str, str] = {}
    if not isinstance(schema, dict):
        return out
    if "$ref" in schema:
        name = schema["$ref"].rsplit("/", 1)[-1]
        if name in seen:
            return {prefix or "(self)": f"ref:{name}"}
        return flat(spec, spec.get("components", {}).get("schemas", {}).get(name), depth, prefix, seen + (name,))
    for key in ("allOf", "oneOf", "anyOf"):
        for part in schema.get(key) or []:
            if part.get("type") != "null":
                out.update(flat(spec, part, depth, prefix, seen))
    kind = schema.get("type")
    if isinstance(kind, list):
        kind = next((k for k in kind if k != "null"), None)
    if kind == "array":
        out.update(flat(spec, schema.get("items") or {}, depth, prefix + "[]", seen))
        out.setdefault(prefix + "[]", "array")
    elif kind == "object" or "properties" in schema:
        if prefix:
            out[prefix] = "object"
        if depth > 0:
            for name, sub in (schema.get("properties") or {}).items():
                out.update(flat(spec, sub, depth - 1, f"{prefix}.{name}" if prefix else name, seen))
    elif kind and prefix:
        out[prefix] = kind + (f":{schema['format']}" if schema.get("format") else "")
    elif prefix and "enum" in schema:
        out[prefix] = "enum"
    return out


def _json_schema(content: dict | None):
    for media_type, body in (content or {}).items():
        if "json" in media_type:
            return body.get("schema")
    return None


def extract(spec: dict, operations: list[tuple[str, str]]) -> tuple[dict, list[str]]:
    """({"GET /api/x/{}": {"params", "request", "response"}}, operations the description does not have)."""
    templates = [(normal(path), item) for path, item in spec.get("paths", {}).items()]
    out, missing = {}, []
    for method, wanted in operations:
        exact = [item for template, item in templates if template == wanted]
        items = exact or [item for template, item in templates if matches(template, wanted)]
        ops = [item[method.lower()] | {"_shared": item.get("parameters") or []} for item in items if item.get(method.lower())]
        if not ops:
            missing.append(f"{method} {wanted}")
            continue
        entry = {"params": {}, "request": {}, "response": {}}
        for op in ops:
            for p in op["_shared"] + (op.get("parameters") or []):
                if "$ref" in p:
                    p = spec["components"]["parameters"][p["$ref"].rsplit("/", 1)[-1]]
                if p.get("in") == "query":
                    kind = next(iter(flat(spec, p.get("schema"), 0, "v").values()), "any")
                    entry["params"][p["name"]] = kind + (" required" if p.get("required") else "")
            entry["request"].update(flat(spec, _json_schema((op.get("requestBody") or {}).get("content"))))
            for code in ("200", "201"):
                entry["response"].update(flat(spec, _json_schema((op.get("responses") or {}).get(code, {}).get("content"))))
        out[f"{method} {wanted}"] = entry
    return out, missing


# ---- comparing ---------------------------------------------------------------------------------------


def compare(old: dict, new: dict) -> tuple[list[str], list[str]]:
    """(breaking, added) as readable lines."""
    breaking, added = [], []
    for endpoint, before in sorted(old.items()):
        after = new.get(endpoint)
        if after is None:
            breaking.append(f"{endpoint}: endpoint is gone")
            continue
        for part in ("params", "request", "response"):
            for field, kind in before[part].items():
                if field not in after[part]:
                    breaking.append(f"{endpoint}: {part} field '{field}' ({kind}) is gone")
                elif after[part][field] != kind:
                    breaking.append(f"{endpoint}: {part} field '{field}' was {kind}, now {after[part][field]}")
            for field, kind in after[part].items():
                if field not in before[part]:
                    if part == "params" and kind.endswith(" required"):
                        breaking.append(f"{endpoint}: new required query parameter '{field}'")
                    else:
                        added.append(f"{endpoint}: new {part} field '{field}' ({kind})")
    return breaking, added


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--cove", default=os.environ.get("COVE_URL", "http://127.0.0.1:5073"), help="Cove to read the API description from")
    ap.add_argument("--openapi", help="use a saved /openapi/v1.json instead of asking a Cove instance")
    ap.add_argument("--version", help="Cove version of the --openapi file (for the baseline)")
    ap.add_argument("--bridge", default=os.environ.get("BRIDGE_URL", "http://127.0.0.1:9997"), help="bridge for the smoke test")
    ap.add_argument("--no-smoke", action="store_true")
    ap.add_argument("--write-baseline", action="store_true", help="save this API description as the tested one")
    ap.add_argument("--verbose", action="store_true", help="list added fields too")
    args = ap.parse_args()

    if args.openapi:
        spec, version = json.load(open(args.openapi, encoding="utf-8")), args.version or "unknown"
    else:
        token = secret("COVE_TV_PAT")
        spec = fetch(args.cove, "/openapi/v1.json", token)
        version = fetch(args.cove, "/api/system/status", token).get("version") or "unknown"
    operations = used_operations()
    endpoints, missing = extract(spec, operations)

    if args.write_baseline:
        with open(BASELINE, "w", encoding="utf-8") as fh:
            json.dump({"cove_version": version, "not_in_description": missing, "endpoints": endpoints}, fh, indent=1, sort_keys=True)
            fh.write("\n")
        print(f"baseline written: Cove {version}, {len(endpoints)} of the {len(operations)} operations the bridge uses"
              + (f"; not in the API description: {', '.join(missing)}" if missing else ""))
        return 0

    baseline = json.load(open(BASELINE, encoding="utf-8"))
    breaking, added = compare(baseline["endpoints"], endpoints)
    breaking += [f"{p}: used by the bridge, not in the API description" for p in missing if p not in baseline["not_in_description"]]
    breaking += [f"{p}: used by the bridge but not in the baseline (run --write-baseline once it is tested)"
                 for p in endpoints if p not in baseline["endpoints"]]
    print(f"Cove {version} against the tested {baseline['cove_version']}: {len(baseline['endpoints'])} operations the bridge uses")
    for line in breaking:
        print("  CHANGED  " + line)
    if args.verbose:
        for line in added:
            print("  added    " + line)
    print(f"  {len(breaking)} breaking, {len(added)} additions" + ("" if args.verbose or not added else " (--verbose lists them)"))

    smoke_failed = False
    if not args.openapi and not args.no_smoke:
        print(f"smoke test of {args.bridge} (read-only):")
        run = subprocess.run([sys.executable, os.path.join(HERE, "smoke.py"), args.bridge], capture_output=True, text=True)
        tail = [line for line in run.stdout.splitlines() if line.strip()][-4:]
        print("\n".join("  " + line[:200] for line in tail))
        smoke_failed = run.returncode != 0
        if smoke_failed:
            print("  smoke test FAILED; full output: python3 tests/smoke.py " + args.bridge)
    ok = not breaking and not smoke_failed
    print("RESULT: " + ("OK. If this is a new Cove version, set TESTED_COVE in app/config.py and run --write-baseline."
                        if ok and version != baseline["cove_version"] else "OK" if ok else "CHECK the lines above before relying on the TV bridge"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
