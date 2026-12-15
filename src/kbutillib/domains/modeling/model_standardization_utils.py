"""KBase model standardization utilities for matching and translating models to ModelSEED namespace.

This module provides utilities for:
- Matching model compounds and reactions to ModelSEED database
- Translating model IDs to ModelSEED namespace
- Comparing models to ModelSEED models
- Standardizing model structure and compartments
"""

import re
from typing import Any

import pandas as pd

from ..biochem.ms_biochem_utils import MSBiochemUtils, compartment_types

# Module-level constants
# `compartment_types` is canonically defined in `ms_biochem_utils` and re-exported
# here for backward compatibility with downstream callers (e.g. `kb_model_utils`).

direction_conversion = {
    "":"-",
    "forward": ">",
    "reverse": "<",
    "reversible": "=",
    "uncertain": "?",
    "blocked":"B"
}

__all__ = [
    "ModelStandardizationUtils",
    "ModelStandardizationUtilsImpl",
    "compartment_types",
    "direction_conversion",
    "TEMPLATE_MATCH_SCORING",
    "transport_charge_balance",
    "COFACTOR_EQUIVALENCE_CLASSES",
    "stoichiometry_signature",
]


# ── Template-targeted reaction matching: every scoring choice lives here ──
#
# ``match_model_reactions_to_template`` ranks TEMPLATE reactions (not database
# reactions) for each model reaction.  The numbers below are the whole scoring
# policy; nothing else in the code adds or scales a score.  Pass a modified
# copy as ``scoring=`` to change them for one call.
#
# total score = sum(weight[component] * component_score), component scores in
# [0, 1].  "transport" only counts when the model reaction or the template
# reaction moves something across a membrane.
TEMPLATE_MATCH_SCORING: dict = {
    "weights": {
        # Chemistry dominates: the template reaction's own stoichiometry against
        # the model's (compartment-collapsed, direction-agnostic, H+/H2O aside).
        # Transported species are part of this comparison: each compound that
        # crosses the membrane enters as its own term, signed by direction
        # (inside = cytosol, outside = every other compartment, so periplasm
        # and extracellular collapse).  Without that, every pure transporter
        # has an empty net equation and would match every other one.
        "equation": 10.0,
        # Mechanism-class agreement, counted only when either reaction is a
        # transport: 1 if both move something across a membrane, 0 if only
        # one does (e.g. an ABC transporter against plain ATP hydrolysis).
        "transport": 5.0,
        # A model cross-reference (BiGG/KEGG/MetaNetX/... id, or the reaction
        # id itself) that the database lists as an alias of the template
        # reaction's ModelSEED id.
        "identifier": 6.0,
        # EC number shared with the template reaction's ModelSEED id.
        "ec": 4.0,
        # Model reaction name equals a name/synonym of the template reaction.
        "name": 2.0,
        # Tie-breakers favouring the identically balanced variant.
        "proton_balance": 0.5,
        "water_balance": 0.5,
        # Charge balance of the CANDIDATE, scored only when the MODEL reaction
        # is diffusion (uncoupled transport) of a charged species and the
        # candidate is a pure transport (no chemistry such as ATP hydrolysis or
        # PEP) moving a charged species other than H+.  Charge-balanced
        # transporters are preferred over diffusion of a charged compound
        # (Chris, 15 Dec).  A model that states its own H+ coupling keeps it:
        # there the proton terms decide, as before.
        #   component = 1 - |net charge moved| / |charge of the moved species|
        # (floored at 0), from the database compound charges.  Diffusion
        # (uniport) of a charged species = 0; phosphate(-2) + 1 H+ = 0.5;
        # phosphate + 2 H+ or a Na+/H+ antiport = 1; K+ + H+ symport (+2 for
        # a +1 species) = 0.  4.0 makes full balance worth a full EC match and
        # half balance (the template's usual anion + 1 H+ form) worth the
        # off-template penalty, so a half-balanced template symporter still
        # outranks a diffusion reaction that is the exact database match
        # (exact 1.0 + H+ balance 0.5 < 2.0) -- at 2.0 it would not.
        # Not applied (None) for an outer-membrane step either (porins: no
        # proton gradient to balance).
        "charge_balance": 4.0,
        # The template reaction IS the exact database match (see
        # ``exact_db_match`` below).  Deliberately small: an exact database
        # match must not crowd out a better template alternative.
        "exact_db_match": 1.0,
    },
    # identifier credit: alias hits the template reaction's own ModelSEED id
    # (direct), or hits a database reaction that is not in the template but is
    # linked to (obsolete twin of) a template reaction (linked).
    "identifier_credit": {"direct": 1.0, "linked": 0.6},
    "ec_credit": {"full": 1.0, "third_level": 0.5},
    # Per-compound credit inside the equation score:
    #   exact               same compound, same coefficient, same side
    #   coefficient_differs same compound, same side, different coefficient
    #   cofactor_variant    a different member of the same
    #                       COFACTOR_EQUIVALENCE_CLASSES class, same side
    # equation score = total credit / size of the union of the two core
    # compound sets (a Jaccard-style overlap), best over both directions.
    "equation_credit": {"exact": 1.0, "coefficient_differs": 0.5, "cofactor_variant": 0.75},
    # Excluded from the core equation and compared separately (proton_balance,
    # water_balance): protonation and hydration conventions differ between
    # namespaces without changing the chemistry.
    "generic_compounds": ["cpd00067", "cpd00001"],
    # The "inside" compartment; every other compartment is "outside".
    "inside_compartments": ["c"],
    # A model reaction that only moves compounds between OUTSIDE compartments
    # (an outer-membrane step, e.g. ac_e <=> ac_p) has no counterpart in a
    # two-compartment (c/e) template: the periplasm merges into e.  For such a
    # reaction these compartments are treated as "inside" instead, so it is
    # compared with the template's c<->e transporter of the same species, and
    # every candidate says so in its reasons.
    "outer_membrane_inside": ["p"],
    # When a model metabolite has id/structure-supported compound hits, its
    # formula-only hits are dropped before equation scoring (as in
    # translate_model_to_ms_namespace).  Formula-only hits are used only when
    # nothing stronger exists.
    "drop_formula_only_when_strong": True,
    # Candidate generation: every template reaction hit by id/EC/name/database
    # search, plus the template reactions sharing the most core (or
    # transported) compounds with the model reaction, up to this many, are
    # fully scored; the best ``top_k`` are returned.
    "max_overlap_candidates": 300,
    # A candidate is returned only if at least one of these components is
    # positive; transport-class agreement and the H+/H2O tie-breakers alone
    # are not evidence that two reactions are equivalent.
    "evidence_components": ["equation", "identifier", "ec", "name"],
    # "Exact database match": a database reaction whose stoichiometry equals
    # the model reaction's exactly (all compounds, coefficients and
    # transported species, H+ translocation included), compartment-collapsed
    # and direction-agnostic, ignoring only the NET amount of the compounds
    # listed here (H+: charge-balancing protons differ between namespaces).  Compound ambiguity is resolved by
    # trying candidate combinations, at most this many per reaction.
    "exact_db_ignore": ["cpd00067"],
    "exact_db_max_combinations": 64,
    # Off-template candidates.  Besides the template's reactions, the ranked
    # list always carries the non-obsolete DATABASE reactions that are not in
    # the template but that the existing searches turn up: alias hits,
    # search_reactions hits (identifier / EC / stoichiometry) and exact
    # database matches.  Each is scored on the same components from its
    # database stoichiometry, then this penalty is subtracted, so a model
    # reaction with no template equivalent shows its real match instead of
    # being pushed onto a weaker template reaction.  2.0 equals the most an
    # exact database match can gain over a template reaction whose chemistry
    # is identical apart from H+/H2O (exact_db_match 1.0 + proton_balance 0.5
    # + water_balance 0.5): such a template equivalent keeps the top slot (a
    # tie goes to the template), while any heavier difference -- a cofactor
    # swap, a missing or extra compound, a different transported species --
    # lets the better off-template reaction rank first.
    "offtemplate_reaction_penalty": 2.0,
    # Off-template database candidates scored per model reaction, taken in
    # search_reactions order after the alias hits and exact matches (EC-only
    # searches can return hundreds of reactions).
    "max_offtemplate_db_candidates": 100,
    # Compound side: every compound hit is kept; a hit that is not a template
    # compound is ranked as if its search_compounds score were lower by this
    # much.  search_compounds adds 10 per matching identifier, 8 per structure
    # and 2-4 for a formula, so 5 (half an identifier) puts a template
    # compound first when the evidence is equal, and an off-template compound
    # first when it matched at least one more identifier.
    "offtemplate_compound_penalty": 5.0,
    "top_k": 25,
}

# Cofactor classes whose members substitute for one another in equivalent
# template reactions (NADH vs NADPH, ubiquinone vs menaquinone, ATP vs GTP).
# A swap within a class earns ``equation_credit["cofactor_variant"]`` and is
# reported as a reason.  IDs checked against the ModelSEED database names.
COFACTOR_EQUIVALENCE_CLASSES: dict = {
    "NAD(P)+": ["cpd00003", "cpd00006"],
    "NAD(P)H": ["cpd00004", "cpd00005"],
    "quinone (UQ8/MK8/DMK8)": ["cpd15560", "cpd15500", "cpd15352"],
    "quinol (UQH2-8/MKH2-8/DMKH2-8)": ["cpd15561", "cpd15499", "cpd15353"],
    "NTP": ["cpd00002", "cpd00038", "cpd00052", "cpd00062", "cpd00068"],
    "NDP": ["cpd00008", "cpd00031", "cpd00096", "cpd00014", "cpd00090"],
    "NMP": ["cpd00018", "cpd00126", "cpd00046", "cpd00091", "cpd00114"],
    "oxidised flavin (FAD/FMN)": ["cpd00015", "cpd00050"],
    "reduced flavin (FADH2/FMNH2)": ["cpd00982", "cpd01270"],
}

# Reaction annotation keys that are cross-references to an external reaction
# namespace.  ``hide_reaction_xrefs=True`` drops all of them (plus the model
# reaction id) so an evaluation cannot read the answer from an alias.
REACTION_XREF_ANNOTATION_KEYS = (
    "bigg.reaction", "kegg.reaction", "seed.reaction", "metanetx.reaction",
    "rhea", "biocyc", "reactome", "sabiork", "brenda", "metacyc.reaction",
)
_NON_IDENTIFIER_ANNOTATION_KEYS = ("sbo", "ec-code", "ec")
# Prefix marking a transported-species term inside an equation vector.
_TRANSPORT_KEY = "transported:"
_EC_PATTERN = re.compile(r'^(?:EC\s*)?(?:[1-7])\.(?:\d+|-)\.(?:\d+|-)\.(?:\d+|-)$', re.I)


def _annotation_values(value: Any) -> list:
    """Normalise an annotation value: sets (ModelSEED/KBase) and lists/str (cobra JSON)."""
    if value is None:
        return []
    if isinstance(value, (set, list, tuple, frozenset)):
        return [str(v) for v in value if v is not None and str(v).strip()]
    if isinstance(value, str) and value.strip():
        return [value]
    return []


def stoichiometry_signature(net: dict, transport: dict, drop: tuple = (),
                            drop_transport: tuple | None = None) -> tuple | None:
    """Direction-agnostic canonical key of (net stoichiometry, transport vector).

    ``net`` maps compound -> compartment-collapsed net coefficient, ``transport``
    maps compound -> coefficient on the inside of the membrane for transported
    compounds.  Compounds in ``drop`` are ignored in the net part, and in the
    transport part too unless ``drop_transport`` says otherwise.  Returns
    ``None`` when both parts are empty after dropping.
    """
    drop_transport = drop if drop_transport is None else drop_transport
    n = tuple(sorted((c, round(v, 6)) for c, v in net.items() if c not in drop and abs(v) > 1e-9))
    t = tuple(sorted((c, round(v, 6)) for c, v in transport.items()
                     if c not in drop_transport and abs(v) > 1e-9))
    if not n and not t:
        return None
    flipped = (tuple((c, -v) for c, v in n), tuple((c, -v) for c, v in t))
    return min((n, t), flipped)


def transport_charge_balance(net: dict, transport: dict, charge_of, generic=("cpd00067", "cpd00001")):
    """Charge-balance component of a reaction (see ``TEMPLATE_MATCH_SCORING["weights"]["charge_balance"]``).

    Returns ``(value, detail)``; ``value`` is None when the rule does not
    apply: not a transport, coupled to chemistry (net equation beyond H+/H2O),
    or no charged species other than H+ crosses the membrane.
    """
    if not transport or any(c not in generic for c in net):
        return None, None
    proton = "cpd00067"
    charges = {c: (charge_of(c) or 0) for c in transport}
    q_species = sum(v * charges[c] for c, v in transport.items() if c != proton)
    if not any(charges[c] for c in transport if c != proton):
        return None, None
    q_net = sum(v * charges[c] for c, v in transport.items())
    if abs(q_species) < 1e-9:
        value = 1.0 if abs(q_net) < 1e-9 else 0.0
    else:
        value = max(0.0, 1.0 - abs(q_net) / abs(q_species))
    return value, {"net_charge_moved": q_net, "species_charge_moved": q_species}


def _collapse(entries, inside) -> tuple[dict, dict, bool]:
    """(compound, compartment, coeff) triples -> (net, transport, is_transport)."""
    net: dict = {}
    inside_coef: dict = {}
    sides: dict = {}
    for cpd, comp, coeff in entries:
        net[cpd] = net.get(cpd, 0) + coeff
        side = "in" if comp in inside else "out"
        sides.setdefault(cpd, set()).add(side)
        if side == "in":
            inside_coef[cpd] = inside_coef.get(cpd, 0) + coeff
    transport = {c: inside_coef.get(c, 0) for c, s in sides.items() if len(s) > 1}
    transport = {c: v for c, v in transport.items() if abs(v) > 1e-9}
    is_transport = len({s for ss in sides.values() for s in ss}) > 1
    net = {c: v for c, v in net.items() if abs(v) > 1e-9}
    return net, transport, is_transport


class ModelStandardizationUtils(MSBiochemUtils):
    """Utilities for standardizing models and matching to ModelSEED namespace.

    This class provides methods for:
    - Matching model compounds to ModelSEED compounds
    - Matching model reactions to ModelSEED reactions
    - Translating model IDs iteratively to ModelSEED IDs
    - Comparing models to reference ModelSEED models
    - Removing periplasm compartments
    """

    def __init__(self, **kwargs: Any) -> None:
        """Initialize model standardization utilities.

        Args:
            **kwargs: Additional keyword arguments passed to MSBiochemUtils
        """
        super().__init__(**kwargs)

    def remove_model_periplasm_compartment(self, model_or_mdlutl):
        """Remove the periplasm compartment from a model."""
        mdlutl = self._check_and_convert_model(model_or_mdlutl)
        reactions_to_remove = []
        for cpd in mdlutl.model.metabolites:
            [base_id, compartment, index] = self._parse_id(cpd)
            if compartment == "p":
                replacement_cpd = None
                for rcpd in mdlutl.model.metabolites:
                    [rcpd_base_id, rcpd_compartment, rcpd_index] = self._parse_id(rcpd)
                    if rcpd_compartment == "e" and rcpd_base_id == base_id:
                        replacement_cpd = rcpd
                        break
                if replacement_cpd == None:
                    #Change the compound in place to extracellular
                    print("Original cpd:", cpd.id)
                    cpd.id = base_id + "_e" + index
                    cpd.compartment = "e"
                    print("Modified cpd:", cpd.id)
                else:
                    rxnlist = cpd.reactions
                    for rxn in rxnlist:
                        stoich = rxn.metabolites[cpd]
                        print("Original:", rxn.build_reaction_string())
                        rxn.add_metabolites({cpd: -stoich,replacement_cpd: stoich})
                        print("Modified:", rxn.build_reaction_string())
                        if len(rxn.metabolites) == 0:
                            print("Removed")
                            reactions_to_remove.append(rxn)
        mdlutl.model.remove_reactions(reactions_to_remove)
        return mdlutl

    def model_standardization(
        self, model_or_mdlutl, template="gp", filter_based_on_template=True, msmodel=None, model_comparison=True
    ):
        """Standardize a model or MSModelUtil object."""
        mdlutl = self._check_and_convert_model(model_or_mdlutl)
        mdlutl = self.remove_model_periplasm_compartment(mdlutl)
        match_results = self.match_model_reactions_to_db(mdlutl, template,msmodel=msmodel,filter_based_on_template=filter_based_on_template)
        count = 0
        for rxn in mdlutl.model.reactions:
            if rxn.id[0:3] not in self.const_util_rxn_prefixes():
                count += 1
        match_results["match_stats"] = {
            "num_cpd_matches": [len(match_results["cpd_matches"]),len(mdlutl.model.metabolites)],
            "num_rxn_matches": [len(match_results["rxn_matches"]),count],
            "cpd_hit_count_frequency": match_results["cpddf"]["match_count"].value_counts().to_dict(),
            "rxn_hit_count_frequency": match_results["rxndf"]["match_count"].value_counts().to_dict()
        }
        for item in  match_results["match_stats"]["cpd_hit_count_frequency"]:
            match_results["match_stats"]["cpd_hit_count_frequency"][item] = match_results["match_stats"]["cpd_hit_count_frequency"][item]/int(item)
        for item in  match_results["match_stats"]["rxn_hit_count_frequency"]:
            match_results["match_stats"]["rxn_hit_count_frequency"][item] = match_results["match_stats"]["rxn_hit_count_frequency"][item]/int(item)
        if msmodel != None and model_comparison:
            match_results["model_match_stats"] = self.compare_model_to_msmodel(mdlutl,msmodel,mapping_output=match_results)
        return match_results

    def compare_model_to_msmodel(self, model_or_mdlutl, msmodel,mapping_output=None,check_pairings_with_ai=False):
        """Compare a model or MSModelUtil object with a ModelSEED model."""
        mdlutl = self._check_and_convert_model(model_or_mdlutl)
        if mapping_output == None:
            mapping_output = self.model_standardization(mdlutl, msmodel=msmodel,model_comparison=False)
        msmodel = self._check_and_convert_model(msmodel)

        #Initializing output
        output = {
            "cpd_counts": [0,0,0],
            "rxn_counts": [0,0,0],
            "gene_counts": [0,0,0],
            "rxn_gene_counts": [0,0,0],
            "transport_counts": [0,0,0],
            "genes": {},
            "reactions": {}
        }

        #Setting compound and transport counts
        for cpd in msmodel.model.metabolites:
            if cpd.compartment.lower()[0:1] == "e":
                output["transport_counts"][1] += 1
            else:
                output["cpd_counts"][1] += 1
        for cpd in mdlutl.model.metabolites:
            if cpd.compartment.lower()[0:1] == "e":
                output["transport_counts"][0] += 1
                for hit in mapping_output["cpd_matches"][cpd.id]:
                    if hit+"_e0" in msmodel.model.metabolites:
                        output["transport_counts"][2] += 1
                        break
            else:
                output["cpd_counts"][0] += 1
                for hit in mapping_output["cpd_matches"][cpd.id]:
                    if hit+"_c0" in msmodel.model.metabolites:
                        output["cpd_counts"][2] += 1
                        break

        #Setting all reaction output
        matchmsrxn = {}
        ms_to_mod = {}
        for rxn in mdlutl.model.reactions:
            if rxn.id[0:3] in self.const_util_rxn_prefixes():
                continue
            #Initializing the record
            output["rxn_counts"][0] += 1
            record = {
                "ModID": rxn.id,#Done
                "MSID": None,#Done
                "Name": rxn.name,#Done
                "Equation": rxn.build_reaction_string(use_metabolite_names=True),#Done
                "Match equation": None,#Done
                "Match evidence": None,
                "Other matches":[],
                "Status": "RxnModel",#Done
                "Gene status":None,#Done
                "Direction status": direction_conversion[self.reaction_directionality_from_bounds(rxn)],#DONE
                "Reference direction": None,#Done
                "In template": [],#Done
                "Match genes": [],#Done
                "MS only genes": [],#Done
                "Model only genes": [],#Done
                "Overlapping MS matches": 0,#Done
                "Comments": []#Done
            }
            output["reactions"][rxn.id] = record
            #Identifying the best hit to associate with the model reaction
            best_gene_match = None
            best_gene_hit = None
            best_score = None
            best_score_hit = None
            best_ms_score = None
            best_ms_score_hit = None
            for hit in mapping_output["rxn_matches"][rxn.id]:
                if best_score == None or mapping_output["rxn_matches"][rxn.id][hit]["score"] > best_score:
                    best_score = mapping_output["rxn_matches"][rxn.id][hit]["score"]
                    best_score_hit = hit
                if hit+"_c0" in msmodel.model.reactions:
                    if best_ms_score == None or mapping_output["rxn_matches"][rxn.id][hit]["score"] > best_ms_score:
                        best_ms_score = mapping_output["rxn_matches"][rxn.id][hit]["score"]
                        best_ms_score_hit = hit
                    msrxn = msmodel.model.reactions.get_by_id(hit+"_c0")
                    matches = 0
                    for msgene in msrxn.genes:
                        if msgene.id[0:4] == "mRNA":
                            continue
                        for gene in rxn.genes:
                            if gene.id == msgene.id:
                                print("Match",rxn.id,msrxn.id,gene.id,msgene.id)
                                matches += 1
                                break
                    if best_gene_match == None or matches > best_gene_match:
                        best_gene_match = matches
                        best_gene_hit = hit
            #Setting the MSID based on best score or best ms score - best ms score preferred
            if best_gene_hit != None:
                record["MSID"] = best_gene_hit
            elif best_ms_score_hit != None:
                record["MSID"] = best_ms_score_hit
            elif best_score_hit != None:
                record["MSID"] = best_score_hit
            #Saving reaction associations in the matching hashes and setting MSID associated data elements
            if record["MSID"] != None:
                #Setting match evidence
                record["Match evidence"] = f"Score:{mapping_output['rxn_matches'][rxn.id][record['MSID']]['score']} EC:{mapping_output['rxn_matches'][rxn.id][record['MSID']]['ec_hits']} ID:{mapping_output['rxn_matches'][rxn.id][record['MSID']]['identifier_hits']} Transport:{mapping_output['rxn_matches'][rxn.id][record['MSID']]['transport_scores']} Equation:{mapping_output['rxn_matches'][rxn.id][record['MSID']]['equation_scores']} Protons:{mapping_output['rxn_matches'][rxn.id][record['MSID']]['proton_matches']}"
                #Adding other hits to the other match entries
                for hit in mapping_output["rxn_matches"][rxn.id]:
                    if hit != record["MSID"]:
                        msdbrxn = self.biochem_db.reactions.get_by_id(hit)
                        rxn_string = msdbrxn.build_reaction_string(use_metabolite_names=True)+":"+f"{hit}:Score:{mapping_output['rxn_matches'][rxn.id][hit]['score']} EC:{mapping_output['rxn_matches'][rxn.id][hit]['ec_hits']} ID:{mapping_output['rxn_matches'][rxn.id][hit]['identifier_hits']} Transport:{mapping_output['rxn_matches'][rxn.id][hit]['transport_scores']} Equation:{mapping_output['rxn_matches'][rxn.id][hit]['equation_scores']} Protons:{mapping_output['rxn_matches'][rxn.id][hit]['proton_matches']}"
                        record["Other matches"].append(rxn_string)
                #Setting the mod to ms and ms to mod hashes
                ms_to_mod[record["MSID"]+"_c0"] = rxn.id
                if mapping_output["rxn_matches"][rxn.id][record["MSID"]]["template"]:
                    record["In template"] = "InTemplate"
                else:
                    record["In template"] = "NotInTemplate"
                #Setting reference direction
                biochem_direction = "?"
                ai_direction = "?"
                if record["MSID"] in self.biochem_db.reactions:
                    msdbrxn = self.biochem_db.reactions.get_by_id(record["MSID"])
                    record["Match equation"] = msdbrxn.build_reaction_string(use_metabolite_names=True)
                    biochem_direction =  direction_conversion[self.reaction_directionality_from_bounds(msdbrxn)]
                    ai_direction = direction_conversion[self.analyze_reaction_directionality(msdbrxn)["directionality"]]
                record["Reference direction"] = biochem_direction+ai_direction
                #Checking for overlapping matches
                matchmsrxn.setdefault(record["MSID"],[])
                matchmsrxn[record["MSID"]].append(rxn.id)
                for match in matchmsrxn[record["MSID"]]:
                    output["reactions"][match]["Overlapping MS matches"] = len(matchmsrxn[record["MSID"]])
            #Checking if the finalized reaction match is in the ms model and if so, fetching the ms model reaction
            msrxn = None
            if record["MSID"] != None and record["MSID"]+"_c0" in msmodel.model.reactions:
                msrxn = msmodel.model.reactions.get_by_id(record["MSID"]+"_c0")
                record["Direction status"] += direction_conversion[self.reaction_directionality_from_bounds(msrxn)]
                record["Status"] = "Both"
                output["rxn_counts"][2] += 1
            else:
                record["Status"] = "ModelOnly"
            #If the best ms score and best gene score and best score are different, adding comments
            if best_score_hit != None and best_ms_score_hit != None and best_score_hit != best_ms_score_hit:
                record["Comments"].append("Best match ("+best_score_hit+") different from MS match ("+best_ms_score_hit+")")
            if best_ms_score_hit != None and best_gene_hit != None and best_ms_score_hit != best_gene_hit:
                record["Comments"].append("Best gene match ("+best_gene_hit+") different from MS match ("+best_ms_score_hit+")")
            #Checking if the model genes are a match or in the model only
            for gene in rxn.genes:
                output["rxn_gene_counts"][0] += 1
                if msrxn != None:
                    found = False
                    for msgene in msrxn.genes:
                        if msgene.id == gene.id:
                            found = True
                            break
                    if found:
                        record["Match genes"].append(gene.id)
                        output["rxn_gene_counts"][2] += 1
                    else:
                        record["Model only genes"].append(gene.id)
            #Checking if the MS model has unique genes for this reaction and setting reaction status
            if msrxn != None:
                for gene in msmodel.model.reactions.get_by_id(record["MSID"]+"_c0").genes:
                    if gene.id[0:4] == "mRNA":
                        continue
                    if gene.id not in record["Match genes"]:
                        record["MS only genes"].append(gene.id)
            #Setting reaction gene status
            if len(record["Model only genes"]) > 0:
                if len(record["MS only genes"]) > 0:
                    record["Gene status"] = "ExtraBoth"
                elif len(record["Match genes"]) > 0:
                    record["Gene status"] = "ExtraModel"
                else:
                    record["Gene status"] = "ModelOnly"
            elif len(record["MS only genes"]) > 0:
                if len(record["Match genes"]) > 0:
                    record["Gene status"] = "ExtraMS"
                else:
                    record["Gene status"] = "MSOnly"
            elif len(record["Match genes"]) > 0:
                record["Gene status"] = "Match"
            else:
                record["Gene status"] = "NoGene"
        #Checking for unique genes and reactions in the MS model
        for rxn in msmodel.model.reactions:
            if rxn.id[0:3] in self.const_util_rxn_prefixes():
                continue
            output["rxn_counts"][1] += 1
            for gene in rxn.genes:
                if gene.id[0:4] != "mRNA":
                    output["rxn_gene_counts"][1] += 1
            if rxn.id in ms_to_mod:
                continue
            record = {
                "ModID": None,#Done
                "MSID": rxn.id,#Done
                "Name": rxn.name,#Done
                "Equation": rxn.build_reaction_string(use_metabolite_names=True),#Done
                "Match evidence": [],
                "Other match equations":[],
                "Other match evidence":[],
                "Status": "RxnMS",#Done
                "Gene status":"MSOnly",#Done
                "Direction status": "-"+direction_conversion[self.reaction_directionality_from_bounds(rxn)],#DONE
                "Reference direction": None,#Done
                "In template": "In template",#Done
                "Match genes": [],#Done
                "MS only genes": [],#Done
                "Model only genes": [],#Done
                "Overlapping MS matches": 0,#Done
                "Comments": []#Done
            }
            output["reactions"][rxn.id] = record
            if record["MSID"] in self.biochem_db.reactions:
                biochem_direction = direction_conversion[self.reaction_directionality_from_bounds(self.biochem_db.reactions.get_by_id(record["MSID"]))]
            ai_direction = direction_conversion[self.analyze_reaction_directionality(rxn)["directionality"]]
            if ai_direction == None:
                ai_direction = "?"
            record["Reference direction"] = biochem_direction+ai_direction
            for gene in rxn.genes:
                if gene.id[0:4] != "mRNA":
                    record["MS only genes"].append(gene.id)

       #Setting gene output
        for gene in mdlutl.model.genes:
            output["gene_counts"][0] += 1
            record = {
                "ID": gene.id,
                "Status": "GeneModel",
                "Reactions": [],
            }
            if gene.id in msmodel.model.genes:
                output["gene_counts"][2] += 1
                record["Status"] = "GeneBoth"
            for rxn in gene.reactions:
                rxnstring = rxn.id
                if output["reactions"][rxn.id]["MSID"] != None:
                    rxnstring += "("+output["reactions"][rxn.id]["MSID"]+")"
                if output["reactions"][rxn.id]["MSID"]+"_c0" in msmodel.model.reactions:
                    found = False
                    for msgene in msmodel.model.reactions.get_by_id(output["reactions"][rxn.id]["MSID"]+"_c0").genes:
                        if msgene.id == gene.id:
                            found = True
                            break
                    if found:
                        rxnstring += ":RBoth:RGBoth:"
                    else:
                        rxnstring += ":RBoth:RGMod:"
                else:
                    rxnstring += ":RMod:RGMod:"
                rxnstring += rxn.build_reaction_string(use_metabolite_names=True)
                record["Reactions"].append(rxnstring)
            output["genes"][gene.id] = record

        for gene in msmodel.model.genes:
            if gene.id[0:4] == "mRNA":
                continue
            output["gene_counts"][1] += 1
            #Creating a new record if it doesn't already exist
            output["genes"].setdefault(gene.id,{"ID":gene.id,"Status":"GeneMS","Reactions":[]})
            record = output["genes"][gene.id]
            for rxn in gene.reactions:
                idlength = len(rxn.id)
                rxnstring = rxn.id
                if rxn.id in ms_to_mod:
                    idlength = len(ms_to_mod[rxn.id])
                    rxnstring = ms_to_mod[rxn.id] + "("+rxn.id+"):RBoth:RGMS:"
                else: rxnstring += ":RMS:RGMS:"
                rxnstring += rxn.build_reaction_string(use_metabolite_names=True)
                if output["genes"][gene.id]["Status"] == "GeneMS":
                    record["Reactions"].append(rxnstring)
                else:
                    found = False
                    for i in range(len(record["Reactions"])):
                        if record["Reactions"][i].startswith(rxnstring[0:idlength+1]):
                            found = True
                            break
                    if not found:
                        record["Reactions"].append(rxnstring)

        if check_pairings_with_ai:
            for rxn in mdlutl.model.reactions:
                if rxn.id not in output["reactions"]:
                    continue
                output["reactions"][rxn.id]["ai_analysis"] = {}
                if output["reactions"][rxn.id]["MSID"] != None:
                    other_rxn = self.get_reaction_by_id(output["reactions"][rxn.id]["MSID"])
                    output["reactions"][rxn.id]["ai_analysis"][output["reactions"][rxn.id]["MSID"]] = self.evaluate_reaction_equivalence(rxn, other_rxn, output["reactions"][rxn.id]["Match evidence"])
                for index,other_hit in enumerate(output["reactions"][rxn.id]["Other match equations"]):
                    other_id = other_hit.split(":")[1]
                    other_rxn = self.reaction_id_to_msid(other_id)
                    if other_rxn != None:
                        other_rxn = self.get_reaction_by_id(other_rxn)
                        output["reactions"][rxn.id]["ai_analysis"][other_hit] = self.evaluate_reaction_equivalence(rxn, other_rxn,output["reactions"][rxn.id]["Other match evidence"][index])
        return output

    def match_model_compounds_to_db(
        self, model_or_mdlutl, template="gp", create_dataframe=True, filter_based_on_template=True, annotate_model=False,
        keep_offtemplate_hits=True, offtemplate_penalty=None
    ):
        """Searching all compounds in a model against the ModelSEEDDatabase and a template

        With ``filter_based_on_template`` hits outside the template are dropped.
        When NONE of a compound's hits is in the template, the historical
        behaviour (``keep_offtemplate_hits=True``) keeps every hit and marks the
        compound ``in template = False``; pass ``keep_offtemplate_hits=False``
        to drop them instead, so only template compounds are ever returned.

        ``offtemplate_penalty`` (a number) replaces that filtering: every hit is
        kept, each is marked ``in_template``, and ``adjusted_score`` is its
        score minus the penalty when it is not a template compound.  The
        DataFrame then gains ``hit in template`` and ``adjusted score`` columns
        and is sorted by the adjusted score.
        """
        #Getting template
        if isinstance(template, str):
            template = self.get_template(template)
        mdlutl = self._check_and_convert_model(model_or_mdlutl)
        results = {"matches": {}, "df": None}
        in_template = {}
        for cpd in mdlutl.model.metabolites:
            #First let's break this compound down into a base ID and compartment
            [base_id, compartment, index] = self._parse_id(cpd)
            in_template[cpd.id] = True
            cpdcomp = self._standardize_string(cpd.compartment)
            if cpdcomp in compartment_types:
                cpdcomp = compartment_types[cpdcomp]
            if compartment != cpdcomp:
                self.log_warning(
                    f"Compound {cpd.id} has compartment {cpdcomp} but ID indicates {compartment}"
                )
            #Now we query by ID, alias, formula, charge and score the matches
            matches = {}
            identifiers = [base_id,cpd.name]
            structures = []
            for anno_type in cpd.annotation:
                if anno_type.lower() in ["smiles","inchi","structure","inchikey"]:
                    structures.extend(_annotation_values(cpd.annotation[anno_type]))
                elif anno_type.lower() not in _NON_IDENTIFIER_ANNOTATION_KEYS:
                    # Sets (ModelSEED/KBase objects) AND lists/strings (cobra
                    # JSON models); only sets used to be read, so annotations
                    # of a cobra-loaded model were silently ignored.
                    for item in _annotation_values(cpd.annotation[anno_type]):
                        if item not in identifiers:
                            identifiers.append(item)
            results["matches"][cpd.id] = self.search_compounds(
                query_identifiers=identifiers,
                query_structures=structures,
                query_formula=cpd.formula
            )
            hits_to_remove = []
            for hit in results["matches"][cpd.id]:
                results["matches"][cpd.id][hit]["base_id"] = base_id
                results["matches"][cpd.id][hit]["compartment"] = compartment
                results["matches"][cpd.id][hit]["index"] = index
                results["matches"][cpd.id][hit]["match_name"] = self.biochem_db.compounds.get_by_id(hit).name
                if offtemplate_penalty is not None:
                    hit_in_template = hit in template.compounds
                    results["matches"][cpd.id][hit]["in_template"] = hit_in_template
                    results["matches"][cpd.id][hit]["adjusted_score"] = (
                        results["matches"][cpd.id][hit]["score"] - (0 if hit_in_template else offtemplate_penalty))
                elif filter_based_on_template and hit not in template.compounds:
                    hits_to_remove.append(hit)
            if offtemplate_penalty is not None:
                in_template[cpd.id] = any(h.get("in_template") for h in results["matches"][cpd.id].values())
            elif len(hits_to_remove) < len(results["matches"][cpd.id]):
                for hit in hits_to_remove:
                    del results["matches"][cpd.id][hit]
            else:
                in_template[cpd.id] = False
                if keep_offtemplate_hits:
                    self.log_warning(f"None of the hits for {cpd.id} were in the model template! Leaving all hits in.")
                else:
                    for hit in hits_to_remove:
                        del results["matches"][cpd.id][hit]

        #Now let's create a dataframe showing all the matches for all the compounds
        if create_dataframe:
            df_data = []
            for model_cpd_id, matches in results["matches"].items():
                count = len(matches)
                for matched_cpd_id, match_info in matches.items():
                    df_data.append({
                        "model_compound_id": model_cpd_id,
                        "base_id": match_info["base_id"],
                        "match_count": count,
                        "compartment": match_info["compartment"],
                        "index": match_info["index"],
                        "matched_compound_id": matched_cpd_id,
                        "matched_compound_name": match_info["match_name"],
                        "score": match_info["score"],
                        "id_match": str(match_info["identifier_hits"]),
                        "formula_match": str(match_info["formula_hits"]),
                        "structure_match": str(match_info["structure_hits"]),
                        "in template": in_template[model_cpd_id]
                    })
                    if offtemplate_penalty is not None:
                        df_data[-1]["hit in template"] = match_info["in_template"]
                        df_data[-1]["adjusted score"] = match_info["adjusted_score"]
            results["df"] = pd.DataFrame(df_data)
            # Sort by model compound ID and then by score (descending)
            if not results["df"].empty:
                results["df"] = results["df"].sort_values(
                    ["model_compound_id", "adjusted score" if offtemplate_penalty is not None else "score"],
                    ascending=[True, False]
                ).reset_index(drop=True)
        if annotate_model:
            for cpd in mdlutl.model.metabolites:
                if cpd.id in results["matches"]:
                    cpd.annotation["ModelSEED"] = set()
                    for hit in results["matches"][cpd.id]:
                        cpd.annotation["ModelSEED"].add(hit)
        return results

    def match_model_reactions_to_db(
        self, model_or_mdlutl, template="gp", create_dataframe=True,msmodel=None,filter_based_on_template=True,cpd_match_hits=None
    ):
        """Searching all reactions in a model against the ModelSEEDDatabase and a template"""
        EC_PATTERN = _EC_PATTERN
        #Getting template
        if isinstance(template, str):
            template = self.get_template(template)
        mdlutl = self._check_and_convert_model(model_or_mdlutl)
        results = {"cpd_matches": {}, "rxn_matches": {}, "rxndf": None, "cpddf": None}
        if cpd_match_hits is None:
            cpd_match_hits = self.match_model_compounds_to_db(mdlutl, template, filter_based_on_template=filter_based_on_template)
        results["cpd_matches"] = cpd_match_hits["matches"]
        results["cpddf"] = cpd_match_hits["df"]
        # search_reactions looks compound hits up by the BASE id of each model
        # metabolite (e.g. "atp" for atp_c). It used to be handed the whole
        # {"matches": ..., "df": ...} wrapper, whose keys never equal a base
        # id, so every compound was silently re-searched by its base id alone
        # and the compound matching above (names, annotations, formula, and
        # any pruning by translate_model_to_ms_namespace) never reached it.
        cpd_hits_by_base = self._compound_hits_by_base_id(mdlutl, cpd_match_hits["matches"])
        for rxn in mdlutl.model.reactions:
            if rxn.id[0:3] not in self.const_util_rxn_prefixes():
                #First let's break this reaction down into a base ID and compartment
                [base_id, compartment, index] = self._parse_id(rxn)
                #Now we query by ID, alias, formula, charge and score the matches
                matches = {}
                identifiers = [base_id,rxn.name]
                ec_numbers = []
                for anno_type in rxn.annotation:
                    if anno_type.lower() == "sbo":
                        continue
                    for item in _annotation_values(rxn.annotation[anno_type]):
                        if EC_PATTERN.fullmatch(item.strip()) is not None:
                            ec_numbers.append(item.strip())
                        elif item not in identifiers:
                            identifiers.append(item)
                stoichiometry_data = self._parse_rxn_stoichiometry(rxn)
                results["rxn_matches"][rxn.id] = self.search_reactions(
                    query_identifiers=identifiers,
                    query_ec=ec_numbers,
                    query_stoichiometry=stoichiometry_data,
                    cpd_hits=cpd_hits_by_base
                )
                hits_to_remove = []
                for hit in results["rxn_matches"][rxn.id]:
                    results["rxn_matches"][rxn.id][hit]["base_id"] = base_id
                    results["rxn_matches"][rxn.id][hit]["equation"] = rxn.build_reaction_string(use_metabolite_names=True)
                    results["rxn_matches"][rxn.id][hit]["match_name"] = self.biochem_db.reactions.get_by_id(hit).name
                    results["rxn_matches"][rxn.id][hit]["match_equation"] = self.biochem_db.reactions.get_by_id(hit).build_reaction_string(use_metabolite_names=True)
                    # Initialize gene matching fields (will be populated if msmodel provided)
                    results["rxn_matches"][rxn.id][hit]["msmodel"] = "None"
                    results["rxn_matches"][rxn.id][hit]["gene_mismatches"] = []
                    results["rxn_matches"][rxn.id][hit]["gene_matches"] = []
                    results["rxn_matches"][rxn.id][hit]["ms_gene_mismatches"] = []
                    if hit+"_c" not in template.reactions:
                        results["rxn_matches"][rxn.id][hit]["template"] = False
                        hits_to_remove.append(hit)
                    else:
                        results["rxn_matches"][rxn.id][hit]["template"] = True
                if len(hits_to_remove) < len(results["rxn_matches"][rxn.id]) and filter_based_on_template:
                    for hit in hits_to_remove:
                        del results["rxn_matches"][rxn.id][hit]
                else:
                    self.log_warning(f"None of the hits for {rxn.id} were in the model template! Leaving all hits in.")
                if msmodel is not None:
                    msmodel = self._check_and_convert_model(msmodel)
                    for hit in results["rxn_matches"][rxn.id]:
                        if hit+"_c0" in msmodel.model.reactions:
                            msrxn = msmodel.model.reactions.get_by_id(hit+"_c0")
                            results["rxn_matches"][rxn.id][hit]["msmodel"] = self.reaction_directionality_from_bounds(msrxn)
                            for gene in rxn.genes:
                                for ms_gene in msrxn.genes:
                                    if gene.id == ms_gene.id:
                                        results["rxn_matches"][rxn.id][hit]["score"] += 10
                                        results["rxn_matches"][rxn.id][hit]["gene_matches"].append(gene.id)
                                if gene.id not in results["rxn_matches"][rxn.id][hit]["gene_matches"]:
                                    results["rxn_matches"][rxn.id][hit]["score"] -= 5
                                    results["rxn_matches"][rxn.id][hit]["gene_mismatches"].append(gene.id)
                            for ms_gene in msrxn.genes:
                                if ms_gene.id not in results["rxn_matches"][rxn.id][hit]["gene_matches"] and ms_gene.id[0:4] != "mRNA":
                                    results["rxn_matches"][rxn.id][hit]["score"] -= 5
                                    results["rxn_matches"][rxn.id][hit]["ms_gene_mismatches"].append(ms_gene.id)
        #Now let's create a dataframe showing all the matches for all the compounds
        if create_dataframe:
            df_data = []
            for model_rxn_id, matches in results["rxn_matches"].items():
                count = len(matches)
                for matched_rxn_id, match_info in matches.items():
                    df_data.append({
                        "model_id": model_rxn_id,
                        "base_id": match_info["base_id"],
                        "equation": match_info["equation"],
                        "match_count": count,
                        "matched_reaction_id": matched_rxn_id,
                        "matched_reaction_name": match_info["match_name"],
                        "matched_reaction_equation": match_info["match_equation"],
                        "score": match_info["score"],
                        "id_match": str(match_info["identifier_hits"]),
                        "ec_match": str(match_info["ec_hits"]),
                        "transport_match": str(match_info["transport_scores"]),
                        "equation_match": str(match_info["equation_scores"]),
                        "proton_matches": str(match_info["proton_matches"]),
                        "gene_mismatches": str(match_info["gene_mismatches"]),
                        "ms_gene_mismatches": str(match_info["ms_gene_mismatches"]),
                        "gene_matches": str(match_info["gene_matches"]),
                        "msmodel": str(match_info["msmodel"]),
                        "template": match_info["template"]
                    })
            results["rxndf"] = pd.DataFrame(df_data)
            # Sort by model reaction ID and then by score (descending)
            if not results["rxndf"].empty:
                results["rxndf"] = results["rxndf"].sort_values(
                    ["model_id", "score"],
                    ascending=[True, False]
                ).reset_index(drop=True)
        return results

    # ── Template-targeted matching ──────────────────────────────────────
    #
    # The matchers above search the whole database and treat the template
    # only as a filter.  The methods below make the TEMPLATE's reaction set the
    # candidate pool: every model reaction gets a ranked list of template
    # reactions, each carrying its component evidence, so an equivalent-but-
    # different template reaction (cofactor variant, different H+/H2O
    # balance, obsolete twin, lumped/split step, different transport
    # coupling) is proposed alongside -- and can outrank -- the exact database
    # match.  Scoring policy: TEMPLATE_MATCH_SCORING (module level).

    def _check_and_convert_model(self, model):
        """Wrap ``model`` in MSModelUtil; defers to a co-inherited implementation when present.

        ``ModelStandardizationUtils`` used to rely on ``KBModelUtils`` being
        mixed in for this; on its own it raised AttributeError.
        """
        parent = getattr(super(), "_check_and_convert_model", None)
        if parent is not None:
            return parent(model)
        from .model_helpers import _check_and_convert_model
        return _check_and_convert_model(model)

    def _compound_hits_by_base_id(self, mdlutl, cpd_matches):
        """Re-key ``{model_cpd_id: hits}`` as ``{base_id: hits}`` (the key search_reactions uses)."""
        by_base = {}
        for met in mdlutl.model.metabolites:
            hits = cpd_matches.get(met.id)
            if not hits:
                continue
            merged = by_base.setdefault(self._parse_id(met.id)[0], {})
            for hit, info in hits.items():
                merged.setdefault(hit, info)
        return by_base

    @staticmethod
    def _template_ms_id(trxn):
        """ModelSEED reaction id behind a template reaction (``rxn00148_c`` -> ``rxn00148``)."""
        ref = getattr(trxn, "reference_id", None)
        for cand in (ref, trxn.id):
            if cand:
                m = re.search(r"rxn\d+", str(cand))
                if m:
                    return m.group(0)
        return re.sub(r"_[a-zA-Z]+\d*$", "", trxn.id)

    @staticmethod
    def _split_compartment_id(met_id, compartment=None):
        """``cpd00002_c0`` -> (``cpd00002``, ``c``); an explicit compartment wins."""
        m = re.match(r"^(.+)_([a-zA-Z]+)\d*$", met_id)
        base, comp = (m.group(1), m.group(2)) if m else (met_id, "c")
        if compartment:
            comp = re.sub(r"\d+$", "", str(compartment))
        comp = compartment_types.get(comp.lower(), comp.lower())
        return base, comp

    def _db_linked_ids(self, db_rxn):
        """Template-relevant links of a database reaction (obsolete twin / linked reaction)."""
        if db_rxn is None:
            return []
        links = list(getattr(db_rxn, "linked_reactions", None) or [])
        anno = getattr(db_rxn, "annotation", {}) or {}
        for item in _annotation_values(anno.get("modelseed")):
            links.extend(x.strip() for x in item.split(";") if x.strip())
        data = getattr(db_rxn, "data", None)
        if isinstance(data, dict) and data.get("linked_reaction"):
            links.extend(x.strip() for x in str(data["linked_reaction"]).split(";") if x.strip())
        return [x for x in dict.fromkeys(links) if x != db_rxn.id]

    def build_template_reaction_index(self, template, scoring=None):
        """Index a template's reactions for template-targeted matching (cached per template).

        Each template reaction is described by ITS OWN stoichiometry (the
        template governs what models use; it can differ from the database
        reaction of the same id), plus the database aliases, EC numbers and
        names of its ModelSEED id.
        """
        scoring = scoring or TEMPLATE_MATCH_SCORING
        inside = set(scoring["inside_compartments"])
        generic = set(scoring["generic_compounds"])
        cache = self.__dict__.setdefault("_template_index_cache", {})
        key = (id(template), tuple(sorted(inside)), tuple(sorted(generic)))
        if key in cache and cache[key]["template"] is template:
            return cache[key]
        index = {"template": template, "reactions": {}, "by_ms_id": {}, "by_cpd": {},
                 "by_ec": {}, "by_ec3": {}, "by_name": {}}
        for trxn in template.reactions:
            ms_id = self._template_ms_id(trxn)
            entries = []
            for met, coef in trxn.metabolites.items():
                base, comp = self._split_compartment_id(met.id, getattr(met, "compartment", None))
                entries.append((base, comp, coef))
            net, transport, is_transport = _collapse(entries, inside)
            db_rxn = self.get_reaction_by_id(ms_id)
            names = {trxn.name} if getattr(trxn, "name", None) else set()
            ecs = set()
            if db_rxn is not None:
                names.add(db_rxn.name)
                names.update(str(n) for n in (getattr(db_rxn, "names", None) or []))
                ecs.update(_annotation_values((db_rxn.annotation or {}).get("ec-code")))
            try:
                equation = trxn.build_reaction_string(use_metabolite_names=True)
            except Exception:
                equation = trxn.build_reaction_string()
            info = {
                "id": trxn.id,
                "ms_id": ms_id,
                "name": getattr(trxn, "name", "") or (db_rxn.name if db_rxn is not None else ""),
                "type": getattr(trxn, "type", None),
                "net": net,
                "transport": transport,
                "is_transport": is_transport,
                "core": {c: v for c, v in net.items() if c not in generic},
                "transport_core": {c: v for c, v in transport.items() if c not in generic},
                "chem": {**{c: v for c, v in net.items() if c not in generic},
                         **{_TRANSPORT_KEY + c: v for c, v in transport.items() if c not in generic}},
                "ecs": ecs,
                "equation": equation,
                "db_obsolete": bool(getattr(db_rxn, "is_obsolete", False)) if db_rxn is not None else None,
                "in_database": db_rxn is not None,
            }
            info["charge_balance"], info["charge_detail"] = transport_charge_balance(
                net, transport, self._db_charge, tuple(generic))
            index["reactions"][trxn.id] = info
            index["by_ms_id"].setdefault(ms_id, set()).add(trxn.id)
            for cpd in set(info["core"]) | set(info["transport_core"]):
                index["by_cpd"].setdefault(cpd, set()).add(trxn.id)
            for ec in ecs:
                index["by_ec"].setdefault(ec, set()).add(trxn.id)
                parts = ec.split(".")
                if len(parts) >= 3:
                    index["by_ec3"].setdefault(".".join(parts[:3]), set()).add(trxn.id)
            for name in names:
                std = self._standardize_string(str(name))
                if std:
                    index["by_name"].setdefault(std, set()).add(trxn.id)
        cache[key] = index
        return index

    def _db_exact_signature_index(self, scoring):
        """Database reactions keyed by exact (compartment-collapsed, direction-agnostic) stoichiometry."""
        ignore = tuple(sorted(scoring["exact_db_ignore"]))
        cache = self.__dict__.setdefault("_db_exact_index_cache", {})
        if ignore in cache:
            return cache[ignore]
        index = {}
        for rxn in self.biochem_db.reactions:
            entries = []
            for met, coef in rxn.metabolites.items():
                base, _, comp_index = met.id.rpartition("_")
                entries.append((base, comp_index, coef))
            net, transport, _ = _collapse(entries, {"0"})
            sig = stoichiometry_signature(net, transport, drop=ignore, drop_transport=())
            if sig is not None:
                index.setdefault(sig, set()).add(rxn.id)
        cache[ignore] = index
        return index

    def _db_charge(self, cpd_id):
        """Database charge of a compound (None when unknown)."""
        cpd = self.get_compound_by_id(cpd_id)
        return getattr(cpd, "charge", None) if cpd is not None else None

    def _db_reaction_info(self, db_id, scoring):
        """A database reaction described like a template-index entry (for off-template candidates).

        Compartment index 0 is "inside"; every other index is "outside".
        Cached per reaction and per (inside, generic) setting.
        """
        generic = set(scoring["generic_compounds"])
        cache = self.__dict__.setdefault("_db_reaction_info_cache", {})
        key = (db_id, tuple(sorted(generic)))
        if key in cache:
            return cache[key]
        db_rxn = self.get_reaction_by_id(db_id)
        if db_rxn is None:
            cache[key] = None
            return None
        entries = []
        for met, coef in db_rxn.metabolites.items():
            base, _, comp_index = met.id.rpartition("_")
            entries.append((base or met.id, comp_index, coef))
        net, transport, is_transport = _collapse(entries, {"0"})
        names = {db_rxn.name} if getattr(db_rxn, "name", None) else set()
        names.update(str(n) for n in (getattr(db_rxn, "names", None) or []))
        ecs = set(_annotation_values((db_rxn.annotation or {}).get("ec-code")))
        # names with the database compartment index ("Acetate [0] <=> Acetate [1]"); the
        # database's own name string drops the compartment, which hides what a transport moves
        sides = {-1: [], 1: []}
        for met, coef in db_rxn.metabolites.items():
            label = f"{getattr(met, 'name', None) or met.id} [{met.id.rpartition('_')[2]}]"
            sides[1 if coef > 0 else -1].append(label if abs(coef) == 1 else f"{abs(coef):g} {label}")
        lb, ub = getattr(db_rxn, "lower_bound", -1000), getattr(db_rxn, "upper_bound", 1000)
        arrow = "<=>" if lb < 0 < ub else "-->" if ub > 0 else "<--"
        equation = f"{' + '.join(sides[-1])} {arrow} {' + '.join(sides[1])}"
        info = {
            "id": db_id,
            "ms_id": db_id,
            "name": db_rxn.name or "",
            "type": None,
            "net": net,
            "transport": transport,
            "is_transport": is_transport,
            "core": {c: v for c, v in net.items() if c not in generic},
            "transport_core": {c: v for c, v in transport.items() if c not in generic},
            "chem": {**{c: v for c, v in net.items() if c not in generic},
                     **{_TRANSPORT_KEY + c: v for c, v in transport.items() if c not in generic}},
            "ecs": ecs,
            "std_names": {self._standardize_string(n) for n in names if n},
            "equation": equation,
            "db_obsolete": bool(getattr(db_rxn, "is_obsolete", False)),
            "in_database": True,
        }
        info["charge_balance"], info["charge_detail"] = transport_charge_balance(
            net, transport, self._db_charge, tuple(generic))
        cache[key] = info
        return info

    @staticmethod
    def _compound_candidates(hits, drop_formula_only, template_cpds=None, penalty=0.0):
        """Ranked candidate cpd ids for one model metabolite from its search_compounds hits.

        Every hit is kept; with ``template_cpds`` a hit outside the template
        ranks as if its score were lower by ``penalty``.
        """
        if not hits:
            return []
        strong = [h for h, i in hits.items() if i.get("identifier_hits") or i.get("structure_hits")]
        pool = strong if (strong and drop_formula_only) else list(hits)

        def adjusted(h):
            off = template_cpds is not None and h not in template_cpds
            return hits[h].get("score", 0) - (penalty if off else 0.0)

        return sorted(pool, key=lambda h: (-adjusted(h), h))

    def _model_reaction_profile(self, rxn, cpd_cands, scoring):
        """Collapse a model reaction to base compounds with their candidate ModelSEED ids."""
        inside = set(scoring["inside_compartments"])
        generic = set(scoring["generic_compounds"])
        entries, cands, mets = [], {}, {}
        for met, coef in rxn.metabolites.items():
            base, comp = self._split_compartment_id(met.id, getattr(met, "compartment", None))
            entries.append((base, comp, coef))
            cands.setdefault(base, [])
            for c in cpd_cands.get(met.id, []):
                if c not in cands[base]:
                    cands[base].append(c)
            mets.setdefault(base, []).append(met.id)
        net, transport, is_transport = _collapse(entries, inside)
        outer_membrane = False
        comps = {comp for _, comp, _ in entries}
        if not is_transport and len(comps) > 1 and not (comps & inside):
            outer_membrane = True
            net, transport, is_transport = _collapse(entries, set(scoring["outer_membrane_inside"]))
        generic_of = {b: cands[b][0] for b in cands if cands[b] and cands[b][0] in generic}
        for base in list(transport):
            cands[_TRANSPORT_KEY + base] = [_TRANSPORT_KEY + c for c in cands.get(base, [])]
        core = {b: v for b, v in net.items() if b not in generic_of}
        transport_core = {b: v for b, v in transport.items() if b not in generic_of}
        return {
            "net": net,
            "transport": transport,
            "is_transport": is_transport,
            "outer_membrane": outer_membrane,
            "cands": cands,
            "generic_of": generic_of,
            "core": core,
            "transport_core": transport_core,
            "chem": {**core, **{_TRANSPORT_KEY + b: v for b, v in transport_core.items()}},
            "generic_net": {g: sum(v for b, v in net.items() if generic_of.get(b) == g) for g in generic},
            "generic_transport": {g: sum(v for b, v in transport.items() if generic_of.get(b) == g)
                                  for g in generic},
            "unmapped": sorted(b for b in cands if not cands[b] and not b.startswith(_TRANSPORT_KEY)),
            "entries": entries,
        }

    @staticmethod
    def _cofactor_class_of(cpd):
        for cls, members in COFACTOR_EQUIVALENCE_CLASSES.items():
            if cpd in members:
                return cls
        return None

    def _vector_similarity(self, model_vec, cands, tmpl_vec, sign, credit, use_cofactors):
        """Jaccard-style overlap of a model vector (base ids) and a template vector (cpd ids)."""
        used, matched, coef_diff, variants, unmatched = set(), [], [], [], []
        total = 0.0
        for base, coef in model_vec.items():
            a = sign * coef
            options = [c for c in cands.get(base, []) if c in tmpl_vec and c not in used]
            exact = [c for c in options if abs(tmpl_vec[c] - a) < 1e-6]
            same_side = [c for c in options if tmpl_vec[c] * a > 0]
            if exact:
                used.add(exact[0])
                total += credit["exact"]
                matched.append((base, exact[0]))
            elif same_side:
                used.add(same_side[0])
                total += credit["coefficient_differs"]
                coef_diff.append((base, same_side[0], a, tmpl_vec[same_side[0]]))
            else:
                unmatched.append(base)
        extras = [c for c in tmpl_vec if c not in used]
        if use_cofactors and unmatched and extras:
            still_unmatched = []
            for base in unmatched:
                a = sign * model_vec[base]
                swap = None
                for c in cands.get(base, []):
                    cls = self._cofactor_class_of(c)
                    if cls is None:
                        continue
                    for d in extras:
                        if d != c and self._cofactor_class_of(d) == cls and tmpl_vec[d] * a > 0:
                            swap = (base, c, d, cls)
                            break
                    if swap:
                        break
                if swap:
                    extras.remove(swap[2])
                    total += credit["cofactor_variant"]
                    variants.append(swap)
                else:
                    still_unmatched.append(base)
            unmatched = still_unmatched
        union = len(model_vec) + len(extras)
        score = total / union if union else 1.0
        return score, {"matched": matched, "coefficient_differs": coef_diff,
                       "cofactor_variants": variants, "model_unmatched": unmatched,
                       "template_extra": extras}

    def _score_template_candidate(self, profile, tinfo, scoring):
        """Score one template reaction against one model reaction profile (best direction)."""
        w = scoring["weights"]
        credit = scoring["equation_credit"]
        transport_applies = profile["is_transport"] or tinfo["is_transport"]
        best = None
        for sign in (1, -1):
            eq, eq_ev = self._vector_similarity(profile["chem"], profile["cands"], tinfo["chem"],
                                                sign, credit, True)
            tr, tr_ev = 0.0, {}
            if transport_applies:
                if profile["is_transport"] and tinfo["is_transport"]:
                    tr = 1.0
                else:
                    tr_ev = {"transport_mismatch": "model" if profile["is_transport"] else "template"}
            h_model = sign * profile["generic_net"].get("cpd00067", 0)
            h_tmpl = tinfo["net"].get("cpd00067", 0)
            ht_model = sign * profile["generic_transport"].get("cpd00067", 0)
            ht_tmpl = tinfo["transport"].get("cpd00067", 0)
            w_model = sign * profile["generic_net"].get("cpd00001", 0)
            w_tmpl = tinfo["net"].get("cpd00001", 0)
            proton = 1.0 if abs(h_model - h_tmpl) < 1e-6 and abs(ht_model - ht_tmpl) < 1e-6 else 0.0
            water = 1.0 if abs(w_model - w_tmpl) < 1e-6 else 0.0
            partial = (w["equation"] * eq + (w["transport"] * tr if transport_applies else 0.0)
                       + w["proton_balance"] * proton + w["water_balance"] * water)
            if best is None or partial > best["partial"] + 1e-9:
                best = {"partial": partial, "sign": sign, "equation": eq, "equation_evidence": eq_ev,
                        "transport": tr if transport_applies else None, "transport_evidence": tr_ev,
                        "proton_balance": proton, "water_balance": water,
                        "proton_delta": h_tmpl - h_model, "proton_transport_delta": ht_tmpl - ht_model,
                        "water_delta": w_tmpl - w_model}
        return best

    @staticmethod
    def _proton_coupling(h, species):
        """"symport" / "antiport" / None from transported H+ and summed other-species coefficients."""
        if abs(h) < 1e-9 or abs(species) < 1e-9:
            return None
        return "symport" if h * species > 0 else "antiport"

    def _charge_component(self, profile, tinfo, scoring):
        """Charge-balance component for one candidate, given the model reaction (value, note).

        Scored only when the model reaction is uncoupled diffusion (no H+
        co-transport, no chemistry) across the inner membrane.
        """
        value = tinfo.get("charge_balance")
        if value is None:
            return None, None
        if profile["outer_membrane"]:
            return None, "charge balance not scored: outer-membrane step (porin diffusion)"
        model = self._proton_coupling(profile["generic_transport"].get("cpd00067", 0),
                                      sum(profile["transport_core"].values()))
        if model is not None or profile["core"]:
            return None, None  # the model states its own coupling (or chemistry): proton terms decide
        return value, None

    def _reaction_query(self, rxn, hide_reaction_xrefs):
        """(identifiers, ec_numbers, name) for one model reaction."""
        identifiers, ecs = [], []
        if not hide_reaction_xrefs:
            identifiers.append(self._parse_id(rxn.id)[0])
        for anno_type, value in (rxn.annotation or {}).items():
            key = anno_type.lower()
            if key == "sbo":
                continue
            for item in _annotation_values(value):
                item = item.strip()
                if key in ("ec-code", "ec") or _EC_PATTERN.fullmatch(item):
                    ecs.append(re.sub(r"^EC\s*", "", item, flags=re.I))
                elif not hide_reaction_xrefs and item not in identifiers:
                    identifiers.append(item)
        return identifiers, list(dict.fromkeys(ecs)), (rxn.name or "")

    def _exact_db_matches(self, profile, scoring):
        """Database reactions whose stoichiometry equals the model reaction's (H+ aside)."""
        import itertools

        if profile["unmapped"]:
            return set()
        index = self._db_exact_signature_index(scoring)
        bases = sorted(b for b in profile["cands"] if not b.startswith(_TRANSPORT_KEY))
        options = [list(profile["cands"][b][:4]) for b in bases]
        limit = scoring["exact_db_max_combinations"]
        while True:
            n = 1
            for opt in options:
                n *= len(opt)
            if n <= limit:
                break
            longest = max(range(len(options)), key=lambda i: len(options[i]))
            options[longest] = options[longest][:-1]
        found = set()
        ignore = tuple(scoring["exact_db_ignore"])
        inside = set(scoring["outer_membrane_inside"] if profile["outer_membrane"]
                     else scoring["inside_compartments"])
        for combo in itertools.product(*options):
            assign = dict(zip(bases, combo))
            entries = [(assign[b], comp, coef) for b, comp, coef in profile["entries"]]
            net, transport, _ = _collapse(entries, inside)
            sig = stoichiometry_signature(net, transport, drop=ignore, drop_transport=())
            if sig is not None:
                found |= index.get(sig, set())
        return found

    def match_model_reactions_to_template(
        self,
        model_or_mdlutl,
        template="gn",
        top_k=None,
        hide_reaction_xrefs=False,
        scoring=None,
        cpd_match_hits=None,
        reaction_ids=None,
        create_dataframe=True,
        run_db_search=True,
        include_offtemplate=True,
    ):
        """Rank TEMPLATE reactions -- and off-template database reactions -- for every model reaction.

        Unlike ``match_model_reactions_to_db`` (which searches the database and
        filters by the template), the template's reaction set is the main
        candidate pool here, and each template reaction is compared through its
        own template stoichiometry.  An exact database match that is in the
        template is a strong candidate but competes on the same scale as any
        equivalent template alternative; both appear in the ranked list.

        With ``include_offtemplate`` (the default) the list also carries the
        non-obsolete database reactions that are NOT in the template but that
        the alias index, ``search_reactions`` or the exact-stoichiometry index
        turn up.  They are scored on the same components from their database
        stoichiometry, minus ``scoring["offtemplate_reaction_penalty"]``, and
        flagged ``in_template=False``: a model reaction with no template
        equivalent then shows its real match rather than only template
        reactions.  ``include_offtemplate=False`` gives the template-only list.

        Args:
            model_or_mdlutl: cobra Model or MSModelUtil.
            template: MSTemplate object, or an id/ref resolved by ``get_template``.
            top_k: candidates kept per reaction (default ``scoring["top_k"]``, 25).
            hide_reaction_xrefs: drop the model reaction's id and every reaction
                cross-reference annotation (BiGG/KEGG/ModelSEED/MetaNetX/Rhea/
                BioCyc ...) from the query; name, EC and equation remain.  For
                held-out evaluation, so the gold alias cannot leak.
            scoring: override for ``TEMPLATE_MATCH_SCORING``.
            cpd_match_hits: output of ``match_model_compounds_to_db`` to reuse.
            reaction_ids: restrict to these model reaction ids (default: every
                reaction whose id prefix is not in ``const_util_rxn_prefixes``).
            create_dataframe: also return a long-format DataFrame (``df``).
            run_db_search: also run the database-wide ``search_reactions`` and
                use its hits (mapped into the template, and as off-template
                candidates) as extra candidates.
            include_offtemplate: also rank off-template database reactions.

        Returns:
            dict with ``reactions`` ({model_rxn_id: record}), ``cpd_matches``,
            ``template_compound_matches``, ``df``, ``scoring`` and ``template``.
            Each record holds ``candidates``: ranked dicts with ``rank``,
            ``reaction_id`` (template reaction id, or database id when off the
            template), ``template_reaction_id`` (None off the template),
            ``ms_id``, ``in_template``, ``score`` (after any penalty),
            ``raw_score``, ``penalty``, ``components`` (per-component scores),
            ``evidence``, ``reasons``, ``is_exact_db_match``, ``equation`` and
            ``match_class``: ``"exact_db_match"`` / ``"template_alternative"``
            (template reactions) or ``"offtemplate_exact_db_match"`` /
            ``"offtemplate_reaction"``.  Each record also has
            ``exact_db_matches`` (all exact database matches, in or out of the
            template), ``exact_db_in_template`` and ``db_search_top``.
        """
        scoring = scoring or TEMPLATE_MATCH_SCORING
        weights = scoring["weights"]
        top_k = top_k or scoring["top_k"]
        if isinstance(template, str):
            template = self.get_template(template)
        mdlutl = self._check_and_convert_model(model_or_mdlutl)
        tindex = self.build_template_reaction_index(template, scoring)
        template_cpds = {c.id for c in template.compounds}
        cpd_penalty = scoring["offtemplate_compound_penalty"]
        rxn_penalty = scoring["offtemplate_reaction_penalty"]

        if cpd_match_hits is None:
            cpd_match_hits = self.match_model_compounds_to_db(
                mdlutl, template, create_dataframe=False, filter_based_on_template=False,
                offtemplate_penalty=cpd_penalty)
        cpd_matches = cpd_match_hits["matches"]
        cpd_cands = {mid: self._compound_candidates(hits, scoring["drop_formula_only_when_strong"],
                                                    template_cpds, cpd_penalty)
                     for mid, hits in cpd_matches.items()}
        template_compound_matches = {
            mid: [{"cpd": c, "score": cpd_matches[mid][c].get("score"), "in_template": c in template_cpds,
                   "adjusted_score": cpd_matches[mid][c].get("score", 0) - (0 if c in template_cpds else cpd_penalty)}
                  for c in cands]
            for mid, cands in cpd_cands.items()
        }
        cpd_hits_by_base = self._compound_hits_by_base_id(mdlutl, cpd_matches) if run_db_search else None

        if reaction_ids is None:
            prefixes = self.const_util_rxn_prefixes()
            rxns = [r for r in mdlutl.model.reactions if r.id[0:3] not in prefixes]
        else:
            wanted = set(reaction_ids)
            rxns = [r for r in mdlutl.model.reactions if r.id in wanted]

        def offtemplate_ok(db_id):
            """A non-obsolete database reaction that is not in the template."""
            if not include_offtemplate or db_id in tindex["by_ms_id"]:
                return False
            info = self._db_reaction_info(db_id, scoring)
            return info is not None and not info["db_obsolete"]

        identifier_hash = self.rxn_identifier_hash
        results = {}
        for rxn in rxns:
            profile = self._model_reaction_profile(rxn, cpd_cands, scoring)
            identifiers, ecs, name = self._reaction_query(rxn, hide_reaction_xrefs)
            sources = {}     # template reaction id -> {component: (credit, reason)}
            db_sources = {}  # off-template database id -> {component: (credit, reason)}

            def add(tid, component, value, reason, pool=sources):
                slot = pool.setdefault(tid, {})
                if component not in slot or value > slot[component][0]:
                    slot[component] = (value, reason)

            # identifier / alias evidence
            for item in identifiers:
                std = self._standardize_string(item)
                hit = identifier_hash.get(std)
                if not hit or str(hit["type"]).endswith("ec-code"):
                    continue
                for db_id in hit["ids"]:
                    if db_id in tindex["by_ms_id"]:
                        for tid in tindex["by_ms_id"][db_id]:
                            add(tid, "identifier", scoring["identifier_credit"]["direct"],
                                f"alias {item} ({hit['type']}) -> {db_id}")
                    else:
                        for linked in self._db_linked_ids(self.get_reaction_by_id(db_id)):
                            for tid in tindex["by_ms_id"].get(linked, ()):
                                add(tid, "identifier", scoring["identifier_credit"]["linked"],
                                    f"alias {item} -> {db_id} (not in template), linked to {linked}")
                        if offtemplate_ok(db_id):
                            add(db_id, "identifier", scoring["identifier_credit"]["direct"],
                                f"alias {item} ({hit['type']}) -> {db_id}", db_sources)
            # EC evidence
            for ec in ecs:
                for tid in tindex["by_ec"].get(ec, ()):
                    add(tid, "ec", scoring["ec_credit"]["full"], f"EC {ec}")
                parts = ec.split(".")
                if len(parts) >= 3:
                    ec3 = ".".join(p for p in parts[:3])
                    for tid in tindex["by_ec3"].get(ec3, ()):
                        add(tid, "ec", scoring["ec_credit"]["third_level"], f"EC third level {ec3}")
            # name evidence
            std_name = self._standardize_string(name) if name else ""
            for tid in tindex["by_name"].get(std_name, ()) if std_name else ():
                add(tid, "name", 1.0, f"name '{name}'")

            # exact database matches (compartment-collapsed, H+ aside)
            exact = self._exact_db_matches(profile, scoring)
            for db_id in exact:
                for tid in tindex["by_ms_id"].get(db_id, ()):
                    sources.setdefault(tid, {})
                if offtemplate_ok(db_id):
                    db_sources.setdefault(db_id, {})

            # Chris's database-wide search, mapped into the template; its
            # off-template hits are off-template candidates (in search order)
            db_top = []
            searched_off = []
            if run_db_search:
                try:
                    stoich = self._parse_rxn_stoichiometry(rxn) if hasattr(self, "_parse_rxn_stoichiometry") else None
                    db_hits = self.search_reactions(
                        query_identifiers=identifiers, query_ec=ecs,
                        query_stoichiometry=stoich, cpd_hits=cpd_hits_by_base)
                except Exception as exc:  # never let the database side sink the template ranking
                    self.log_warning(f"search_reactions failed for {rxn.id}: {exc}")
                    db_hits = {}
                ranked_db = sorted(db_hits, key=lambda h: (-db_hits[h]["score"], h))
                for db_id in ranked_db:
                    in_tmpl = db_id in tindex["by_ms_id"]
                    if len(db_top) < 5:
                        db_top.append({"id": db_id, "score": db_hits[db_id]["score"], "in_template": in_tmpl})
                    targets = tindex["by_ms_id"].get(db_id, ()) if in_tmpl else [
                        t for linked in self._db_linked_ids(self.get_reaction_by_id(db_id))
                        for t in tindex["by_ms_id"].get(linked, ())]
                    for tid in targets:
                        sources.setdefault(tid, {})
                    if not in_tmpl and db_id not in db_sources and offtemplate_ok(db_id):
                        searched_off.append(db_id)
            room = max(0, scoring["max_offtemplate_db_candidates"] - len(db_sources))
            for db_id in searched_off[:room]:
                db_sources.setdefault(db_id, {})
            # EC and name evidence for the off-template candidates, read off each one
            for db_id in db_sources:
                info = self._db_reaction_info(db_id, scoring)
                info_ec3 = {".".join(e.split(".")[:3]) for e in info["ecs"] if len(e.split(".")) >= 3}
                for ec in ecs:
                    if ec in info["ecs"]:
                        add(db_id, "ec", scoring["ec_credit"]["full"], f"EC {ec}", db_sources)
                    elif len(ec.split(".")) >= 3 and ".".join(ec.split(".")[:3]) in info_ec3:
                        add(db_id, "ec", scoring["ec_credit"]["third_level"],
                            f"EC third level {'.'.join(ec.split('.')[:3])}", db_sources)
                if std_name and std_name in info["std_names"]:
                    add(db_id, "name", 1.0, f"name '{name}'", db_sources)

            # compound-overlap candidates: template reactions sharing compounds
            model_keys = set(profile["core"]) | set(profile["transport_core"])
            overlap = {}
            for base in model_keys:
                touched = set()
                for c in profile["cands"].get(base, []):
                    touched |= tindex["by_cpd"].get(c, set())
                for tid in touched:
                    overlap[tid] = overlap.get(tid, 0) + 1
            if overlap:
                def jacc(tid):
                    t = tindex["reactions"][tid]
                    size = len(set(t["core"]) | set(t["transport_core"]))
                    return overlap[tid] / (len(model_keys) + size - overlap[tid] or 1)
                for tid in sorted(overlap, key=lambda t: (-jacc(t), t))[:scoring["max_overlap_candidates"]]:
                    sources.setdefault(tid, {})

            candidates = []
            pools = [(tid, src, True) for tid, src in sources.items()]
            pools += [(db_id, src, False) for db_id, src in db_sources.items()]
            for cid, src, in_template in pools:
                tinfo = tindex["reactions"][cid] if in_template else self._db_reaction_info(cid, scoring)
                chem = self._score_template_candidate(profile, tinfo, scoring)
                charge_value, charge_note = self._charge_component(profile, tinfo, scoring)
                comp = {
                    "equation": chem["equation"],
                    "transport": chem["transport"],
                    "identifier": src.get("identifier", (0.0, None))[0],
                    "ec": src.get("ec", (0.0, None))[0],
                    "name": src.get("name", (0.0, None))[0],
                    "proton_balance": chem["proton_balance"],
                    "water_balance": chem["water_balance"],
                    "charge_balance": charge_value,
                    "exact_db_match": 1.0 if tinfo["ms_id"] in exact else 0.0,
                }
                if not any((comp[k] or 0) > 0 for k in scoring["evidence_components"]):
                    continue
                raw_score = sum(weights[k] * v for k, v in comp.items() if v is not None)
                penalty = 0.0 if in_template else rxn_penalty
                other = "template" if in_template else "database"
                reasons = [v[1] for v in src.values() if v[1]]
                ev = chem["equation_evidence"]
                if comp["exact_db_match"]:
                    reasons.append(f"exact database match ({tinfo['ms_id']})")
                if not in_template:
                    reasons.append(f"not in the template (penalty {penalty:g})")
                if ev["model_unmatched"] or ev["template_extra"] or ev["coefficient_differs"] or ev["cofactor_variants"]:
                    reasons.append(f"equation overlap {chem['equation']:.2f}")
                else:
                    reasons.append("equation identical (H+/H2O aside)")
                for base, c, d, cls in ev["cofactor_variants"]:
                    reasons.append(f"cofactor variant {cls}: model {base}={c} vs {other} {d}")
                for base, c, a, b in ev["coefficient_differs"]:
                    reasons.append(f"coefficient differs for {c}: model {a:g} vs {other} {b:g}")
                if ev["model_unmatched"]:
                    reasons.append(f"model compounds absent from {other} reaction: " + ",".join(ev["model_unmatched"]))
                if ev["template_extra"]:
                    reasons.append(f"{other} reaction has extra compounds: " + ",".join(ev["template_extra"]))
                if abs(chem["proton_delta"]) > 1e-6:
                    reasons.append(f"H+ differs by {chem['proton_delta']:g}")
                if abs(chem["proton_transport_delta"]) > 1e-6:
                    reasons.append(f"H+ coupling differs by {chem['proton_transport_delta']:g}")
                if abs(chem["water_delta"]) > 1e-6:
                    reasons.append(f"H2O differs by {chem['water_delta']:g}")
                if chem["transport"] is not None:
                    tev = chem["transport_evidence"]
                    if "transport_mismatch" in tev:
                        who = tev["transport_mismatch"] if in_template or tev["transport_mismatch"] == "model" else "database"
                        reasons.append(f"only the {who} reaction is a transport")
                    else:
                        reasons.append("both are transports")
                if charge_note:
                    reasons.append(charge_note)
                elif comp["charge_balance"] is not None:
                    det = tinfo["charge_detail"]
                    if comp["charge_balance"] >= 1.0 - 1e-9:
                        reasons.append("charge-balanced transport (net charge moved 0)")
                    elif comp["charge_balance"] <= 1e-9:
                        reasons.append(f"charged species moved without charge balance "
                                       f"(net charge {det['net_charge_moved']:g})")
                    else:
                        reasons.append(f"partly charge-balanced transport (net charge {det['net_charge_moved']:g} "
                                       f"of {det['species_charge_moved']:g})")
                if in_template and tinfo["db_obsolete"]:
                    reasons.append(f"{tinfo['ms_id']} is obsolete in the database")
                if profile["outer_membrane"]:
                    reasons.append("outer-membrane step (outside<->periplasm) compared as a "
                                   "cytosol<->extracellular transport")
                is_exact = bool(comp["exact_db_match"])
                candidates.append({
                    "reaction_id": cid,
                    "template_reaction_id": cid if in_template else None,
                    "ms_id": tinfo["ms_id"],
                    "in_template": in_template,
                    "score": round(raw_score - penalty, 4),
                    "raw_score": round(raw_score, 4),
                    "penalty": penalty,
                    "components": comp,
                    "evidence": {"equation": ev, "transport": chem["transport_evidence"],
                                 "direction": chem["sign"], "proton_delta": chem["proton_delta"],
                                 "water_delta": chem["water_delta"]},
                    "reasons": reasons,
                    "is_exact_db_match": is_exact,
                    "match_class": (("exact_db_match" if is_exact else "template_alternative") if in_template
                                    else ("offtemplate_exact_db_match" if is_exact else "offtemplate_reaction")),
                    "equation": tinfo["equation"],
                    "reaction_name": tinfo["name"],
                    "template_equation": tinfo["equation"] if in_template else None,
                    "template_name": tinfo["name"] if in_template else None,
                    "template_type": tinfo["type"],
                })
            # ties: template before off-template, then exact first, fewer extras, id
            candidates.sort(key=lambda c: (-c["score"], not c["in_template"], not c["is_exact_db_match"],
                                           len(c["evidence"]["equation"]["template_extra"]),
                                           c["reaction_id"]))
            candidates = candidates[:top_k]
            for i, cand in enumerate(candidates, 1):
                cand["rank"] = i
            try:
                model_equation = rxn.build_reaction_string(use_metabolite_names=True)
            except Exception:
                model_equation = rxn.build_reaction_string()
            results[rxn.id] = {
                "model_reaction": rxn.id,
                "name": rxn.name,
                "equation": model_equation,
                "is_transport": profile["is_transport"],
                "outer_membrane_step": profile["outer_membrane"],
                "unmapped_metabolites": profile["unmapped"],
                "exact_db_matches": sorted(exact),
                "exact_db_in_template": sorted(e for e in exact if e in tindex["by_ms_id"]),
                "db_search_top": db_top,
                "n_candidates_scored": len(sources) + len(db_sources),
                "n_offtemplate_scored": len(db_sources),
                "candidates": candidates,
            }

        output = {
            "reactions": results,
            "cpd_matches": cpd_matches,
            "template_compound_matches": template_compound_matches,
            "df": None,
            "scoring": scoring,
            "template": getattr(getattr(template, "info", None), "reference", None) or getattr(template, "id", None),
        }
        if create_dataframe:
            rows = []
            for rid, rec in results.items():
                for cand in rec["candidates"]:
                    rows.append({
                        "model_id": rid,
                        "model_equation": rec["equation"],
                        "rank": cand["rank"],
                        "reaction_id": cand["reaction_id"],
                        "template_reaction_id": cand["template_reaction_id"],
                        "ms_id": cand["ms_id"],
                        "in_template": cand["in_template"],
                        "score": cand["score"],
                        "raw_score": cand["raw_score"],
                        "penalty": cand["penalty"],
                        "match_class": cand["match_class"],
                        "is_exact_db_match": cand["is_exact_db_match"],
                        **{f"{k}_score": v for k, v in cand["components"].items()},
                        "equation": cand["equation"],
                        "reasons": "; ".join(cand["reasons"]),
                    })
            output["df"] = pd.DataFrame(rows)
        return output

    def check_for_perfect_matches(self, matches, cpd_translations):
        """Check for perfect matches in reaction matching results.

        Evaluates both equation-based matches and transport reaction matches.
        A perfect match is one where all compounds match (or only H+ differs).

        Args:
            matches: Dict of {ms_rxn_id: match_info} from reaction search
            cpd_translations: Dict of {model_cpd_id: [ms_cpd_id, info]} translations

        Returns:
            [ms_rxn_id, match_type] if a single best match found, None otherwise
        """
        output = None
        perfect_matches = {}

        for ms_rxn_id, match_info in matches.items():
            is_perfect = False
            match_type = "equation"

            # Check equation-based matches
            if "equation_scores" in match_info and len(match_info["equation_scores"]) > 3:
                unmatched = match_info["equation_scores"][3]
                if len(unmatched) == 0:
                    is_perfect = True
                elif len(unmatched) == 1:
                    # Allow if only H+ is unmatched
                    unmatched_id = list(unmatched.keys())[0]
                    if unmatched_id in cpd_translations and cpd_translations[unmatched_id][0] == "cpd00067":
                        is_perfect = True
                    elif unmatched_id == "h" or unmatched_id == "cpd00067":
                        is_perfect = True

            # Check transport reaction matches
            if "transport_scores" in match_info and len(match_info["transport_scores"]) > 0:
                transport_scores = match_info["transport_scores"]
                # transport_scores format: [match_fraction, num_compounds, direction_match, unmatched_substrates, unmatched_products]
                if len(transport_scores) >= 3:
                    match_fraction = transport_scores[0]
                    # Perfect transport match: fraction is 1.0 (all compounds matched)
                    if match_fraction == 1.0:
                        # Check for unmatched compounds in positions 3 and 4 if they exist
                        has_unmatched = False
                        if len(transport_scores) > 3 and transport_scores[3] and len(transport_scores[3]) > 0:
                            has_unmatched = True
                        if len(transport_scores) > 4 and transport_scores[4] and len(transport_scores[4]) > 0:
                            has_unmatched = True
                        if not has_unmatched:
                            is_perfect = True
                            match_type = "transport"

            if is_perfect:
                perfect_matches[ms_rxn_id] = match_info

        if len(perfect_matches) == 1:
            ms_rxn_id = list(perfect_matches.keys())[0]
            output = [ms_rxn_id, "only_match"]
        elif len(perfect_matches) > 1:
            # Multiple perfect matches - pick the best one based on cpd translations, score, and template
            best_hit = None
            least_mismatches = None
            most_matches = None
            best_score = None
            best_template = None

            for ms_rxn_id, match_info in perfect_matches.items():
                cpd_translation_match = 0
                cpd_mismatch = 0

                # Check equation_scores for compound matches
                if "equation_scores" in match_info and len(match_info["equation_scores"]) > 4:
                    for model_cpd_id in match_info["equation_scores"][4]:
                        ms_cpd_id = match_info["equation_scores"][4][model_cpd_id]
                        if model_cpd_id in cpd_translations:
                            if isinstance(cpd_translations[model_cpd_id], list):
                                if cpd_translations[model_cpd_id][0] == ms_cpd_id:
                                    cpd_translation_match += 1
                                else:
                                    cpd_mismatch += 1
                            elif cpd_translations[model_cpd_id] == ms_cpd_id:
                                cpd_translation_match += 1
                            else:
                                cpd_mismatch += 1
                        else:
                            cpd_mismatch += 1

                # Get the original match score for tiebreaking
                current_score = matches[ms_rxn_id].get("score", 0)

                # Scoring logic: prefer fewer mismatches, then more matches, then higher score, then template
                if least_mismatches is None or cpd_mismatch < least_mismatches:
                    least_mismatches = cpd_mismatch
                    most_matches = cpd_translation_match
                    best_score = current_score
                    best_hit = ms_rxn_id
                    best_template = matches[ms_rxn_id].get("template", False)
                elif cpd_mismatch == least_mismatches:
                    if most_matches is None or cpd_translation_match > most_matches:
                        most_matches = cpd_translation_match
                        best_score = current_score
                        best_hit = ms_rxn_id
                        best_template = matches[ms_rxn_id].get("template", False)
                    elif cpd_translation_match == most_matches:
                        # Use match score as tiebreaker
                        if best_score is None or current_score > best_score:
                            best_score = current_score
                            best_hit = ms_rxn_id
                            best_template = matches[ms_rxn_id].get("template", False)
                        elif current_score == best_score:
                            # Prefer template reactions as final tiebreaker
                            if matches[ms_rxn_id].get("template", False) and not best_template:
                                best_hit = ms_rxn_id
                                best_template = True

            if best_hit:
                output = [best_hit, str(most_matches or 0) + "/" + str(least_mismatches or 0)]

        return output

    def analyze_compound_matches(self, matches):
        strong_matches = []
        formula_only_matches = []
        for ms_cpd_id, match_info in matches.items():
            has_id_match = match_info.get("identifier_hits", []) and len(match_info["identifier_hits"]) > 0
            has_structure_match = match_info.get("structure_hits", []) and len(match_info["structure_hits"]) > 0
            has_formula_match = match_info.get("formula_hits", []) and len(match_info["formula_hits"]) > 0
            if has_id_match or has_structure_match:
                strong_matches.append(ms_cpd_id)
            elif has_formula_match:
                formula_only_matches.append(ms_cpd_id)
        return strong_matches, formula_only_matches


    def translate_model_to_ms_namespace(
        self,
        model_or_mdlutl,
        template="gn",
        remove_periplasm=True,
        max_iterations=10
    ):
        """Translate model compound and reaction IDs to ModelSEED namespace iteratively.

        This function performs an iterative translation of model compounds and reactions
        to ModelSEED IDs, starting with unique matches and progressively handling
        ambiguous cases.

        Args:
            model_or_mdlutl: Model or MSModelUtil object to translate
            template: Template to use for matching (default: "gn")
            remove_periplasm: Whether to remove periplasm compartment first (default: True)
            max_iterations: Maximum number of matching iterations (default: 10)

        Returns:
            Dict containing:
                - cpd_translations: Final compound ID mappings {model_id: ms_id}
                - rxn_translations: Final reaction ID mappings {model_id: (ms_id, direction)}
                - proposed_matches: Ambiguous matches for user review
                - iteration_log: Log of what happened in each iteration
                - match_stats: Statistics about the translation process
        """
        mdlutl = self._check_and_convert_model(model_or_mdlutl)

        # Step 1: Optionally remove periplasm compartment
        if remove_periplasm:
            self.log_info("Removing periplasm compartment")
            mdlutl = self.remove_model_periplasm_compartment(mdlutl)

        # Step 2: Get template
        if isinstance(template, str):
            template = self.get_template(template)

        # Step 3: Match compounds
        cpd_matches = self.match_model_compounds_to_db(
            mdlutl,
            template=template,
            filter_based_on_template=True,
            create_dataframe=False
        )
        cpd_matches = cpd_matches["matches"]
        #Removing formula-only matches when strong matches exist
        for model_cpd_id, matches in cpd_matches.items():
            if matches is not None and len(matches) > 1:
                strong_matches, formula_only_matches = self.analyze_compound_matches(matches)

                # If we have strong matches, remove formula-only matches from cpd_matches
                if len(strong_matches) > 0 and len(formula_only_matches) > 0:
                    for formula_cpd_id in formula_only_matches:
                        del matches[formula_cpd_id]
                    self.log_info(
                        f"Compound {model_cpd_id}: Removed {len(formula_only_matches)} formula-only matches, "
                        f"keeping {len(strong_matches)} strong matches"
                    )

        # Step 4: Match reactions
        # Initialize tracking structures  # {model_cpd_id: ms_cpd_id}
        rxn_translations = {}  # {model_rxn_id: (ms_rxn_id, direction)}
        cpd_translations = {}
        conflicts = {}
        iteration_log = []
        iterate = True
        while (iterate == True):
            new_cpd_matchs = 0
            new_rxn_matchs = 0
            for model_cpd_id, matches in cpd_matches.items():
                if matches is not None and len(matches) >= 1:
                    strong_matches, formula_only_matches = self.analyze_compound_matches(matches)
                    if len(strong_matches) == 1:
                       if model_cpd_id not in cpd_translations:
                           cpd_translations[model_cpd_id] = [strong_matches[0],{"only strong match": True,"equation_match": []}]
                           cpd_translations[matches[strong_matches[0]]["base_id"]] = [strong_matches[0],{"only strong match": True,"equation_match": []}]
                           new_cpd_matchs += 1
            rxn_translation_count = 0
            rxn_matches = self.match_model_reactions_to_db(
                mdlutl,
                template=template,
                filter_based_on_template=True,
                cpd_match_hits={"matches":cpd_matches,"df":None},
                create_dataframe=False
            )
            rxn_matches = rxn_matches["rxn_matches"]
            #Removing formula-only matches when strong matches exist
            for model_rxn_id, matches in rxn_matches.items():
                if model_rxn_id not in rxn_translations and matches is not None:
                    output = self.check_for_perfect_matches(matches,cpd_translations)
                    if output is not None:
                        new_rxn_matchs += 1
                        rxn_translations[model_rxn_id] = output
                        match_info = matches[output[0]]
                        if "equation_scores" in match_info and len(match_info["equation_scores"]) > 4:
                            for model_cpd_id in match_info["equation_scores"][4]:
                                if model_cpd_id not in cpd_translations:
                                    cpd_translations[model_cpd_id] = match_info["equation_scores"][4][model_cpd_id]
                                    new_cpd_matchs += 1
                                    #Removing all other matching compounds to reduce ambiguity
                                    if model_cpd_id in cpd_matches:
                                        mdlcpdmatches = cpd_matches[model_cpd_id]
                                        for mdlcpd_id, mdlcpd_matches in mdlcpdmatches.items():
                                            if mdlcpd_id != match_info["equation_scores"][4][model_cpd_id]:
                                                del mdlcpdmatches[mdlcpd_id]
            if (new_cpd_matchs == 0 and new_rxn_matchs == 0):
                iterate = False
        return (cpd_translations,rxn_translations,cpd_matches,rxn_matches)

    def apply_translation_to_model(
        self,
        model_or_mdlutl,
        translation_results,
        user_approved_matches=None,
        organism_indices=None
    ):
        """Apply ModelSEED namespace translations to a model.

        This function renames compounds and reactions in the model based on
        the translation results from translate_model_to_ms_namespace.

        Naming conventions:
        - Metabolites: h[c] -> cpd00067_c0, h[env] -> cpd00067_e0
        - Reactions: ANME_1 -> rxn05467_c1, SRB_3 -> rxn08173_c2
        - Compartment index is based on organism (1 for ANME, 2 for SRB by default)
        - Stoichiometry is NOT changed - only IDs are updated

        Args:
            model_or_mdlutl: Model or MSModelUtil object to modify
            translation_results: Tuple from translate_model_to_ms_namespace:
                (cpd_translations, rxn_translations, cpd_matches, rxn_matches)
            user_approved_matches: Optional dict of user-approved proposed matches
                {model_rxn_id: [ms_rxn_id, match_type]}
            organism_indices: Dict mapping organism prefix to compartment index
                Default: {"ANME": "1", "SRB": "2"}

        Returns:
            Dict with statistics about what was changed
        """
        mdlutl = self._check_and_convert_model(model_or_mdlutl)

        # Handle both tuple format (from translate_model_to_ms_namespace) and dict format
        if isinstance(translation_results, tuple):
            cpd_translations = translation_results[0]
            rxn_translations = translation_results[1]
        else:
            cpd_translations = translation_results.get("cpd_translations", translation_results.get(0, {}))
            rxn_translations = translation_results.get("rxn_translations", translation_results.get(1, {}))

        # Default organism indices
        if organism_indices is None:
            organism_indices = {"ANME": "1", "SRB": "2"}

        # Add user-approved matches if provided
        if user_approved_matches:
            for model_rxn_id, match_info in user_approved_matches.items():
                if isinstance(match_info, (list, tuple)):
                    rxn_translations[model_rxn_id] = match_info
                else:
                    rxn_translations[model_rxn_id] = [match_info, "user_approved"]

        # Count total compounds and reactions in model for fraction calculation
        total_compounds = len(mdlutl.model.metabolites)
        total_reactions = len(mdlutl.model.reactions)

        stats = {
            "compounds_renamed": 0,
            "reactions_renamed": 0,
            "reactions_reversed": 0,
            "compound_mapping": {},
            "reaction_mapping": {},
            "total_compounds": total_compounds,
            "total_reactions": total_reactions,
            "compound_fraction": 0.0,
            "reaction_fraction": 0.0,
            "untranslated_compounds": [],
            "untranslated_reactions": []
        }

        # Track which metabolites and reactions have translations
        translated_cpd_ids = set()
        translated_rxn_ids = set()

        # Map compartments to ModelSEED style
        compartment_map = {
            "c": "c",
            "e": "e",
            "p": "p",
            "m": "m",
            "env": "e",  # environment -> extracellular
        }

        # Apply compound translations
        self.log_info("Applying compound translations")

        # First pass: build mapping of new IDs to handle duplicates
        new_id_to_originals = {}
        for model_cpd_id in cpd_translations:
            if model_cpd_id not in mdlutl.model.metabolites:
                continue

            cpd = mdlutl.model.metabolites.get_by_id(model_cpd_id)
            [base_id, compartment, index] = self._parse_id(cpd)

            # Get the ModelSEED compound ID
            ms_cpd_info = cpd_translations[model_cpd_id]
            if isinstance(ms_cpd_info, list):
                ms_cpd_id = ms_cpd_info[0]
            else:
                ms_cpd_id = ms_cpd_info

            # Map compartment to ModelSEED style
            ms_compartment = compartment_map.get(compartment.lower(), compartment)

            # Build new ID: cpd00067_c0 (compartment index is 0 for metabolites)
            new_cpd_id = f"{ms_cpd_id}_{ms_compartment}0"

            if new_cpd_id not in new_id_to_originals:
                new_id_to_originals[new_cpd_id] = []
            new_id_to_originals[new_cpd_id].append(model_cpd_id)

        # Second pass: rename compounds
        for model_cpd_id in cpd_translations:
            if model_cpd_id not in mdlutl.model.metabolites:
                continue

            cpd = mdlutl.model.metabolites.get_by_id(model_cpd_id)
            [base_id, compartment, index] = self._parse_id(cpd)

            ms_cpd_info = cpd_translations[model_cpd_id]
            if isinstance(ms_cpd_info, list):
                ms_cpd_id = ms_cpd_info[0]
            else:
                ms_cpd_id = ms_cpd_info

            ms_compartment = compartment_map.get(compartment.lower(), compartment)
            new_cpd_id = f"{ms_cpd_id}_{ms_compartment}0"

            # Handle duplicates
            originals_for_new_id = new_id_to_originals.get(new_cpd_id, [])
            if len(originals_for_new_id) > 1 and model_cpd_id != originals_for_new_id[0]:
                self.log_warning(
                    f"Skipping rename of '{model_cpd_id}' to '{new_cpd_id}' - "
                    f"already renamed '{originals_for_new_id[0]}' to this ID"
                )
                continue

            if new_cpd_id in mdlutl.model.metabolites and new_cpd_id != model_cpd_id:
                self.log_warning(
                    f"Skipping rename of '{model_cpd_id}' to '{new_cpd_id}' - "
                    f"ID already exists in model"
                )
                continue

            # Rename the compound
            old_id = cpd.id
            cpd.id = new_cpd_id
            cpd.compartment = ms_compartment
            stats["compounds_renamed"] += 1
            stats["compound_mapping"][old_id] = new_cpd_id
            translated_cpd_ids.add(old_id)

        # Track untranslated compounds
        # After renaming, any metabolite whose ID is NOT in compound_mapping.values()
        # (the new ModelSEED IDs) is untranslated
        translated_new_ids = set(stats["compound_mapping"].values())
        for met in mdlutl.model.metabolites:
            if met.id not in translated_new_ids:
                stats["untranslated_compounds"].append(met.id)

        # Apply reaction translations
        self.log_info("Applying reaction translations")
        for model_rxn_id, rxn_info in rxn_translations.items():
            if model_rxn_id not in mdlutl.model.reactions:
                continue

            rxn = mdlutl.model.reactions.get_by_id(model_rxn_id)

            # Get the ModelSEED reaction ID
            if isinstance(rxn_info, list):
                ms_rxn_id = rxn_info[0]
            else:
                ms_rxn_id = rxn_info

            # Determine organism index from reaction ID prefix
            org_index = "0"
            for prefix, idx in organism_indices.items():
                if model_rxn_id.startswith(prefix):
                    org_index = idx
                    break

            # Determine the primary compartment for the reaction
            # Use 'c' (cytosol) as default, but check reaction metabolites
            primary_compartment = "c"
            compartments_in_rxn = set()
            for met in rxn.metabolites:
                [_, met_comp, _] = self._parse_id(met)
                compartments_in_rxn.add(met_comp)

            # If reaction only has cytosolic metabolites, use 'c'
            # If it's a transport reaction (multiple compartments), still use 'c' as base
            if "c" in compartments_in_rxn:
                primary_compartment = "c"
            elif len(compartments_in_rxn) == 1:
                primary_compartment = list(compartments_in_rxn)[0]

            # Build new reaction ID: rxn05467_c1 (compartment + organism index)
            new_rxn_id = f"{ms_rxn_id}_{primary_compartment}{org_index}"

            # Check for duplicate reaction IDs
            if new_rxn_id in mdlutl.model.reactions and new_rxn_id != model_rxn_id:
                self.log_warning(
                    f"Skipping rename of '{model_rxn_id}' to '{new_rxn_id}' - "
                    f"ID already exists in model"
                )
                continue

            # Rename the reaction (DO NOT change stoichiometry)
            old_id = rxn.id
            rxn.id = new_rxn_id
            stats["reactions_renamed"] += 1
            stats["reaction_mapping"][old_id] = new_rxn_id
            translated_rxn_ids.add(old_id)

        # Track untranslated reactions
        # After renaming, any reaction whose ID is NOT in reaction_mapping.values()
        # (the new ModelSEED IDs) is untranslated
        translated_rxn_new_ids = set(stats["reaction_mapping"].values())
        for rxn in mdlutl.model.reactions:
            if rxn.id not in translated_rxn_new_ids:
                stats["untranslated_reactions"].append(rxn.id)

        # Calculate fractions
        if total_compounds > 0:
            stats["compound_fraction"] = stats["compounds_renamed"] / total_compounds
        if total_reactions > 0:
            stats["reaction_fraction"] = stats["reactions_renamed"] / total_reactions

        self.log_info(
            f"Translation applied: {stats['compounds_renamed']}/{total_compounds} compounds "
            f"({stats['compound_fraction']*100:.1f}%), "
            f"{stats['reactions_renamed']}/{total_reactions} reactions "
            f"({stats['reaction_fraction']*100:.1f}%)"
        )

        if stats["untranslated_reactions"]:
            self.log_info(f"Untranslated reactions: {stats['untranslated_reactions']}")

        return stats


# ── Composition-based implementation ─────────────────────────────────────

class ModelStandardizationUtilsImpl:
    """Composition-based model standardization utilities.

    Holds ``env`` and ``biochem`` instead of inheriting from ``MSBiochemUtils``.
    Delegates all method calls to an internal legacy instance.
    """

    def __init__(self, env, biochem, **kwargs):
        self._env = env
        self._biochem = biochem
        _kwargs = {
            "config_file": False,
            "token_file": None,
            "kbase_token_file": None,
        }
        _kwargs.update(kwargs)
        self._delegate = ModelStandardizationUtils(**_kwargs)

    @property
    def env(self):
        return self._env

    @property
    def biochem(self):
        return self._biochem

    def __getattr__(self, name):
        return getattr(self._delegate, name)
