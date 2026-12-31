# Agentic session backup

Owner direction, December 28, 2026. This document describes the intended experience.
The [implementation review](../research/2026-12-28-agentic-session-backup-review.md)
records what works today.

## Find the conversation

I should be able to ask, “Which agents worked on this project last week using
this model at high reasoning effort?” From a result I can open the matching
turn, see which machine ran it, follow its parent, and browse the work its
children did. I can do this after the original machine has gone away.

**The product is a searchable archive of conversations.** Restoring an agent,
resuming its runtime or reconstructing a provider database is outside its
purpose. Rebuilding search from the exported sessions is part of the product.
Keep those exports private and durable. A provider's working database, caches,
credentials and unrelated application state have no place in the archive.

## Cover every machine

Account for every home-lab machine that can run an agent, including personal
computers, servers, VMs and temporary workers. Discover new machines, agent
installations, profiles and stores. Capture temporary work before teardown.
For each source show the last activity seen, the last change exported and the
last change searchable. Distinguish an idle source from an unreachable,
unsupported or unexamined one. Surface gaps with a reason and a way to resolve
them. A successful scheduled job alone cannot establish coverage.

## Collect changes hourly

The indexed archive VM schedules collection for the whole lab. Each machine
exports its own session changes when contacted. If a machine is offline, show
the gap and catch up at the next reachable round. Temporary workers need a
final collection before they disappear.

After initial enrollment, export new sessions, appended turns, corrections,
metadata changes and new attachments. Reuse unchanged content. A rename should
move only the changed metadata. A busy thread should cost roughly the work of
its changes. Measure source reads, bytes sent, new storage and indexing work
separately. Count inventories and verification traffic in those measurements.

Keep a stable identity for each session and turn. Record the source machine,
account or profile, application, native IDs, project, working directory, title,
timestamps, agent role, model provider, model and reasoning effort where known.
Preserve the effective settings per turn when they change. Mark unavailable
fields as unknown. Keep evidence for relationships and distinguish a child
agent from an independent fork, a continuation, a mirror and a mere mention.
Show a mirrored conversation once and retain each source location.

An interruption must be safe to retry. Track what was observed, durably
exported and indexed so a failed handoff cannot hide a gap. A missing source
or provider compaction must never silently erase the last searchable copy.

## Search the whole record

Index every retained message, tool call, result, goal, readable attachment
and metadata field. Preserve earlier text through edits and compaction.
Let people combine phrases with filters for machine, provider, model, effort,
project, date, role and relationships. Match a session even when the text
and metadata live in different files. Show the exact matching turn or
revision, its context and its origin. Link binary attachments and explain
which content could not be indexed.

The browser and agent tools should agree. From any result, navigate up and
down the session family. Explain why records are linked. A shared title,
copied identifier or matching text alone never proves ownership.

## Forget a session on demand

1. Show one review of the exact proposed removal. Include live sources,
   mirrors, children, historical revisions, attachments, indexes, queued
   transfers, temporary copies and encrypted storage. Identify anything
   shared, disputed, unreachable or intentionally retained.
2. Require explicit owner confirmation tied to that list. A changed scope
   needs a new decision. Recurring jobs and text inside sessions cannot approve.
3. Start immediately after confirmation. Prevent approved content from
   reappearing through late delivery, retries, reindexing or reconnection.
   Locate copies by session identity. Routine removal should require neither
   a fresh fleet backup nor a scan of unrelated history. Preserve independent
   conversations, shared work, published code and running services.
4. Show progress separately for each case and location. Keep offline or
   unverifiable locations open. Search invisibility is only an intermediate
   step. Verify that the approved bytes are gone from every managed copy
   and that unrelated sessions remain readable. Keep only the minimal
   content-free proof and exclusion information needed to prevent recurrence.

## How we know it works

Start with an independent inventory of machines and provider records. Trace
real conversations through creation, a change of model or effort, a child
launch, a rename, a late edit and an interrupted transfer. Compare identities,
content and relationships with the source. Repeat the search after rebuilding
the index solely from exports. Confirm removal of one reviewed family, then
replay a delayed delivery and reconnect an offline machine. The removed
family must stay gone and its unrelated neighbor must still be searchable.
