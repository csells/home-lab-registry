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
        if status["capture"] is None:
            self.assertIsNone(status["index_matches_capture"])
            self.assertIn("imported", status["last_observed"])
            self.assertGreater(status["indexed_files"], 0)
        else:
            self.assertTrue(status["index_matches_capture"])
        self.assertEqual(status["logical_paths"], len(self.rows))
        self.assertEqual(len({r["path"] for r in self.rows}), len(self.rows))
        self.assertTrue(all(r["current"] in r["versions"] for r in self.rows))
        roots = json.loads(call("list", "/"))["entries"]
        self.assertEqual({r["name"] for r in roots}, {r["identity"][0] for r in self.rows})
        self.assertEqual(call("exec", "id", "-un").strip(), b"archive-reader")
        call("exec", "test", "!", "-w", "manifest.jsonl")
        print("Paths, versions and tied observations:", len(self.rows),
              sum(len(r["versions"]) for r in self.rows), sum(r["ambiguous"] for r in self.rows))

    def test_citations_and_failed_pins(self):
        tied = next(r for r in self.rows if r["ambiguous"])
        # Exercise a local-only pin when a capture exists. On an import
        # use a different retained file for the wrong-path checks.
        other = next(r for r in self.rows if r["current"] not in tied["versions"] and
                     (not self.status["capture"] or r["versions"][r["current"]]["origins"] == ["local"]))
        for row in (tied, other):
            for pin, version in row["versions"].items():
                single = json.loads(call("cite", row["path"], pin))["entries"][0]
                batch = json.loads(call("cite", "--stdin", payload=json.dumps(single).encode()))["entries"][0]
                self.assertTrue(single == batch)
                on_dashboard = self.status["archive"] == "local-production" or "restic" in version["origins"]
                self.assertEqual(bool(single["url"]), on_dashboard)
        for op in ("read", "preview", "cite"):
            self.assertFalse(call(op, tied["path"], other["current"], success=False))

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
        self.assertEqual(call("exec", "sha256sum", "--", small["file"]).split()[0].decode(), small["pin"])
        data = call("read", small["path"], small["pin"])
        self.assertEqual(hashlib.sha256(data).hexdigest(), small["pin"])
        self.assertEqual(len(data), small["bytes"])
        print("Verified ranked first page, pinned result and unindexed sidecar")

    def test_provider_search_and_native_reads(self):
        result = json.loads(call("search", "mime:*"))
        counts = result["providers"]
        first = {entry["path"].split("/")[2] for entry in result["entries"]}
        self.assertEqual(sum(counts.values()), result["total"])
        self.assertGreater(len(counts), 1)
        self.assertTrue(first <= counts.keys())
        for provider in counts:
            scoped = json.loads(call("search", "mime:*", "--provider", provider))
            self.assertEqual(scoped["providers"], counts)
            self.assertEqual(scoped["total"], counts[provider])
            self.assertEqual(scoped["provider"], provider)
            self.assertEqual({e["path"].split("/")[2] for e in scoped["entries"]}, {provider})
            hit = min(scoped["entries"], key=lambda e: e["bytes"])
            self.assertEqual(call("exec", "sha256sum", "--", hit["file"]).split()[0].decode(), hit["pin"])
            raw = call("read", hit["path"], hit["pin"])
            self.assertEqual(hashlib.sha256(raw).hexdigest(), hit["pin"])
        print("Providers on page one, verified overall and beyond page one:",
              len(first), len(counts), len(counts.keys() - first))

    def test_short_pages_keep_query_scope(self):
        for query in ("project", "home lab"):
            full = json.loads(call("search", query))
            self.assertGreater(len(full["entries"]), 50)
            first = json.loads(call("search", query, "--limit", "50"))
            self.assertEqual(first["next_offset"], 50)
            self.assertEqual(first["providers"], full["providers"])
            self.assertEqual(first["total"], full["total"])
            self.assertEqual(first["entries"], full["entries"][:50])
            provider = full["entries"][0]["path"].split("/")[2]
            page = json.loads(call("search", query, "--limit", "1", "--provider", provider))
            self.assertEqual(page["entries"], full["entries"][:1])
            self.assertEqual(page["total"], full["providers"][provider])
            end = json.loads(call("search", query, "--limit", "1", "--offset", str(full["total"])))
            self.assertIsNone(end["next_offset"])
            self.assertEqual(end["entries"], [])
        call("search", query, "--limit", "0", success=False)


if __name__ == "__main__":
    unittest.main()
