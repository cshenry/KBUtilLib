"""A tiny ModelSEED biochemistry in the dict-of-dicts shape, plus a stub template.

``modelseedpy``'s ``from_local_old`` (used when a ModelSEEDDatabase checkout
has a flat ``Biochemistry/compounds.tsv``) returns a ``ModelSEEDBiochem`` whose
``compounds``/``reactions`` are ``{id: {column: value}}`` dicts built by
``build_compound``/``build_reaction``.  ``make_dict_biochem`` reproduces that
shape with the same column names and the TSV string conventions
(``aliases`` = ``'Source: a; b|Source2: c'``, ``stoichiometry`` =
``'coeff:cpd:compartment_index:"name"'``), so the adapter is tested against
the real layout without loading the 50k-row database.
"""
from __future__ import annotations

from types import SimpleNamespace

COMPOUNDS = {
    # id: (name, formula, charge, aliases)
    "cpd00001": ("H2O", "H2O", 0, "BiGG: h2o|KEGG: C00001|Name: Water"),
    "cpd00067": ("H+", "H", 1, "BiGG: h|KEGG: C00080"),
    "cpd00002": ("ATP", "C10H13N5O13P3", -3, "BiGG: atp|KEGG: C00002|Name: Adenosine triphosphate"),
    "cpd00008": ("ADP", "C10H13N5O10P2", -2, "BiGG: adp|KEGG: C00008"),
    "cpd00003": ("NAD", "C21H26N7O14P2", -1, "BiGG: nad|KEGG: C00003"),
    "cpd00004": ("NADH", "C21H27N7O14P2", -2, "BiGG: nadh|KEGG: C00004"),
    "cpd00006": ("NADP", "C21H25N7O17P3", -3, "BiGG: nadp|KEGG: C00006"),
    "cpd00005": ("NADPH", "C21H26N7O17P3", -4, "BiGG: nadph|KEGG: C00005"),
    "cpd00130": ("L-Malate", "C4H4O5", -2, "BiGG: mal__L|KEGG: C00149"),
    "cpd00032": ("Oxaloacetate", "C4H2O5", -2, "BiGG: oaa|KEGG: C00036"),
    "cpd00020": ("Pyruvate", "C3H3O3", -1, "BiGG: pyr|KEGG: C00022"),
    "cpd00061": ("Phosphoenolpyruvate", "C3H2O6P", -3, "BiGG: pep|KEGG: C00074"),
    "cpd00009": ("Phosphate", "HO4P", -2, "BiGG: pi|KEGG: C00009"),
    "cpd99999": ("Obsolete thing", "C1", 0, "", ),
}
OBSOLETE_COMPOUNDS = {"cpd99999"}


def _stoich(*terms):
    return ";".join(f'{coef}:{cpd}:{comp}:"{COMPOUNDS[cpd][0]}"' for coef, cpd, comp in terms)


REACTIONS = {
    # id: (name, stoichiometry, reversibility, aliases, ec, obsolete, linked)
    "rxn00248": ("(S)-malate:NAD+ oxidoreductase",
                 _stoich((-1, "cpd00003", 0), (-1, "cpd00130", 0), (1, "cpd00004", 0),
                         (1, "cpd00032", 0), (1, "cpd00067", 0)),
                 "=", "BiGG: MDH|KEGG: R00342|Name: malate dehydrogenase", "1.1.1.37", 0, None),
    "rxn00249": ("(S)-malate:NADP+ oxidoreductase",
                 _stoich((-1, "cpd00006", 0), (-1, "cpd00130", 0), (1, "cpd00005", 0),
                         (1, "cpd00032", 0), (1, "cpd00067", 0)),
                 "=", "KEGG: R00343|Name: malate dehydrogenase (NADP+)", "1.1.1.82", 0, None),
    # same core chemistry as rxn00248 but written without the proton
    "rxn90248": ("malate dehydrogenase, unbalanced H+",
                 _stoich((-1, "cpd00003", 0), (-1, "cpd00130", 0), (1, "cpd00004", 0),
                         (1, "cpd00032", 0)),
                 "=", "", "1.1.1.37", 0, None),
    "rxn00148": ("ATP:pyruvate 2-O-phosphotransferase",
                 _stoich((-1, "cpd00002", 0), (-1, "cpd00020", 0), (1, "cpd00008", 0),
                         (1, "cpd00061", 0), (1, "cpd00067", 0)),
                 "<", "BiGG: PYK|KEGG: R00200|Name: pyruvate kinase", "2.7.1.40", 0, None),
    # obsolete twin of rxn00148
    "rxn20509": ("pyruvate kinase (obsolete)",
                 _stoich((-1, "cpd00002", 0), (-1, "cpd00020", 0), (1, "cpd00008", 0),
                         (1, "cpd00061", 0), (1, "cpd00067", 0)),
                 "<", "BiGG: PYK2", "2.7.1.40", 1, "rxn00148"),
    # phosphate (-2) transporters, compartment 1 = extracellular:
    # diffusion (moves -2), 1 H+ symport (moves -1), 2 H+ symport (moves 0)
    "rxn90009": ("phosphate diffusion",
                 _stoich((-1, "cpd00009", 1), (1, "cpd00009", 0)), "=", "", "", 0, None),
    "rxn05312": ("phosphate transport via proton symport",
                 _stoich((-1, "cpd00009", 1), (-1, "cpd00067", 1), (1, "cpd00009", 0), (1, "cpd00067", 0)),
                 "=", "", "", 0, None),
    "rxn90010": ("phosphate transport via 2 proton symport",
                 _stoich((-1, "cpd00009", 1), (-2, "cpd00067", 1), (1, "cpd00009", 0), (2, "cpd00067", 0)),
                 "=", "", "", 0, None),
}


def make_dict_biochem():
    """A ``ModelSEEDBiochem``-shaped object with dict-of-dicts compounds and reactions."""
    compounds = {}
    for cpd_id, (name, formula, charge, aliases) in COMPOUNDS.items():
        compounds[cpd_id] = {
            "id": cpd_id, "abbreviation": name.lower(), "name": name, "formula": formula,
            "mass": 0.0, "source": "Primary Database", "inchikey": float("nan"), "charge": charge,
            "is_core": 1, "is_obsolete": 1 if cpd_id in OBSOLETE_COMPOUNDS else 0,
            "linked_compound": "null", "is_cofactor": 0, "deltag": 0.0, "deltagerr": 0.0,
            "pka": "", "pkb": "", "abstract_compound": "null", "comprised_of": "null",
            "aliases": aliases or float("nan"), "smiles": float("nan"),
        }
    reactions = {}
    for rxn_id, (name, stoich, rev, aliases, ec, obsolete, linked) in REACTIONS.items():
        reactions[rxn_id] = {
            "id": rxn_id, "abbreviation": rxn_id, "name": name, "code": "", "stoichiometry": stoich,
            "is_transport": 0, "equation": "", "definition": "", "reversibility": rev,
            "direction": rev, "abstract_reaction": "null", "pathways": "null",
            "aliases": aliases or "null", "ec_numbers": ec, "deltag": 0.0, "deltagerr": 0.0,
            "compound_ids": "", "status": "OK", "is_obsolete": str(obsolete),
            "linked_reaction": linked or "null", "notes": "", "source": "Primary Database",
        }
    return SimpleNamespace(
        compounds=compounds,
        reactions=reactions,
        compound_aliases={"cpd00002": {"MetaCyc": {"ATP"}}},
        reaction_aliases={"rxn00148": {"MetaCyc": {"PEPDEPHOS-RXN"}}},
        compound_structures={},
        reaction_ecs={},
    )


class _Met:
    def __init__(self, met_id):
        self.id = met_id
        self.compartment = met_id.rsplit("_", 1)[1]

    def __hash__(self):
        return hash(self.id)

    def __eq__(self, other):
        return getattr(other, "id", other) == self.id


class _TemplateReaction:
    def __init__(self, rxn_id, stoich, name=""):
        self.id = rxn_id
        self.reference_id = rxn_id.split("_")[0]
        self.name = name
        self.type = "conditional"
        self.metabolites = {_Met(m): c for m, c in stoich.items()}

    def build_reaction_string(self, use_metabolite_names=False):
        left = " + ".join(f"{-c:g} {m.id}" for m, c in self.metabolites.items() if c < 0)
        right = " + ".join(f"{c:g} {m.id}" for m, c in self.metabolites.items() if c > 0)
        return f"{left} <=> {right}"


def make_template(reaction_ids):
    """Stub ``MSTemplate`` (DictLists, like the real one) holding the named database reactions."""
    reactions = []
    for rxn_id in reaction_ids:
        stoich = {}
        for token in REACTIONS[rxn_id][1].split(";"):
            coef, cpd, comp, _name = token.split(":", 3)
            stoich[f"{cpd}_{'c' if comp == '0' else 'e'}"] = float(coef)
        reactions.append(_TemplateReaction(f"{rxn_id}_c", stoich, REACTIONS[rxn_id][0]))
    from cobra.core.dictlist import DictList

    compounds = sorted({m.id.split("_")[0] for r in reactions for m in r.metabolites})
    return SimpleNamespace(
        id="stub.modeltemplate",
        reactions=DictList(reactions),
        compounds=DictList(SimpleNamespace(id=c) for c in compounds),
    )
