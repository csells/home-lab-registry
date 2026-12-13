# Archive-wide coverage

## Producer census

Choose the population before counting. Use `exec` to scan the local archive in one invocation. The file tree includes assets, rendered copies, raw streams, renamed paths and older layouts. The index selects the latest searchable members. The manifest includes **every observation**, including repeats.

```sh
client=.bb/skills/agent-home-lab-search/scripts/archive.py
python3 "$client" exec python3 - <<'PY'
from collections import Counter
import json
paths, versions = set(), set()
observations = Counter()
with open("manifest.jsonl") as stream:
    for line in stream:
        r = json.loads(line)
        observations[r["origin"]] += 1
        # For the production import alone, skip rows where origin is local here.
        paths.add(r["path"])
        versions.add((r["path"], r["hash"]))
print(observations, len(paths), len(versions))
print(Counter(tuple(p.split("/")[1:3]) for p in paths))
PY
```

Each line includes `path`, `hash`, `bytes`, `stamp`, `origin`, `snapshot` and `member`. The stamp is observation time. A directory date is a session start or `unknown-start`. Check timestamps inside the relevant turns, including sessions started before the requested period. Keep review-only observations separate where it matters. Original prompt aggregates live under `sources/<digest>/history.jsonl`. Avoid counting their projected records twice.

Group by machine, provider and session identity when counting sessions. A singleton filename and a later directory can represent the same ID. Check identity across mirrors and projections before combining conversations. Deduplicate repeated captures and overlapping messages on evidence. Large files can exceed a gigabyte. Stream records, bound output and check parsing failures. For a broad question, inspect less common producers too, trace aliases and account for unresolved records. Keep a short record of which producers you actually examined, including those where you found no usable evidence. A file inventory by itself cannot show what the sessions contain. Prefer direct evidence from the conversation where work happened, even if another provider recaps it. If sampling, describe the selection and what it might miss.

For an index census, page `search 'mime:*'` using `--offset` plus the number of results already returned. Check unique paths against the total. Compare the search response's `providers` with `inventory --summary`. A provider can have native files outside the index, or an indexed file with no requests. Inspect relevant hits beyond the first page without changing the search terms.

```sh
python3 "$client" search "$query" | jq '{total, providers}'
# Use a key from providers and page this subset independently.
python3 "$client" search "$query" --provider "$provider"
```

For a negative finding, describe the actual search and scan scope, known capture gaps and relevant time boundaries. When a request appears elsewhere as a quote, check whether the second file records it as a request, a tool result or a recap. Compare event times and surrounding context before counting it again.

## Finding evidence in large files

Use a fixed string to locate candidate files first. Apply expensive expressions only to those candidates. In particular, a wildcard on either side of a word can be expensive on long JSON lines. Work on the VM in a single invocation and inspect bounded windows around matches. This example returns the first match per file for an ASCII term. Adjust the roots and filters to fit your question.

```sh
python3 "$client" exec python3 - 'your phrase' <<'PYTHON'
import mmap, os, re, subprocess, sys
term = sys.argv[1]
match = re.compile(re.escape(term.encode()), re.I)
cmd = ['rg', '--hidden', '--no-ignore', '-il0F', '--', term,
       'agent-sessions', 'history', 'sources']
scan = subprocess.run(cmd, stdout=subprocess.PIPE)
if scan.returncode not in (0, 1):
    raise SystemExit(scan.returncode)
paths = [os.fsdecode(p) for p in scan.stdout.split(b'\0') if p]
print(len(paths), 'candidate files')
for path in paths[:10]:
    with open(path, 'rb') as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as data:
        hit = match.search(data)
        if hit:
            print(path, hit.start(), data[max(0, hit.start()-80):hit.end()+80].decode(errors='replace'))
PYTHON
```

Ripgrep can skip binary content. The example samples ten files and can include duplicates. For a complete count, inspect all in-scope records with an appropriate parser. Check both single files and directory layouts using actual manifest paths.

## Finding original turns

For questions about the origin or evolution of a decision, start with matching files across producers. Use `exec rg -il -F` to narrow a broad set cheaply. A whole-file match can come from tool output or copied instructions. Inspect a record's keys, then filter by speaker and evidence type. Preserve dates, exact paths and event or line numbers. Compare the wording with preceding requests, approvals and subsequent reports. Distinguish an agent reporting success from direct verification.

* In BB event arrays, `client/turn/requested` often carries the request in `data.input`. Check the initiator and source for relayed messages. Completed items can include replies, tool results and answers to clarification questions. Use the event's `seq` and `createdAt`.
* For native streams, inspect the role and record type. In Codex, try user message events and user-role response items. In Claude Code, inspect user message content and separate tool results. Different formats can preserve the same turn.
* When the candidate set is large, scan on the archive VM and print only bounded excerpts of matching turns. Keep unresolved layouts and parse failures visible. The earliest retained example shows the idea existed by that date. An earlier conversation may be missing.

## Working with unfamiliar producers

These are observed starting points. Check each file's actual shape. Inventory records, copied policy text and approval reviewers can repeat a conversation without being a new user request. A thread's metadata, events and attachments can change independently. Use their own pins and join on session identity. Choosing the largest version can miss a later rewrite.

| Source | Where to look |
| --- | --- |
| BB | Search points to `events.json`. Use `transcript.md` as a readable companion. `createdAt` can be integer milliseconds. Inspect the keys of `thread.json` before relying on optional fields. |
| Codex | Inspect `rollout.jsonl` or a singleton stream for native messages. In projections, check `table`, `row` and the embedded `item_json`. Distinguish an approval reviewer's copy of a request from the original conversation. |
| Claude Code | Check singletons, `session.jsonl`, `transcript.jsonl` and subagents. A `prompt-history.jsonl` record with `display` may be all that survived. |
| Goose | Read the session JSONL and check identity in `session.json`. Check request logs when tool payloads or omissions matter. |
| Gas City and worker records | Inspect `structured.json` for `structured_messages` and history continuity. A transcript descriptor may contain only metadata. Recorder `records.jsonl` rows can contain a separate question and answer. |
| T3 Code | In `messages.jsonl`, check `role` and `created_at`. Decode `payload_json` and check `createdBy` and `creationSource` before attributing messages. Thread metadata and checkpoints can share the directory. |
| Pi, Spork and VS Code | Check Pi's `message.role` and `message.content`, Spork role/content arrays and VS Code's `requests`. Compare rendered views against native records before combining counts. |
