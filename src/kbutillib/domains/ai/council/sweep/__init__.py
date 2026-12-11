"""The council tuning sweep: models x prompts, scored against the gold pilots.

The study this serves is described in
``Science/runs/ontology-harmonization/gold/pilots-v0/DESIGN-council-tuning-sweep.snapshot-2026-12-07.md``.
This package is its PREREQUISITE half -- the material and the measurement, as
distinct from the arms themselves, which are council runs driven by config:

* :mod:`.ids` -- namespace normalisation for the three query types.  Read it
  before anything else: the ``EC:`` prefix mismatch it fixes scores 0 of 300
  gold ECs as absent, and the failure is indistinguishable from a bad prompt.
* :mod:`.gold` -- the frozen pilot sets, hash-verified on every load, with
  ``test_500.tsv`` refused in CODE unless a caller unlocks it with a written
  reason.
* :mod:`.ontology` -- the GO ancestor DAG (derived from the same
  ``go-candidates.jsonl`` the GO menus retrieve from, so menus and scorer share
  one ontology vintage) and EC depth arithmetic.
* :mod:`.score_types` -- exact and partial credit for EC, GO and reactions;
  recall@k and MRR; decline-aware accuracy; McNemar and the paired bootstrap
  reused from :mod:`..go_tuning.score`.

Importing this package pulls in nothing: the modules reach a Dropbox path, a
51 MB ontology file and the council store respectively, so they are imported
by name, exactly as :mod:`..go_tuning` does and for the same reason.
"""

from __future__ import annotations

__all__: list = []
