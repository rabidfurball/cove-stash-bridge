"""Shared by the live test tools (smoke.py, compare_stash.py, cove_upgrade_check.py): reading a key by name
and a small client that talks to the bridge (or a real Stash) the way the TV app does."""
import glob
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
DOCS = "\n".join(open(f, encoding="utf-8").read() for f in sorted(glob.glob(os.path.join(HERE, "operations", "*.graphql"))))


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


class Client:
    def __init__(self, base: str, key: str, strip_client_directives: bool = False):
        self.base, self.key = base.rstrip("/"), key
        # Apollo removes its client-only @catch directive before sending; a real Stash rejects it.
        self.docs = re.sub(r"@catch\([^)]*\)", "", DOCS) if strip_client_directives else DOCS

    def run(self, operation: str, variables: dict | None = None):
        req = urllib.request.Request(
            self.base + "/graphql",
            data=json.dumps({"query": self.docs, "operationName": operation, "variables": variables or {}}).encode(),
            headers={"ApiKey": self.key, "Content-Type": "application/json", "User-Agent": "bridge-smoke"},
        )
        started = time.time()
        try:
            body = json.load(urllib.request.urlopen(req, timeout=120))
        except urllib.error.HTTPError as e:
            body = {"errors": [{"message": f"HTTP {e.code}: {e.read()[:300].decode(errors='replace')}"}]}
        return body.get("data"), body.get("errors") or [], (time.time() - started) * 1000

    def fetch(self, url: str, headers: dict | None = None, limit: int = 1 << 16):
        req = urllib.request.Request(url, headers={"ApiKey": self.key, **(headers or {})})
        started = time.time()
        try:
            r = urllib.request.urlopen(req, timeout=60)
            return r.status, dict(r.headers), r.read(limit), (time.time() - started) * 1000
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), b"", (time.time() - started) * 1000

    def query(self, text: str, variables: dict | None = None):
        """A query of one's own (not one of the app's operations). Returns (data, errors)."""
        req = urllib.request.Request(
            self.base + "/graphql", data=json.dumps({"query": text, "variables": variables or {}}).encode(),
            headers={"ApiKey": self.key, "Content-Type": "application/json", "User-Agent": "bridge-smoke"})
        try:
            body = json.load(urllib.request.urlopen(req, timeout=180))
        except urllib.error.HTTPError as e:
            body = {"errors": [{"message": f"HTTP {e.code}"}]}
        return body.get("data"), body.get("errors") or []
