"""Read-only operator acceptance against the real local archive. Emit counts only."""
from collections import Counter
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import unittest

CLIENT = Path(__file__).resolve().parents[1] / ".bb/skills/agent-home-lab-search/scripts/archive.py"


def call(*args, payload=None, success=True):
    proc = subprocess.run([sys.executable, "-B", str(CLIENT), *args], input=payload, capture_output=True)
    if success != (proc.returncode == 0):
        raise AssertionError(f"Unexpected {args[0]} exit {proc.returncode}")
    if not success and proc.stdout:
        raise AssertionError("Released bytes after a failed lookup")
    return proc.stdout


class ClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.status = json.loads(call("status"))
        cls.rows = list(map(json.loads, call("inventory").splitlines()))

    def test_inventory_and_status(self):
        status = self.status
        self.assertFalse(status["pending"] or status["writer_busy"])
        self.assertTrue(status["index_matches_capture"])
        self.assertEqual(status["logical_paths"], len(self.rows))
        self.assertEqual(len({r["path"] for r in self.rows}), len(self.rows))
        self.assertTrue(all(r["current"] in r["versions"] for r in self.rows))
        print("Paths, versions and tied observations:", len(self.rows),
              sum(len(r["versions"]) for r in self.rows), sum(r["ambiguous"] for r in self.rows))

    def test_citations_and_failed_pins(self):
        tied = next(r for r in self.rows if r["ambiguous"])
        local = next(r for r in self.rows if r["versions"][r["current"]]["origins"] == ["local"])
        for row in (tied, local):
            for pin, version in row["versions"].items():
                single = json.loads(call("cite", row["path"], pin))["entries"][0]
                batch = json.loads(call("cite", "--stdin", payload=json.dumps(single).encode()))["entries"][0]
                self.assertTrue(single == batch)
                on_dashboard = self.status["archive"] == "local-production" or "restic" in version["origins"]
                self.assertEqual(bool(single["url"]), on_dashboard)
        for op in ("read", "preview", "cite"):
            self.assertFalse(call(op, tied["path"], local["current"], success=False))

    def test_t3_originals_and_roles(self):
        roles = Counter()
        for row in self.rows:
            if row["identity"][1] != "t3-code" or not row["path"].endswith("/messages.jsonl"):
                continue
            args = row["path"], row["current"]
            original = call("read", *args)
            self.assertTrue(hashlib.sha256(original).hexdigest() == args[1])
            for line in original.splitlines():
                raw = json.loads(line)
                payload = json.loads(raw["payload_json"])
                roles[raw["role"], payload["createdBy"]] += 1
        self.assertGreater(roles["user", "user"], 0)
        self.assertGreater(roles["user", "agent"], 0)
        print("Verified native user-role rows by human and agent:",
              roles["user", "user"], roles["user", "agent"])

    def test_sidecar_and_ranked_read(self):
        sidecar = next(r for r in self.rows if r["path"].endswith("/thread.json"))
        raw = call("read", sidecar["path"], sidecar["current"])
        self.assertEqual(hashlib.sha256(raw).hexdigest(), sidecar["current"])
        result = json.loads(call("search", "YouTube"))
        entries = result["entries"]
        self.assertGreater(result["total"], len(entries))
        self.assertNotEqual([r["path"] for r in entries], sorted(r["path"] for r in entries))
        small = min(entries, key=lambda r: r["bytes"])
        data = call("read", small["path"], small["pin"])
        self.assertEqual(hashlib.sha256(data).hexdigest(), small["pin"])
        self.assertEqual(len(data), small["bytes"])
        print("Verified ranked first page, pinned result and unindexed sidecar")


if __name__ == "__main__":
    unittest.main()
