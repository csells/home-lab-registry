"""Reconcile private evidence without trusting an earlier aggregate total."""
from contextlib import ExitStack
import json
from pathlib import Path
import sys

import checkpoint_batches as batches
import checkpoint_codex as codex
import checkpoint_daily as daily
from checkpoint_proofs import compare, read
from drive_inventory import require


def reconcile(folder, *, evidence=None):
    def data(name):
        return batches.decode((folder / name).read_bytes())

    request, baseline = data("batch"), data("dailyBaseline")
    checkpoint = request["checkpoint"]
    with ExitStack() as stack:
        def open_evidence(name):
            return stack.enter_context((folder / name).open("rb"))

        def inputs():
            return (open_evidence("published"), open_evidence("archived"), open_evidence("direct1015"),
                    checkpoint, open_evidence("dailyVerified"), baseline)

        summary, _, gaps, declarations = daily.reconcile(*inputs())
        _, imported = read(open_evidence("published"))
        _, history = read(open_evidence("archived"))
        _, direct = read(open_evidence("direct1015"))
        sizes = {h: n for _, _, h, n, _ in imported | direct}
        historical = {r[2] for r in history}
        imported_pins = {r[2] for r in imported}
        local = (gaps & imported_pins) - historical
        direct_only = gaps - imported_pins
        scope = compare(open_evidence("published"), open_evidence("archived"), checkpoint, select=request["select"])
        journal = batches.verified(scope, open_evidence("journal"))
        prior = batches.deferred(scope, request)
        legacy = {h for values in scope["scope"].values() for h, _ in values.values()}
        require(legacy <= gaps & historical and not legacy & (direct_only | local))
        require(journal.keys().isdisjoint(prior) and journal.keys() | prior == legacy)
        _, policy, primary = daily.projections(*inputs())
        completed, matches = daily.verified(primary, policy, open_evidence("projectionJournal"))
        require(completed == primary.keys())
        _, _, fallback = daily.projections(*inputs(), primary=open_evidence("projectionJournal"))
        completed, additional = daily.verified(fallback, policy, open_evidence("alternativeJournal"))
        require(completed == fallback.keys() and not matches.keys() & additional.keys())
        projected = matches.keys() | additional.keys()
        require(projected <= local | direct_only)
        remaining = (local | direct_only) - projected
        indexes, spans = codex.targets(data("codexScope2"), imported | direct, remaining)
        recovered = codex.verify(map(batches.decode, open_evidence("codexReadback")), policy,
                                 declarations, indexes, spans)
        require(recovered.keys() <= remaining)
        require(all(sizes[h] == n for h, n in recovered.items()))
        remaining -= recovered.keys()

    def measure(pins):
        return dict(objects=len(pins), bytes=sum(sizes[h] for h in pins))

    # The prior attachment, catalog and aggregate checks have separate
    # custody. Keep those out of this journal's independent subtotal.
    separate = gaps - (local | direct_only | journal.keys())
    witnessed = journal.keys() | projected | recovered.keys()
    require(witnessed.isdisjoint(separate | remaining) and witnessed | separate | remaining == gaps)
    summary.update(legacy_journal=measure(journal), separate_evidence=measure(separate),
                   same_path=measure(projected), codex=measure(recovered),
                   witnessed=measure(witnessed), remaining=measure(remaining),
                   remaining_local=measure(remaining & local), remaining_direct=measure(remaining & direct_only))
    if evidence is not None:
        require(not evidence)
        evidence.update(policy=policy, baseline=sizes, witnessed=witnessed, separate=separate,
                        declarations=declarations)
    return summary, {h: sizes[h] for h in remaining}


if __name__ == "__main__":
    try:
        print(json.dumps(reconcile(Path(sys.argv[1]))[0], sort_keys=True))
    except Exception as exc:
        sys.exit(f"Reconciliation refused ({type(exc).__name__})")
