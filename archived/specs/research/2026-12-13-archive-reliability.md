# Direct file access and archive reliability

On December 13 the disposable review served the existing index over a
Btrfs volume with transparent Zstandard compression. The review held
imports through December 12 at 21:50 UTC. It had no subsequent local
capture. Tests that changed files used isolated copies of archived
inputs on the same guest. The stable archive was unchanged.

## Search and read

The [client](../../.bb/skills/agent-home-lab-search/scripts/archive.py)
returns a relative filename first in each local hit. An agent can pass
it to `exec rg`, `exec sed` or an ordinary script. Both commands worked on
the top result of a ranked search. The client retains the logical path,
pin and dashboard link for exact reads and citations.

- All 6,441 indexed filenames pointed to the objects identified by
  their pins. Two selected earlier revisions in the history tree.
- The read-only account verified all 21,547 object digests and checked
  permissions, previews and rejected bindings. The inventory contained
  21,037 paths and 23,845 versions, including 15 paths with tied observations.
- All six [client checks](../../backup/qualify_archive_client.py) passed.
  Three of ten providers appeared on the first unfiltered page. For each
  of the ten, a file opened directly and a pinned read matched the same
  digest. The import-only run used retained versions for citation checks.
  Local-only citations remain part of the test on a populated writer.

## Recovery and unattended operation

| Exercise | Observed result |
| --- | --- |
| Change a real prompt history's timestamps throughout capture while preserving its bytes | The monitor recorded one deferred input. The next capture supplied the same digest and cleared the warning. The next quiet capture sent zero files. A separate regression exercised a SQLite database with its write-ahead log. |
| Interrupt collection and publication at seven points | The next writer removed abandoned collection scratch and resumed verified pending receipts. It rejected a stale locator and missing or changed objects. |
| Fill private 96 MiB temporary storage | A daily run reclaimed abandoned segment space before enforcing the reserve. Exhaustion during publication left the previous view readable. The retry used the same receipt. |
| Request an unavailable input with and without a reserve | The writer reported the step, code location, exception class and exit status. Neither the private filename nor the source directory appeared. |
| Restore a sample and take its original directory offline | The restored archive passed a scrub. Two subsequent native revisions forced repacking of 245 and 244 locations. All 244 prompt histories retained their pins across both updates. Search returned 247 files throughout. The final retry repacked zero locations. |
| Read during the gap between capture and indexing | Both previous filenames resolved through history. After indexing, the current filenames matched the new hashes. |
| Submit one labeled alert for missing backup and restore evidence | The registered controller relayed the message. Inbox metadata matched the sender, recipient, exact subject and time two seconds later. The message ID changed in transit. A repeat was suppressed. |

The writer and reader accounts together ran all 62 tests across the two
Python suites. Regressions cover an empty native stream followed by
nonempty content, independent incident recurrence, rejection, uncertain
delivery and failed probes. The delivery drill used the staging relay.
The offline drill used the local checkpoint stream on the same guest.
The disposable VM remains excluded from backup. Permanent credentials,
scheduled operation across restarts and independent encrypted recovery
remain open in [plan 0013](../plans/0013-local-agent-archive.md).
