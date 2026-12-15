# Template-targeted reaction matcher: biochem crash fix and iML1515 evaluation

2026-12-15. KBUtilLib, branch `wip`. Deterministic code only: no LLM calls. Nothing was written to any workspace or to the E1 arc.

The evaluation outputs are in `agent-io/research/2026-12-15-template-targeted-reaction-matcher/`:

| File | Contents |
|---|---|
| `iML1515-template-matcher-summary.json` | Every number in this report, plus the scoring table used |
| `iML1515-template-alternatives-top1.json` | All 516 reactions whose top-1 is a template alternative, with reasons |
| `iML1515-e1-disagreements.json` | The 105 reactions where our top-1 is not E1's equation candidate |
| `iML1515-template-candidates-full-top5.tsv` | Top 5 candidates per reaction, full mode |

The three complete top-25 TSVs (about 20 MB each, one per mode) were not committed. To regenerate them (about 2.5 min):

```bash
python scripts/template_matcher_eval.py --model ~/Dropbox/Projects/ModelSEEDpy/examples/iML1515.json \
  --template-ref NewKBaseModelTemplates/GramNegModelTemplateV6/4 \
  --e1-tsv ~/Dropbox/Science/runs/ontology-modeling-paper/arcs/publishedmodel-template-mapping/build/iML1515-equation-match.tsv \
  --out <dir>
```

## Part 1: the `'str' object has no attribute 'is_obsolete'` crash

**Pin.** `pyproject.toml` pins `modelseedpy @ git+https://github.com/cshenry/ModelSEEDpy.git@edafdb1b…`. This laptop runs an editable `~/Dropbox/Projects/ModelSEEDpy` (branch `wip`, 06df31d). In `modelseed_biochem.py` it differs from the pin only in `get(path=…)` and in an `annotation["modelseed"]` link, so it is not a factor in the crash.

**Cause.** `modelseedpy.biochem.from_local(path)` returns two different shapes, depending on how the ModelSEEDDatabase checkout is laid out:

- **Sharded checkout** (`Biochemistry/compound_00.tsv`, …): returns a `ModelSEEDDatabase` whose `.compounds` and `.reactions` are cobra `DictList`s of objects.
- **Flat checkout** (`compounds.tsv`): goes through `from_local_old` and returns a `ModelSEEDBiochem` whose `.compounds` and `.reactions` are dicts of row dicts.

`identifier_hash` and the other index builders iterate `biochem_db.compounds`. On a dict this yields the string keys, so `cpd.is_obsolete` raises. The crash does not reproduce on primary-laptop, because the local checkout is sharded. It happens on hosts that have a flat checkout, which is the E1 host's case. The test fixture reproduces it from the dict-of-dicts shape.

**Fix (adapt once at load).** The fix is in `src/kbutillib/domains/biochem/ms_biochem_utils.py`:

- `adapt_biochem_db(db)` wraps a dict-of-dicts database in `AdaptedBiochemDB`. It turns each row into an object with the attributes the code reads: `id`, `name`, `formula`, `charge`, `is_obsolete`, `names`, `annotation` (a dict of sets), `metabolites`, `lower_bound`/`upper_bound`, `linked_reactions` and `build_reaction_string`. Aliases, EC numbers and structures come from the database's side tables (`compound_aliases`, `reaction_aliases`, `reaction_ecs`, `compound_structures`).
- Every other attribute is forwarded to the wrapped database.
- On the `DictList` shape the call does nothing.
- It is applied in `_ensure_database_available`, not inside `load_modelseed_biochem`. `tests/modeling/test_recon_env_init.py` asserts that the loader returns the database unchanged.

No `.values()` calls were added anywhere.

**Duplicate methods.** The "twice-defined" methods were not overrides inside one class. An AST check found no method name defined twice in the same class, in either file. They were full copies of the method bodies in two classes, and both copies were live: the legacy `MSBiochemUtils` (inherits `SharedEnvUtils`) and the composition class `MSBiochemUtilsImpl`. The Impl copies reached the database through `_legacy = MSBiochemUtils.__new__(…)` hacks.

What changed:

- **One definition each.** `MSBiochemUtilsImpl` now takes these from `MSBiochemUtils` by class attribute, so each has a single definition:
  - Indexes: `identifier_hash`, `rxn_identifier_hash`, `rxn_stoichiometry_hash`, `structure_hash`, `element_hashes`.
  - String and formula helpers: `_standardize_string`, `_parse_formula`, `normalize_compound_name`, `normalize_and_search_compound`, `parse_formula`.
  - Database and search: `_ensure_database_available`, `biochem_db`, `update_database`, `search_reactions`, `get_database_statistics`.
  - Reaction helpers: `reaction_to_string`, `reaction_id_to_msid`, `reaction_to_msid`, `reaction_directionality_from_bounds`, `reaction_biochem_directionality`, `build_model_metabolite_index`.
  - Water, proton and balance checks: `is_water`, `is_proton`, `find_proton_in_compartment`, `check_reaction_balance`, `can_fix_with_protons`.
- **Which copy was kept.** The bodies were the same apart from the points listed below. I kept the legacy copy, because it is the one other mixins inherit.
- **Thin wrappers.** `search_compounds`, `get_compound_by_id` and `get_reaction_by_id` stay as wrappers on Impl, because they carry the capability decorator.
- **`_parse_id` kept separate on purpose.** The Impl version is the canonical `model_helpers._parse_id`: it normalizes compartments and returns index `None`. The legacy version is the old KBase-flavoured parser. Merging them would change behaviour for callers.
- **Differences settled:**
  - `find_proton_in_compartment`: the legacy copy had a stray debug `print`; it now matches the later Impl copy, which didn't have one.
  - `reaction_directionality_from_bounds` now delegates to `modeling.model_directionality.directionality_from_bounds`, which has identical logic.
  - Two bare `except:` became `except Exception:`.
- **Path resolution** (explicit, then config, then dependency manager, then walking up the tree) was copied in both `__init__`s. It is now a single function, `_resolve_modelseed_db_path`.

## Part 2: matching onto the template

New public method: `ModelStandardizationUtils.match_model_reactions_to_template(model, template="gn", top_k=25, hide_reaction_xrefs=False, scoring=None, …)`. It is in `src/kbutillib/domains/modeling/model_standardization_utils.py`.

`translate_model_to_ms_namespace`, `match_model_reactions_to_db` and `model_standardization` keep their signatures. The class now works on its own (its `_check_and_convert_model` falls back to `model_helpers`), and it still composes with `KBModelUtils` as E1 used it.

**Which reactions are scored.** Only template reactions are candidates; the database is used for evidence. The candidates for each model reaction are the union of:

1. template reactions hit through the alias index (directly, or through an obsolete twin);
2. template reactions sharing its EC number;
3. template reactions with the same name;
4. exact database matches that are in the template;
5. the existing `search_reactions` database hits, mapped into the template;
6. the 300 template reactions sharing the most compounds with it.

All of these are scored, and the best 25 are returned.

**What each candidate carries:**

- `score`
- `components`: equation, transport, identifier, ec, name, proton_balance, water_balance, exact_db_match
- `reasons`, in plain text
- `is_exact_db_match`
- `match_class`: `exact_db_match` or `template_alternative`
- `rank`

The output also includes a long-format DataFrame.

**Exact matches don't win automatically.** Being the exact database match is worth only +1.0 out of a possible ~28, so an exact match never outranks a better template alternative by default. The tests check this.

### Every scoring choice (`TEMPLATE_MATCH_SCORING`, module level)

`score = Σ weight × component`, with each component in [0, 1]. Pass `scoring=` to change any value for one call.

| Choice | Value | Why |
|---|---|---|
| equation weight | 10 | The chemistry is the main evidence. |
| equation score | Credit ÷ size of the union of the two core compound sets; best of the two directions | The compound mapping uses all hits supported by an identifier or structure. Reactions are collapsed over compartments and compared regardless of direction. |
| per-compound credit | exact 1.0; coefficient differs 0.5; cofactor variant 0.75 | Partial credit for equivalent but different chemistry. |
| cofactor classes | NAD(P)+; NAD(P)H; UQ8/MK8/DMK8 quinones and quinols; NTP/NDP/NMP; FAD/FMN, oxidized and reduced | These are the substitutions Chris's "equivalent but different" covers. Every ID was checked against the database. |
| H+ and H2O | Left out of the core equation (`generic_compounds`) | Protonation and hydration conventions differ between namespaces. |
| proton_balance, water_balance | 0.5 each | Tie-breakers that favour the identically balanced variant. proton_balance also requires the same amount of H+ moved across the membrane. |
| transported species | Each one is a signed `transported:` term inside the equation vector. "Inside" is `c`; every other compartment is "outside". | Otherwise every pure transporter has an empty net equation and matches every other one. |
| transport weight | 5 | Counted only if either reaction is a transport. Scores 1 if both move something across a membrane, 0 if only one does; this stops an ABC transporter from matching plain ATP hydrolysis. |
| outer-membrane steps | A reaction that only moves compounds between outside compartments (`x_e <=> x_p`) is re-collapsed with `p` as inside (`outer_membrane_inside`), and its reasons say so | The c/e template has no periplasm. Without this, 169 `*tex` reactions lost their template counterpart. |
| identifier weight | 6. Credit 1.0 if a model cross-reference is an alias of the template reaction's own ModelSEED ID; 0.6 if it is an alias of a linked or obsolete twin. | |
| ec weight | 4. Credit 1.0 for the full EC number, 0.5 for a match at the third level. | |
| name weight | 2 | An exact name or synonym match. |
| exact_db_match weight | 1 | Kept small on purpose (see "Exact matches don't win automatically"). |
| definition of "exact DB match" | The database reaction's stoichiometry equals the model's: every compound, coefficient and transported species, including H+ moved across the membrane. Only the net H+ amount is ignored. Ambiguous compounds are resolved by trying at most 64 combinations. | A non-pumping NADH dehydrogenase must not count as an exact match for NADH16pp. |
| formula-only compound hits | Dropped when a hit supported by an identifier or structure exists | Same rule as `translate_model_to_ms_namespace`. |
| evidence filter | A candidate is dropped unless its equation, identifier, ec or name score is above 0 | Agreeing on transport class and H+/H2O alone is not evidence. |
| order | Score; then exact match first; then fewer extra compounds; then ID | Deterministic. |

**A cutoff I tried and removed.** I tried dropping compound hits that scored under half of a metabolite's best hit, to get rid of coincidental hits (for example, `k` is also lysine's one-letter code). On iML1515 it cost 91 exact top-1 matches: `r5p` and other metabolites lost the correct compound. The cutoff is not in the commit.

## Results: iML1515 against V6 GramNeg (`12998/24/4`, internal ID `GramNegative.modeltemplate`, 8,584 reactions)

There are 2,373 metabolic reactions (excluding `EX_`, `DM_`, `SK_` and `BIOMASS`, as E1 did). Run times: full mode 63 s, hidden mode 59 s, equation-only 12 s.

### Coverage and top-1 class (full mode: all identifiers visible)

| | Reactions |
|---|---|
| At least one template candidate | **2,172 / 2,373** (91.5%) |
| Top-1 is the exact database match | **1,656** |
| Top-1 is a template alternative; the exact database match is not in the template | 401 |
| Top-1 is a template alternative; no exact database match exists | 113 |
| Top-1 is a template alternative; an exact match is in the template but ranked lower | 2 |
| No candidate | 201 |

- **Exact matches that are in the template:** 1,658. At rank 1: 1,656; below rank 1: 2.
- **Strength of the 516 top-1 alternatives, by equation score:** ≥ 0.75 in 305; 0.5–0.75 in 62; < 0.5 in 149. The last group are weak: identifier, EC or name evidence with little shared chemistry.
- **For comparison, the old `search_reactions` database top hit:** in the template for 1,661 reactions, outside it for 603, nothing returned for 109.

### Held-out recall

In the hidden runs, the reaction's own ID and every reaction cross-reference (BiGG, KEGG, ModelSEED, MetaNetX, Rhea, BioCyc and others) are removed. Name, EC and equation remain. The gold set is the ModelSEED reactions that the database's alias table lists for the reaction's BiGG ID (2,019 reactions have one). Gold is in the template for 1,499 of them; gold or a template equivalent is in the template for 1,695.

"gold or equiv" also counts a template reaction whose own stoichiometry equals the gold database reaction's, with H+ and H2O dropped, or which is linked to it.

| Universe (hidden mode) | n | gold @1 | @5 | @10 | @25 | gold or equiv @1 | @5 | @10 | @25 |
|---|---|---|---|---|---|---|---|---|---|
| All metabolic reactions with gold | 2,019 | .732 | .742 | .742 | .742 | .826 | .838 | .839 | .839 |
| Same, equation evidence only | 2,019 | .723 | .741 | .741 | .741 | .817 | .838 | .838 | .838 |
| Random 300 (seed 37) | 300 | .683 | .700 | .700 | .700 | .793 | .813 | .813 | .813 |
| E1's held-out set (non-transport, all metabolites mapped) | 1,316 | **.926** | .938 | .939 | .939 | .926 | .938 | .939 | .939 |
| Same, equation evidence only | 1,316 | .914 | .938 | .938 | .938 | .915 | .938 | .938 | .938 |
| Same, with gold in the template | 1,236 | .985 | .999 | 1.0 | 1.0 | | | | |

Notes:

- **Upper limits.** Over all metabolic reactions, recall cannot pass 1,499/2,019 = .742 for gold, or 1,695/2,019 = .840 for gold or equiv, because the rest of the gold is not in the template. Both are effectively reached by k = 5. On the E1 set, .939 is the template limit.
- **Hiding identifiers costs very little.** Full mode reaches gold @1 .737 and gold-or-equiv @1 .830, against .732 and .826 hidden. Most of the work is done by the chemistry, through compound aliases.

### Comparison with the E1 exact-equation matcher

- **E1's held-out recall** (`iML1515-heldout-recall.json`): 0.851 at every k, on the same 1,316 reactions, with median 1 candidate and 117 reactions with no candidate. **Ours: .926 @1 and .939 @25, with 0 reactions without a candidate.** This is not a like-for-like comparison: E1 searches the whole database, while we rank only template reactions, which is what the brief asks for.
- **E1's auto-accept class** (a single equation-balanced candidate; 1,248 reactions): our top-1 is E1's candidate in 1,164 cases. Of the 84 disagreements, E1's pick is not in the template in 80.
  - Example: MAN6PI. E1 picks rxn15270; the template has rxn00559, which we pick (alias, EC, name and identical equation).
  - Likewise RBK: rxn30058 (E1) vs rxn00772 (ours). PPM: rxn15115 vs rxn00778. UDCPDPS: rxn25383 vs rxn09345.
  - E1's auto-accept therefore lands outside the template for those 80 reactions.
- **Transport classes.** E1 has no equation-confirmed result for any transport. We return a template candidate for:
  - 563 of the 714 with one ID candidate (top-1 equation identical in 463);
  - 14 of the 14 with several ID candidates;
  - 60 of the 103 with no candidate.
- **The 132 with an unmapped metabolite and no ID candidate:** we return a candidate for 125, but the top-1 equation is identical in only 23. Most of these are weak, so they need review, not auto-acceptance.

### Examples: top-1 is a template alternative (full mode)

| Model reaction | Exact DB match (in template?) | Top-1 template reaction | Why |
|---|---|---|---|
| NADH16pp (NADH dehydrogenase, 4 H+ pumped) | rxn08972 (no) | rxn10122_c (NADH + UQ8, 3.5 H+ out) | EC 1.6.5.3; core identical; proton stoichiometry differs by 0.5. rxn13726_c (4 H+) is tied and ranked next. |
| CYTBO3_4pp (cytochrome bo3) | rxn30002 (no) | rxn10113_c (2.5 H+ out) | Core identical; H+ coupling differs by 1.5 |
| CYTBDpp (cytochrome bd) | rxn08288 (no) | rxn10113_c | Core identical; H+ coupling differs by 0.5 |
| GLCS1 (glycogen synthase) | rxn13643 (no) | **rxn08615_c = gold** | Alias, EC and name; the template uses a glycogen(n−1) representation |
| GLCP (glycogen phosphorylase) | rxn13299 (no) | rxn05740_c | Same glycogen(n−1) representation; equation 0.75 |
| DMSOR2pp (DMSO reductase, demethylmenaquinol) | rxn08356 (**yes, ranked 3rd**) | rxn08355_c (MK8, DMSO in the periplasm) | DMK8 vs MK8 is a cofactor variant. The template reaction puts DMSO outside, as the model does; the exact match rxn08356 is cytosolic. Gold (rxn08357 / rxn10130) is not in the template. |
| LCARS (lactaldehyde reductase) | rxn15317 (no) | rxn01615_c (racemic 1,2-propanediol) | EC 1.1.1.77; stereo-generic template compound |
| FUMt2_3pp (fumarate–3 H+ symport) | rxn08543 (no) | rxn05561_c (fumarate–1 H+ symport) | Same species moved; H+ coupling differs by 2 |
| XANtpp (xanthine uniport) | rxn09378 (no) | rxn05202_c (xanthine–H+ symport) | Same species; the coupling mechanism differs |
| FE2t2pp (Fe2+–H+ symport) | rxn08473 (no) | rxn08475_c (Fe2+ uniport) | Same species; the coupling mechanism differs |
| ACtex (acetate, outer membrane) | rxn08063 (no) | rxn08062_c (acetate–Na+ symport) | MetaNetX alias MNXR95431 → rxn08062. In hidden mode the top-1 is rxn05488_c (plain c↔e acetate transport), which is the better choice; see Limitations. |
| CD2t3pp (Cd2+–H+ antiport) | rxn08196 (no) | rxn05517_c (Cd2+ / K+–H+) | Weak (0.5); the template's only Cd2+ exporter |

## Tests

| File | Tests | What they cover |
|---|---|---|
| `tests/fixtures/dict_biochem.py` | (fixture) | A small dict-of-dicts biochemistry database and a template stub |
| `tests/biochem/test_dict_biochem_adapter.py` | 8 | Reproduces the crash on the raw shape; adapter fields; all indexes build; searches run; the adapter is applied once and passes `DictList` databases through; Impl and legacy share definitions, with `_parse_id` deliberately distinct |
| `tests/modeling/test_template_targeted_matching.py` | 8 | The NADP alternative when the exact match is not in the template; exact and alternatives ranked together; an exact match does not automatically win; scoring weights take effect; hidden cross-references remove identifier evidence; `top_k` and the DataFrame; compound matching reads cobra list annotations; the off-template compound fallback is optional |

All 16 pass.

Regression set: `tests/biochem`, `tests/domains/test_{biochem,modeling}_smoke.py`, `tests/core/test_composition_smoke.py`, `tests/core/test_deprecation_shims.py`, `tests/modeling/test_recon_env_init.py`. Result: 305 passed, 24 skipped, 1 xfailed and 28 failed. The 28 failures are the same as on the baseline before my changes:

- 26 in `test_escher_utils.py`;
- `test_registry_biochem.py::TestDecoratorInertness::test_method_raises_same_error_without_db`;
- `test_composition_smoke.py::TestMSBiochemUtils::test_search_compounds_glucose`, which expects a list and gets a dict.

## Other bugs fixed along the way

- **`match_model_reactions_to_db` received compound hits it could not use.** Its `cpd_hits` argument got the `{"matches", "df"}` wrapper, whose keys never match a base ID. It now gets hits keyed by base ID.
- **cobra JSON annotations were ignored.** Compound and reaction matching read only set-valued annotations, so list annotations (which cobra JSON models use) were skipped. Both now read lists and strings too.
- **`match_model_compounds_to_db` gained `keep_offtemplate_hits=True`.** Passing `False` drops off-template hits when no hit is in the template. The default keeps the old behaviour.

## Limitations

- **Stereo variants depend on compound mapping.** Example: 12PPDStpp (`12ppd__S`) has no candidate, because the template has only the generic 1,2-propanediol and the transport has no other chemistry. In 2DDARAA, `2ddara` maps to the L-pentonate compound, so the identical-equation rxn01307_c outranks the exact database match rxn01306_c.
- **A model alias can promote a worse transporter.** ACtex is the example: its MetaNetX alias points at the Na+-symport version.
- **Siderophore and flavin reductions** (FE3HOXR2, FECRMR2) only get weak FMN↔FAD variant candidates.
- **H+-coupling differences are only a 0.5 tie-breaker.** Alternatives that differ in proton pumping are flagged in their reasons but not penalized much.
- **The V6 templates share one reaction set.** The pinned V6 GramNeg (v4) and GramPos (v2) have the same 8,577 reactions, and all three carry the internal ID `GramNegative.modeltemplate` (confirmed for GramNeg: 8,584 reactions, `12998/24/4`). Results for GramPos will be identical. Not fixed, as asked.

## Pre-existing bugs seen, not fixed

- `MSBiochemUtils.build_model_metabolite_index` never writes `compartment_index` back into `base_id_index`.
- `MSBiochemUtils.update_database` calls `self._download_database`, which does not exist.
- `MSBiochemUtils.search_reactions` writes the base_id→cpd mapping into `equation_scores[4]`, the "unmatched DB" dict, and `check_for_perfect_matches` depends on that.
- `identifier_hash` appends the same ID several times under one key.
- `SharedEnvUtils` breaks on its token arguments:
  - `kbase_token_file` passed as a `str` fails on `.exists()`;
  - `token_file=None` together with `kbase_token_file` raises `TypeError`.
  - `scripts/template_matcher_eval.py` works around this by reading `~/.kbase/token` into `token=`.
