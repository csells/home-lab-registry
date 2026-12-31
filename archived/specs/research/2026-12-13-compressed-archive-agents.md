# Agent searches on the compressed archive, December 13, 2026

All four fresh agents started with the project archive and inspected
native files. Three reported using only the compressed review. One
looked elsewhere after a search failed to establish the question's
premise. The [earlier trials](2026-12-12-local-archive.md#full-answers-with-both-skills)
had tested agent behavior and compressed storage separately.

## Method

Four questions were fixed before searching. Each agent received one
question, a request for a concise answer with references, permission to
use short excerpts and a read-only constraint. They inherited no parent
conversation. The checkout instructions favor the archive. All four
confirmed that both the project search skill and BB CLI skill were
visible. Three started concurrently and the fourth started when a slot
opened. These trials measure behavior in this checkout. They cannot
establish how often agents choose the archive elsewhere.

The previous review lease had expired. A fresh disposable VM restored
the encrypted archive through December 12 at 21:50 UTC. The reader
verified 65,125 observations, 21,037 paths and 23,845 path and hash
pairs. The existing Xapian index was copied and compacted. Xapian
reported no errors and all 15,160 original locations survived. The first
test of incremental indexing failed because Recoll's top directory still
pointed to the previous mount. Correcting the staging path allowed the
writer to add 628 locations in one segment.

The normal registry route returned all 6,441 selected files across ten
providers. The base, segment, catalog and original files shared a Btrfs
volume with forced Zstd level 1 compression. The selection matched the
restored catalog. The base still contained 9,626 hidden locations that
can affect relevance. This was an import with no subsequent capture.
It did not test scheduled ingestion or a new backup of the staging VM.

## Observed behavior

| Question | Local searches | Analysis commands | Pinned reads | Result |
| --- | ---: | ---: | ---: | --- |
| Speech recognition experiments and migration | 9 | 20 | 0 | Distinguished failed experiments from the working migration. |
| Article delivery to an e-reader | 7 | 14 | 2 | Found a novel request. Kept the article premise unverified. |
| Media server backup and recovery | 6 | 17 | 0 | Located the restore log, both database checks and isolated startup. |
| Devices actually tried with remote BB | 5 | 20 | 0 | Distinguished firsthand mobile tests from feature comparisons and checked a mirrored record. |

Private operator measurements counted commands by agent. Analysis
includes failed commands and excludes inventory and citation resolution.
All 27 local searches succeeded. Median operator time was 0.43 seconds
and the slowest was 8.72 seconds. This excludes client discovery and
agent reasoning. There was no matched uncompressed timing control.

Filesystem access events confirmed reads during analysis. Concurrent
scans prevent exact attribution of every file. A scan touching a file
does not establish that the model understood its contents. Independent
checks resolved all 11 archive references and recomputed every SHA-256
from the native files. Selected messages and tool outputs supported
each answer's main positive claim. Nine references pointed to BB exports
and two to Codex. Cross-provider discovery still yielded predominantly
BB evidence. Negative claims and complete recall remain unproven.

Outside lookups come from agent reports. The e-reader agent checked
production archive search, local transcripts and BB thread titles.
None supplied the missing confirmation. A separate skill's delivery
note recorded success for a novel. The original reply and the proposed
article delivery remained unverified. This is an evidence gap with an
unknown cause. The test cannot distinguish an absent conversation from
an uncollected or undiscovered one.

## Changes worth testing

- Two agents interpreted `index_matches_capture: false` as a reason to
  check for stale results. Distinguish an import without a capture from
  a known mismatch. Report the verified selection and its cutoff.
- Three agents recovered from parser errors. Two encountered list-valued
  tool outputs and one encountered a missing message field. Show guarded
  examples for native records, including nested titles and user messages.
  Keep native files authoritative.
- Evaluate on new questions after each change. Track evidence present
  only outside BB and distinguish useful fallback from a repeated lookup.
  Include search latency during broad scans.
