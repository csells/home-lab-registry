# Why the archive index grows, and what to do about it

Measured on December 25 UTC against the production corpus: 7,487 indexed
files, 7,208 distinct, 26.7 GB. Comparisons ran on a disposable guest that
has since been deleted. Production was only read.

## Causes

1. **Growing sessions are indexed again from the first byte.** The eight
   receipts from December 14 to 24 indexed 42.0 GB of changed files for about
   7.7 GB of new content. One session is 2.3 GB. Ten files hold 9.3 GB.
2. **One replaced file rebuilds its whole segment.** `partition_segments`
   drops a segment when any member is obsolete, and `prepare_segments` indexes
   the survivors again. That added 16.3 GB. Together the updates issued about
   2 TB of index writes.
3. **Published segments are never compacted.** `build_segment` publishes what
   `recollindex` leaves behind. A 1.9 GB sample took 4.63 GB before
   `xapian-compact` and 1.99 GB after. The current segments total 19 GB.
4. **Most of the indexed bytes are not text anyone searches for.**

| Content | Share of input |
| --- | ---: |
| Images and other base64 | 31% |
| Tool calls and output | 28% |
| JSON framing, identifiers and short strings | 18% |
| Encrypted reasoning | 10% |
| Conversation text | 4% |
| Settings, prompts and other text | 4% |
| Text in compaction replays | 3% |
| One file not classified | 3% |

Codex writes its whole retained history, images included, into the session at
each compaction. Those records are 20% of the input, counted across the rows
above. Upstream reports: [41806](https://github.com/openai/codex/issues/41806),
[33735](https://github.com/openai/codex/issues/33735) and
[40323](https://github.com/openai/codex/issues/40323), all open.

## Alternatives on the same corpus

"Cleaned" keeps every distinct readable string once per file, including tool
output. It drops base64, encrypted fields, compaction replays and framing:
7.1 GB. "Conversation" keeps only what people and agents said: 0.55 GB.

"Findable" is the share of production's top ten results that the candidate
also returns anywhere, over 112 distinct queries agents really ran. It
measures agreement with today's search, not relevance.

| Index | Size | Build | Findable |
| --- | ---: | ---: | ---: |
| Production: Recoll, native files | 37.5 GB | incremental | baseline |
| Recoll, cleaned, compacted | 4.6 GB | 13 min plus compaction | 99.8% |
| Tantivy, cleaned, with positions | 2.0 GB | 69 s | 99.8% |
| Tantivy, cleaned, no phrase search | 0.3 GB | 48 s | not run |
| Tantivy, conversation only | 0.17 GB | 7 s | 68% |

About two thirds of the distinct queries contain a quoted phrase, so positions
are required. Adding 173 MB of cleaned text, about one day, to the Tantivy
index took 2 seconds and wrote 52 MB. Top-ten overlap with production was
66% for Tantivy and 67% for cleaned Recoll, so ranking changes either way.

The latest change to each Codex and Claude file in the last four receipts
was a pure append: 31 of 31 kept the previous version as an exact prefix. BB
exports are rewritten JSON arrays and need an event identity instead.

## Projects reviewed

- [Pond](https://github.com/tenequm/pond) 0.22.1, Apache-2.0. Imported the
  Codex and Claude files, 22 GB, into about 17 GiB. It indexes
  [conversation text only, without phrase positions](https://github.com/tenequm/pond/blob/main/docs/spec.md),
  has no BB adapter, and stores its own model instead of the native files.
- [deja-vu](https://github.com/vshulcz/deja-vu), MIT. Reads appended tails,
  skips replayed history, labels tool output by role, and merges small
  overlays only when they are large enough to be worth it.
- [cass](https://github.com/Dicklesworthstone/coding_agent_session_search).
  Keys messages by conversation and position, so appends add only new rows.
  Its license rider excludes OpenAI, Anthropic and parties acting for them.
- [Tantivy](https://github.com/quickwit-oss/tantivy), MIT. A Rust search
  library with segment merging built in.

## Recommendation

Keep the native files and pins as they are. Clean the text before indexing
and compact each segment before publishing it, staying on Recoll. Then
consider replacing Recoll with Tantivy fed from appended tails, which would
retire the segment, fold and compaction code.

The object store has a related cost: 95 GB of distinct versions, of which
the newest copy of each file is 32 GB.
