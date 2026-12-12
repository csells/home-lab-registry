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
    if not success and proc.stdout and args[0] != "turns":
        raise AssertionError("Released bytes after a failed lookup")
    return proc.stdout


class ClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rows = list(map(json.loads, call("inventory").splitlines()))

    def test_inventory_and_status(self):
        status = json.loads(call("status"))
        self.assertFalse(status["pending"] or status["writer_busy"])
        self.assertTrue(status["index_matches_capture"])
        self.assertEqual(status["logical_paths"], len(self.rows))
        self.assertEqual(len({r["path"] for r in self.rows}), len(self.rows))
        self.assertTrue(all(r["current"] in r["versions"] for r in self.rows))
        print("Paths, versions and tied observations:", len(self.rows),
              sum(len(r["versions"]) for r in self.rows), sum(r["ambiguous"] for r in self.rows))

    def test_citations_and_failed_pins(self):
        tied = next(r for r in self.rows if r["ambiguous"])
        local = next(r for r in self.rows if "local" in r["versions"][r["current"]]["origins"])
        for row in (tied, local):
            for pin, version in row["versions"].items():
                single = json.loads(call("cite", row["path"], pin))["entries"][0]
                batch = json.loads(call("cite", "--stdin", payload=json.dumps(single).encode()))["entries"][0]
                self.assertTrue(single == batch)
                self.assertEqual(bool(single["url"]), "restic" in version["origins"])
        for op in ("read", "preview", "cite", "turns"):
            self.assertFalse(call(op, tied["path"], local["current"], success=False))

    def test_t3_originals_and_roles(self):
        roles = Counter()
        for row in self.rows:
            if row["identity"][1] != "t3-code" or not row["path"].endswith("/messages.jsonl"):
                continue
            args = row["path"], row["current"]
            original = call("read", *args)
            self.assertTrue(hashlib.sha256(original).hexdigest() == args[1])
            for n, (line, result) in enumerate(zip(original.splitlines(), call("turns", *args).splitlines(),
                                                    strict=True), 1):
                raw, turn = json.loads(line), json.loads(result)
                self.assertTrue(turn["text"] == json.loads(raw["payload_json"])["text"])
                self.assertTrue(turn["role"] == raw["role"])
                self.assertTrue((turn["path"], turn["pin"], turn["position"]) == (*args, n))
                roles[turn["role"]] += 1
        self.assertGreater(roles["user"], 0)
        self.assertGreater(roles["assistant"], 0)
        print("Verified native user and assistant rows:", roles["user"], roles["assistant"])

    def test_event_positions_and_empty_input(self):
        for provider, leaf in (("bb", "/events.json"), ("gas-city", "/structured.json")):
            row = next(r for r in self.rows if r["identity"][1] == provider and r["path"].endswith(leaf)
                       and 500 < r["versions"][r["current"]]["bytes"] < 2_000_000
                       and (provider != "gas-city" or r.get("messages") == 0))
            args = row["path"], row["current"]
            raw = json.loads(call("read", *args))
            turns = list(map(json.loads, call("turns", *args).splitlines()))
            if provider == "bb":
                self.assertTrue(turns)
                for turn in turns:
                    self.assertEqual(turn["seq"], raw[turn["position"] - 1]["seq"])
            else:
                self.assertFalse(raw["structured_messages"])
                self.assertFalse(turns)


if __name__ == "__main__":
    unittest.main()
