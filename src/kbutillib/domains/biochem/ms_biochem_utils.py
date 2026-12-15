"""ModelSEED Biochemistry Database utilities for compound and reaction searches."""

import inspect
import os
import re
import string
import subprocess
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, Optional, Union

import pandas as pd

from ...core.capability import capability
from ...core.errors import MissingBiochemistryError
from ...core.shared_env_utils import SharedEnvUtils

compartment_types = {
    "cytosol":"c",
    "extracellar":"e",
    "extracellular":"e",
    "extraorganism":"e",
    "periplasm":"p",
    "membrane":"m",
    "mitochondria":"m",
    "environment":"e",
    "env":"e",
    "c":"c",
    "p":"p",
    "e":"e",
    "m":"m"
}


def load_modelseed_biochem(db_path: Optional[Union[str, Path]]) -> Any:
    """Load a ModelSEED biochemistry database, dispatching on the installed signature.

    ``ModelSEEDBiochem.get`` is NOT the same function in the two ModelSEEDpy
    trees this library has to run against, and both report version ``0.4.2``:

    * the **fork** (``/scratch/chenry/venvs/kbdl``) has
      ``get(create_if_missing=True, path=config.get("biochem", "path"))`` --
      a path can be injected directly;
    * **upstream** (our target, ``cshenry/ModelSEEDpy`` ``kbdl-target``
      ``e1155a4`` on upstream ``c0b94e3``) has ``get(create_if_missing=True)``
      with **no** ``path`` parameter, so ``get(path=...)`` raises
      ``TypeError: ModelSEEDBiochem.get() got an unexpected keyword argument
      'path'``.  That TypeError is what made ``MSReconstructionUtils``
      unconstructable against upstream, because ``MSBiochemUtils.__init__``
      calls ``_ensure_database_available()`` eagerly.

    The route is therefore chosen by INSPECTING the signature, never by a
    version string.  On upstream the path is injected by assigning
    ``ModelSEEDBiochem.default_biochemistry`` from ``from_local(db_path)``,
    which ``get()`` then returns as-is -- the route measured working in
    ``agent-io/work-records/task-d1302dc4.md`` section (c).

    Args:
        db_path: Directory holding the ModelSEED database (the checkout that
            contains ``Biochemistry/``), normally resolved through KBUtilLib's
            dependency manager.  Never modelseedpy's ``config.cfg`` default,
            which does not exist on poplar in either tree (KBDL issue #41).

    Returns:
        The loaded ``ModelSEEDBiochem`` instance.

    Raises:
        MissingBiochemistryError: The database is absent, or loading it failed
            for a path-related reason.  The message names the path actually
            tried.
    """
    from modelseedpy.biochem.modelseed_biochem import ModelSEEDBiochem

    accepts_path = "path" in inspect.signature(ModelSEEDBiochem.get).parameters
    if accepts_path:
        # Fork route: unchanged historical behaviour, including whatever
        # create-if-missing handling the fork's own `get` performs.
        try:
            return ModelSEEDBiochem.get(path=db_path)
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise MissingBiochemistryError(
                f"ModelSEED biochemistry database not loadable from {db_path!r}: {exc}"
            ) from exc

    # Upstream route: `get()` takes no path, so the only injection points are
    # `from_local(path)` and the `default_biochemistry` class attribute that
    # `get()` populates from `config.cfg` when it is unset.  Assigning it first
    # keeps `get()` off the config default entirely.
    if db_path is None or not (Path(db_path) / "Biochemistry").is_dir():
        raise MissingBiochemistryError(
            "ModelSEED biochemistry database not found: "
            f"{db_path!r} has no Biochemistry/ directory. This install of "
            "modelseedpy has no ModelSEEDBiochem.get(path=...), so the "
            "database must be resolved through KBUtilLib's dependency manager "
            "(~/.kbutillib/dependencies.yaml, entry 'ModelSEEDDatabase')."
        )

    if not ModelSEEDBiochem.default_biochemistry:
        from modelseedpy.biochem.modelseed_biochem import from_local

        try:
            ModelSEEDBiochem.default_biochemistry = from_local(str(db_path))
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise MissingBiochemistryError(
                f"ModelSEED biochemistry database not loadable from {db_path!r}: {exc}"
            ) from exc
    return ModelSEEDBiochem.get()


# ── Dict-of-dicts adapter ─────────────────────────────────────────────────
#
# modelseedpy 0.4.2 has TWO loaders behind ``from_local(path)``:
#
# * a checkout with SHARDED biochemistry (``Biochemistry/compound_00.tsv`` ...)
#   goes through the new loader and returns a ``ModelSEEDDatabase`` whose
#   ``.compounds`` / ``.reactions`` are cobra ``DictList``s of
#   ``ModelSEEDCompound2`` / ``ModelSEEDReaction2`` objects;
# * a checkout with a FLAT ``Biochemistry/compounds.tsv`` goes through
#   ``from_local_old`` and returns a ``ModelSEEDBiochem`` whose ``.compounds``
#   / ``.reactions`` are plain ``{id: {column: value}}`` dicts.
#
# Every index and search in this module assumes the first shape (it iterates
# objects and calls ``.get_by_id``).  On the second shape the first lookup
# dies with ``AttributeError: 'str' object has no attribute 'is_obsolete'``
# (iterating a dict yields its string keys).  Rather than scatter ``.values()``
# calls, ``adapt_biochem_db`` converts the second shape ONCE, at load, into
# lightweight objects exposing the attributes this module reads.


def _clean(value: Any) -> Any:
    """Return ``None`` for pandas NaN / 'null' / empty cells, else the value."""
    if value is None:
        return None
    if isinstance(value, float) and value != value:  # NaN
        return None
    if isinstance(value, str) and value.strip() in ("", "null", "nan", "None"):
        return None
    return value


def _as_bool_flag(value: Any) -> bool:
    """Interpret the database's 0/1 / '0'/'1' / bool obsolete flags."""
    value = _clean(value)
    if value is None:
        return False
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes")
    return bool(value)


def _parse_alias_string(alias_string: Any) -> Dict[str, set]:
    """Parse the TSV ``aliases`` column: ``'BiGG: PYK; PYK2|KEGG: R00200|Name: a; b'``."""
    out: Dict[str, set] = {}
    alias_string = _clean(alias_string)
    if not alias_string:
        return out
    for block in str(alias_string).split("|"):
        if ":" not in block:
            continue
        source, values = block.split(":", 1)
        vals = {v.strip() for v in values.split(";") if v.strip()}
        if vals:
            out.setdefault(source.strip(), set()).update(vals)
    return out


class _AdaptedMetabolite:
    """Stand-in for a compartmentalised cobra Metabolite inside an adapted reaction."""

    __slots__ = ("id", "name", "compartment")

    def __init__(self, met_id: str, name: str, compartment: str) -> None:
        self.id = met_id
        self.name = name
        self.compartment = compartment

    def __hash__(self) -> int:
        return hash(self.id)

    def __eq__(self, other: Any) -> bool:
        return getattr(other, "id", other) == self.id

    def __repr__(self) -> str:
        return f"<_AdaptedMetabolite {self.id}>"


class _AdaptedCompound:
    """A dict-of-dicts compound row exposed with the ``ModelSEEDCompound2`` attributes used here."""

    def __init__(self, data: dict, aliases: Optional[dict] = None) -> None:
        self.data = data
        self.id = str(data.get("id"))
        self.name = _clean(data.get("name")) or self.id
        self.formula = _clean(data.get("formula"))
        charge = _clean(data.get("charge"))
        try:
            self.charge = int(float(charge)) if charge is not None else None
        except (TypeError, ValueError):
            self.charge = None
        self.is_obsolete = _as_bool_flag(data.get("is_obsolete"))
        alias_sets = _parse_alias_string(data.get("aliases"))
        for source, vals in (aliases or {}).items():
            alias_sets.setdefault(source, set()).update(vals)
        self.names = set(alias_sets.pop("Name", set()))
        self.names.add(self.name)
        abbreviation = _clean(data.get("abbreviation"))
        if abbreviation:
            self.names.add(str(abbreviation))
        self.annotation: Dict[str, Any] = dict(alias_sets)
        if _clean(data.get("inchikey")):
            self.annotation["InChIKey"] = data["inchikey"]
        if _clean(data.get("smiles")):
            self.annotation["SMILE"] = data["smiles"]

    def __repr__(self) -> str:
        return f"<_AdaptedCompound {self.id}>"


class _AdaptedReaction:
    """A dict-of-dicts reaction row exposed with the ``ModelSEEDReaction2`` attributes used here."""

    _BOUNDS = {">": (0, 1000), "<": (-1000, 0), "=": (-1000, 1000)}

    def __init__(self, data: dict, compound_names: dict, aliases: Optional[dict] = None,
                 ecs: Optional[dict] = None) -> None:
        self.data = data
        self.id = str(data.get("id"))
        self.name = _clean(data.get("name")) or self.id
        self.is_obsolete = _as_bool_flag(data.get("is_obsolete"))
        self.status = _clean(data.get("status"))
        self.lower_bound, self.upper_bound = self._BOUNDS.get(
            str(_clean(data.get("reversibility")) or "="), (-1000, 1000)
        )
        alias_sets = _parse_alias_string(data.get("aliases"))
        for source, vals in (aliases or {}).items():
            alias_sets.setdefault(source, set()).update(vals)
        self.names = set(alias_sets.pop("Name", set()))
        self.names.add(self.name)
        ec_set = set()
        ec_column = _clean(data.get("ec_numbers"))
        if ec_column:
            ec_set.update(e.strip() for e in str(ec_column).split("|") if e.strip())
        for vals in (ecs or {}).values():
            ec_set.update(vals)
        if ec_set:
            alias_sets["ec-code"] = ec_set
        self.annotation: Dict[str, Any] = dict(alias_sets)
        linked = _clean(data.get("linked_reaction"))
        self.linked_reactions = [x.strip() for x in str(linked).split(";") if x.strip()] if linked else []
        # Stoichiometry column: 'coeff:cpd:compartment_index:"name"' joined by ';'
        self.metabolites: Dict[_AdaptedMetabolite, float] = {}
        for token in str(_clean(data.get("stoichiometry")) or "").split(";"):
            parts = token.split(":")
            if len(parts) < 3:
                continue
            try:
                coeff = float(parts[0])
            except ValueError:
                continue
            cpd_id, comp_index = parts[1], parts[2]
            met = _AdaptedMetabolite(f"{cpd_id}_{comp_index}",
                                     compound_names.get(cpd_id, cpd_id), comp_index)
            self.metabolites[met] = self.metabolites.get(met, 0) + coeff

    def build_reaction_string(self, use_metabolite_names: bool = False) -> str:
        def side(items):
            return " + ".join(
                (f"({abs(c):g}) " if abs(c) != 1 else "")
                + (m.name if use_metabolite_names else m.id)
                for m, c in items
            )
        reactants = [(m, c) for m, c in self.metabolites.items() if c < 0]
        products = [(m, c) for m, c in self.metabolites.items() if c > 0]
        arrow = {(0, 1000): "-->", (-1000, 0): "<--"}.get((self.lower_bound, self.upper_bound), "<=>")
        return f"{side(reactants)} {arrow} {side(products)}"

    def __repr__(self) -> str:
        return f"<_AdaptedReaction {self.id}>"


class AdaptedBiochemDB:
    """Wraps a dict-of-dicts ``ModelSEEDBiochem`` with DictList ``compounds``/``reactions``.

    Every other attribute (``compound_aliases``, ``reaction_ecs``, ...) is
    forwarded to the wrapped object, so code written against the original
    keeps working.
    """

    def __init__(self, source: Any) -> None:
        from cobra.core.dictlist import DictList

        self._source = source
        cpd_aliases = getattr(source, "compound_aliases", None) or {}
        rxn_aliases = getattr(source, "reaction_aliases", None) or {}
        rxn_ecs = getattr(source, "reaction_ecs", None) or {}
        compounds = [
            _AdaptedCompound(row, cpd_aliases.get(cpd_id))
            for cpd_id, row in source.compounds.items()
        ]
        compound_names = {c.id: c.name for c in compounds}
        reactions = [
            _AdaptedReaction(row, compound_names, rxn_aliases.get(rxn_id), rxn_ecs.get(rxn_id))
            for rxn_id, row in source.reactions.items()
        ]
        self.compounds = DictList(compounds)
        self.reactions = DictList(reactions)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._source, name)


def is_dict_of_dicts_biochem(db: Any) -> bool:
    """True when ``db.compounds`` is a plain mapping rather than a DictList of objects."""
    from cobra.core.dictlist import DictList

    compounds = getattr(db, "compounds", None)
    return isinstance(compounds, dict) and not isinstance(compounds, DictList)


def adapt_biochem_db(db: Any) -> Any:
    """Return ``db`` with DictList ``compounds``/``reactions``; adapts the dict-of-dicts shape once."""
    if db is None or isinstance(db, AdaptedBiochemDB) or not is_dict_of_dicts_biochem(db):
        return db
    return AdaptedBiochemDB(db)


def _resolve_modelseed_db_path(env: Any, modelseed_db_path: Optional[str]) -> str:
    """Resolve the ModelSEEDDatabase checkout: explicit > config > dependency manager > walk-up.

    Shared by ``MSBiochemUtils`` (``env`` is ``self``) and ``MSBiochemUtilsImpl``.
    """
    if modelseed_db_path is not None:
        return modelseed_db_path
    # First check if user has configured a path
    config_path = env.get_config("ModelSEEDBiochem", "modelseedbiochem_directory")
    if config_path:
        return config_path
    # Use dependency manager to get the ModelSEEDDatabase path
    db_path = env.get_data_path("ModelSEEDDatabase")
    if db_path:
        return str(db_path)
    # Fallback: locate a local ModelSEEDDatabase checkout by walking up from
    # this source file, not a fixed dirname depth. This module lives several
    # packages deep (src/kbutillib/domains/biochem/), so a hard-coded depth
    # silently broke when the domains/ reorg moved it (-> src/ModelSEEDDatabase).
    # Fall back to a sibling of the repo root (identified by pyproject.toml) so
    # the auto-clone still has a target.
    here = Path(__file__).resolve()
    _hit = next((a / "ModelSEEDDatabase" for a in here.parents
                 if (a / "ModelSEEDDatabase" / "Biochemistry").is_dir()), None)
    if _hit is not None:
        return str(_hit)
    _root = next((a for a in here.parents if (a / "pyproject.toml").is_file()), here.parents[3])
    return str(_root.parent / "ModelSEEDDatabase")


class MSBiochemUtils(SharedEnvUtils):
    """Utilities for searching the ModelSEED Biochemistry Database.

    Provides methods for searching compounds and reactions by name, equation,
    formula, and other properties. Automatically manages the ModelSEED Database
    git repository and provides convenient search interfaces.
    """

    def __init__(
        self,
        modelseed_db_path: Optional[str] = None,
        auto_download: bool = True,
        **kwargs: Any,
    ) -> None:
        """Initialize ModelSEED Biochemistry utilities.

        Args:
            modelseed_db_path: Path to ModelSEED database directory
            auto_download: Whether to automatically download database if not found
            **kwargs: Additional keyword arguments passed to SharedEnvironment
        """
        super().__init__(**kwargs)

        # Set default database path to dependencies directory
        self.modelseed_db_path = _resolve_modelseed_db_path(self, modelseed_db_path)
        self.auto_download = auto_download
        self._biochem_db = None
        self._identifier_hash = None
        self._structure_hash = None
        self._element_hashes = None
        self._rxn_identifier_hash = None
        self._rxn_stoichiometry_hash = None

        # Initialize database
        self._ensure_database_available()

    @property
    def biochem_db(self) -> Any:
        """Get the ModelSEED biochemistry database instance."""
        if self._biochem_db is None:
            self._ensure_database_available()
        return self._biochem_db

    @property
    def identifier_hash(self) -> Dict:
        """Index the biochemistry compounds by their identifiers."""
        if self._identifier_hash is None:
            self._identifier_hash = {}
            for cpd in self.biochem_db.compounds:
                if cpd.is_obsolete == False:
                    item = self._standardize_string(cpd.id)
                    self._identifier_hash.setdefault(item, {"type": "msid", "ids": []})
                    self._identifier_hash[item]["ids"].append(cpd.id)
                    item = self._standardize_string(cpd.name)
                    self._identifier_hash.setdefault(item, {"type": "name", "ids": []})
                    self._identifier_hash[item]["ids"].append(cpd.id)
                    for name in cpd.names:
                        name = self._standardize_string(str(name))
                        self._identifier_hash.setdefault(name, {"type": "synonym", "ids": []})
                        self._identifier_hash[name]["ids"].append(cpd.id)
                    for anno_type in cpd.annotation:
                        if isinstance(cpd.annotation[anno_type], set):
                            for item in cpd.annotation[anno_type]:
                                item = self._standardize_string(item)
                                self._identifier_hash.setdefault(item, {"type": anno_type, "ids": []})
                                self._identifier_hash[item]["ids"].append(cpd.id)
        return self._identifier_hash

    @property
    def rxn_identifier_hash(self) -> Dict:
        """Index the biochemistry reactions by their identifiers."""
        if self._rxn_identifier_hash is None:
            self._rxn_identifier_hash = {}
            for rxn in self.biochem_db.reactions:
                if rxn.is_obsolete == False:
                    item = self._standardize_string(rxn.id)
                    self._rxn_identifier_hash.setdefault(item, {"type": "msid", "ids": []})
                    self._rxn_identifier_hash[item]["ids"].append(rxn.id)
                    item = self._standardize_string(rxn.name)
                    self._rxn_identifier_hash.setdefault(item, {"type": "name", "ids": []})
                    self._rxn_identifier_hash[item]["ids"].append(rxn.id)
                    for name in rxn.names:
                        name = self._standardize_string(str(name))
                        self._rxn_identifier_hash.setdefault(name, {"type": "synonym", "ids": []})
                        self._rxn_identifier_hash[name]["ids"].append(rxn.id)
                    for anno_type in rxn.annotation:
                        if isinstance(rxn.annotation[anno_type], set):
                            for item in rxn.annotation[anno_type]:
                                if anno_type != "ec-code":
                                    item = self._standardize_string(item)
                                else:
                                    array = item.split(".")
                                    self._rxn_identifier_hash.setdefault(array[0]+"."+array[1]+"."+array[2], {"type": "3rd-lvl-"+anno_type, "ids": []})
                                    self._rxn_identifier_hash[array[0]+"."+array[1]+"."+array[2]]["ids"].append(rxn.id)
                                self._rxn_identifier_hash.setdefault(item, {"type": anno_type, "ids": []})
                                self._rxn_identifier_hash[item]["ids"].append(rxn.id)
        return self._rxn_identifier_hash

    @property
    def rxn_stoichiometry_hash(self) -> Dict:#TODO: This is AI code currently - need to revise this
        """Index the biochemistry reactions by their stoichiometry."""
        if self._rxn_stoichiometry_hash is None:
            self._rxn_stoichiometry_hash = {"proton_stoichiometry": {},"transport_stoichiometry":{},"metabolite_hash":{},"rxn_hash":{}}
            for rxn in self.biochem_db.reactions:
                if rxn.is_obsolete == False:
                    base_cpd_hash = {}
                    transport_hash = {}
                    for metabolite in rxn.metabolites:
                        base_id = metabolite.id[0:-2]
                        compartment = metabolite.id[-1:]
                        if str(compartment) == "1":
                            self._rxn_stoichiometry_hash["transport_stoichiometry"].setdefault(base_id, {})
                            self._rxn_stoichiometry_hash["transport_stoichiometry"][base_id].setdefault(rxn.metabolites[metabolite], [])
                            self._rxn_stoichiometry_hash["transport_stoichiometry"][base_id][rxn.metabolites[metabolite]].append(rxn.id)
                            transport_hash[base_id] = rxn.metabolites[metabolite]
                        base_cpd_hash.setdefault(base_id, 0)
                        base_cpd_hash[base_id] += rxn.metabolites[metabolite]
                    self._rxn_stoichiometry_hash["rxn_hash"][rxn.id] = {"metabolite_hash": base_cpd_hash,"transport_hash":transport_hash,"proton_stoichiometry":0,"equation":rxn.build_reaction_string(),"id":rxn.id,"name":rxn.name}
                    self._rxn_stoichiometry_hash["proton_stoichiometry"][rxn.id] = 0
                    for base_id in base_cpd_hash:
                        if base_id == "cpd00067":
                            self._rxn_stoichiometry_hash["proton_stoichiometry"][rxn.id] = base_cpd_hash[base_id]
                            self._rxn_stoichiometry_hash["rxn_hash"][rxn.id]["proton_stoichiometry"] = base_cpd_hash[base_id]
                        elif base_cpd_hash[base_id] != 0:
                            self._rxn_stoichiometry_hash["metabolite_hash"].setdefault(base_id, {})
                            self._rxn_stoichiometry_hash["metabolite_hash"][base_id].setdefault(base_cpd_hash[base_id], [])
                            self._rxn_stoichiometry_hash["metabolite_hash"][base_id][base_cpd_hash[base_id]].append(rxn.id)
        return self._rxn_stoichiometry_hash

    @property
    def structure_hash(self) -> Dict:
        """Index the biochemistry compounds by their structures."""
        if self._structure_hash is None:
            self._structure_hash = {}
            for cpd in self.biochem_db.compounds:
                if cpd.is_obsolete == False:
                    #All structures are unified in a single hash, and we store the type and ids for each struct in the hash values
                    if "InChI" in cpd.annotation:
                        self._structure_hash.setdefault(cpd.annotation["InChI"], {"type": "InChI", "ids": []})
                        self._structure_hash[cpd.annotation["InChI"]]["ids"].append(cpd.id)
                    if "SMILE" in cpd.annotation:
                        self._structure_hash.setdefault(cpd.annotation["SMILE"], {"type": "SMILE", "ids": []})
                        self._structure_hash[cpd.annotation["SMILE"]]["ids"].append(cpd.id)
                    if "InChIKey" in cpd.annotation:
                        key = cpd.annotation["InChIKey"]
                        self._structure_hash.setdefault(key, {"type": "InChIKey", "ids": []})
                        self._structure_hash[key]["ids"].append(cpd.id)
                        key_components = key.split("-")
                        self._structure_hash.setdefault(key_components[0], {"type": "InChIKeyBaseOne", "ids": []})
                        self._structure_hash[key_components[0]]["ids"].append(cpd.id)
                        self._structure_hash.setdefault(key_components[0]+"-"+key_components[1], {"type": "InChIKeyBaseTwo", "ids": []})
                        self._structure_hash[key_components[0]+"-"+key_components[1]]["ids"].append(cpd.id)
        return self._structure_hash

    @property
    def element_hashes(self) -> Dict:
        """Index the biochemistry compounds by the elements they contain."""
        if self._element_hashes is None:
            self._element_hashes = {"element_hash":{},"element_count":{},"cpd_elements":{}}
            for cpd in self.biochem_db.compounds:
                if cpd.is_obsolete == False and cpd.formula is not None and len(cpd.formula) > 0:
                    elements = self._parse_formula(cpd.formula)
                    self._element_hashes["cpd_elements"][cpd.id] = elements
                    self._element_hashes["element_count"][cpd.id] = len(elements)
                    if "H" in elements:
                        self._element_hashes["element_count"][cpd.id] += -1
                    for element, count in elements.items():
                        self._element_hashes["element_hash"].setdefault(element, {})
                        self._element_hashes["element_hash"][element].setdefault(count, [])
                        self._element_hashes["element_hash"][element][count].append(cpd.id)
        return self._element_hashes

    def _standardize_string(self, input_string: str) -> str:
        """Standardize a string by lowercasing and stripping whitespace."""
        input_string = input_string.replace("_DASH_", "-")
        input_string = input_string.replace("_COLON_", ":")
        input_string = input_string.translate(str.maketrans('', '', string.punctuation + string.whitespace))
        return input_string.lower().strip()

    def normalize_compound_name(self, name: str) -> list[str]:
        """Normalize a compound name for better matching in the biochemistry database.

        Applies a series of transformations to handle common naming variations
        in chemical compound names (salts, hydrates, stereochemistry, etc.).

        Args:
            name: The compound name to normalize

        Returns:
            List of normalized name variants to try for matching.
            The first element is the most normalized form, followed by
            intermediate variants that may also match.
        """
        if not name:
            return [name]

        variants = set()
        current = name.strip()

        # Apply transformations iteratively to build up normalized forms
        def apply_transforms(s: str) -> str:
            result = s

            # 1. Remove metal ion prefixes (Sodium, Potassium, etc.)
            # Handle multi-sodium prefixes first (Trisodium, Disodium)
            result = re.sub(r'^Trisodium\s+', '', result, flags=re.IGNORECASE)
            result = re.sub(r'^Disodium\s+', '', result, flags=re.IGNORECASE)
            result = re.sub(r'^Sodium\s+', '', result, flags=re.IGNORECASE)
            result = re.sub(r'^Tripotassium\s+', '', result, flags=re.IGNORECASE)
            result = re.sub(r'^Dipotassium\s+', '', result, flags=re.IGNORECASE)
            result = re.sub(r'^Potassium\s+', '', result, flags=re.IGNORECASE)
            result = re.sub(r'^Calcium\s+', '', result, flags=re.IGNORECASE)
            result = re.sub(r'^Magnesium\s+', '', result, flags=re.IGNORECASE)
            result = re.sub(r'^Ammonium\s+', '', result, flags=re.IGNORECASE)

            # 2. Remove hydrate suffixes (dihydrate, pentahydrate, hemihydrate, etc.)
            result = re.sub(r'\s+\w*hydrate\b', '', result, flags=re.IGNORECASE)

            # 3. Remove salt suffixes (including combined salt+hydrate patterns)
            result = re.sub(r'\s+monopotassium\s+salt\s+\w*hydrate\b', '', result, flags=re.IGNORECASE)
            result = re.sub(r'\s+monosodium\s+salt\s+\w*hydrate\b', '', result, flags=re.IGNORECASE)
            result = re.sub(r'\s+trisodium\s+salt\b', '', result, flags=re.IGNORECASE)
            result = re.sub(r'\s+disodium\s+salt\b', '', result, flags=re.IGNORECASE)
            result = re.sub(r'\s+monosodium\s+salt\b', '', result, flags=re.IGNORECASE)
            result = re.sub(r'\s+sodium\s+salt\b', '', result, flags=re.IGNORECASE)
            result = re.sub(r'\s+tripotassium\s+salt\b', '', result, flags=re.IGNORECASE)
            result = re.sub(r'\s+dipotassium\s+salt\b', '', result, flags=re.IGNORECASE)
            result = re.sub(r'\s+monopotassium\s+salt\b', '', result, flags=re.IGNORECASE)
            result = re.sub(r'\s+potassium\s+salt\b', '', result, flags=re.IGNORECASE)
            result = re.sub(r'\s+salt\b', '', result, flags=re.IGNORECASE)

            # 4. Remove hydrochloride suffixes
            result = re.sub(r'\s+dihydrochloride\b', '', result, flags=re.IGNORECASE)
            result = re.sub(r'\s+hydrochloride\b', '', result, flags=re.IGNORECASE)
            result = re.sub(r'\s+HCl\b', '', result, flags=re.IGNORECASE)

            # 5. Remove dibasic/monobasic qualifiers
            result = re.sub(r'\s+dibasic\b', '', result, flags=re.IGNORECASE)
            result = re.sub(r'\s+monobasic\b', '', result, flags=re.IGNORECASE)
            result = re.sub(r'\s+tribasic\b', '', result, flags=re.IGNORECASE)

            # Clean up any double spaces
            result = re.sub(r'\s+', ' ', result).strip()

            return result

        # Apply basic transformations
        normalized = apply_transforms(current)
        variants.add(normalized)

        # 6. Handle D,L stereochemistry - try both D,L -> L and D,L -> D
        if 'D,L' in normalized or 'd,l' in normalized.lower():
            variants.add(re.sub(r'D,L[-\s]?', 'L-', normalized, flags=re.IGNORECASE))
            variants.add(re.sub(r'D,L[-\s]?', 'D-', normalized, flags=re.IGNORECASE))
            variants.add(re.sub(r'D,L[-\s]?', '', normalized, flags=re.IGNORECASE))
        if 'DL-' in normalized or 'dl-' in normalized.lower():
            variants.add(re.sub(r'DL[-\s]?', 'L-', normalized, flags=re.IGNORECASE))
            variants.add(re.sub(r'DL[-\s]?', 'D-', normalized, flags=re.IGNORECASE))
            variants.add(re.sub(r'DL[-\s]?', '', normalized, flags=re.IGNORECASE))

        # 7. Convert "ic acid" to "ate" (e.g., "Pyruvic acid" -> "Pyruvate")
        acid_variants = set()
        for v in list(variants):
            if re.search(r'ic\s+acid\b', v, flags=re.IGNORECASE):
                ate_form = re.sub(r'ic\s+acid\b', 'ate', v, flags=re.IGNORECASE)
                acid_variants.add(ate_form)
            # Also try the reverse: "ate" -> "ic acid"
            if re.search(r'ate\b', v, flags=re.IGNORECASE) and not re.search(r'ic\s+acid\b', v, flags=re.IGNORECASE):
                acid_form = re.sub(r'ate\b', 'ic acid', v, flags=re.IGNORECASE)
                acid_variants.add(acid_form)
        variants.update(acid_variants)

        # 8. Handle common acid name variations
        for v in list(variants):
            # "ous acid" -> "ite"
            if re.search(r'ous\s+acid\b', v, flags=re.IGNORECASE):
                variants.add(re.sub(r'ous\s+acid\b', 'ite', v, flags=re.IGNORECASE))

        # Add original name as fallback
        variants.add(name.strip())

        # Sort by length (shortest/most normalized first) and return as list
        return sorted(list(variants), key=len)

    def normalize_and_search_compound(self, name: str) -> dict[str, Any]:
        """Search for a compound using normalized name variants.

        Tries multiple normalized forms of the compound name to find the best match.

        Args:
            name: The compound name to search for

        Returns:
            Dict with search results, including which variant matched
        """
        variants = self.normalize_compound_name(name)
        all_matches = {}
        matched_variant = None

        for variant in variants:
            matches = self.search_compounds(query_identifiers=[variant])
            if matches:
                for cpd_id, match_info in matches.items():
                    if cpd_id not in all_matches:
                        all_matches[cpd_id] = match_info
                        all_matches[cpd_id]['matched_variant'] = variant
                    elif match_info['score'] > all_matches[cpd_id]['score']:
                        all_matches[cpd_id] = match_info
                        all_matches[cpd_id]['matched_variant'] = variant

                if matched_variant is None:
                    matched_variant = variant

        return {
            'matches': all_matches,
            'original_name': name,
            'variants_tried': variants,
            'first_matched_variant': matched_variant
        }

    def _parse_formula(self,formula: str) -> dict:
        # Match elements (capital letter + optional lowercase letters) followed by optional digits
        tokens = re.findall(r'([A-Z][a-z]*)(\d*)', formula)

        counts = defaultdict(int)
        for element, num in tokens:
            counts[element] += int(num) if num else 1
        return dict(counts)

    def _ensure_database_available(self) -> None:
        # Load the database through the signature-dispatching helper: upstream
        # ModelSEEDpy has no ModelSEEDBiochem.get(path=...). See
        # load_modelseed_biochem above. A flat-TSV checkout comes back as
        # dict-of-dicts; adapt_biochem_db converts that shape once, here, so
        # every index and search below can rely on DictLists of objects.
        try:
            self._biochem_db = adapt_biochem_db(load_modelseed_biochem(self.modelseed_db_path))
            self.log_info(f"ModelSEED database loaded from {self.modelseed_db_path}")
        except Exception as e:
            self.log_error(f"Failed to load ModelSEED database: {e}")
            raise

    def _download_database_manual(self) -> None:
        """Download the ModelSEED database from GitHub as fallback."""
        git_url = "https://github.com/ModelSEED/ModelSEEDDatabase.git"

        # Remove existing directory if it exists and is problematic
        if os.path.exists(self.modelseed_db_path):
            import shutil

            self.log_info(f"Removing existing directory {self.modelseed_db_path}")
            shutil.rmtree(self.modelseed_db_path)

        try:
            # Create parent directory if it doesn't exist
            parent_dir = os.path.dirname(self.modelseed_db_path)
            os.makedirs(parent_dir, exist_ok=True)

            # Clone the repository
            self.log_info(f"Cloning ModelSEED database from {git_url}")
            subprocess.run(
                ["git", "clone", git_url, self.modelseed_db_path],
                capture_output=True,
                text=True,
                check=True,
                timeout=180,  # Longer timeout for this large repository
            )

            self.log_info("ModelSEED database downloaded successfully")

        except subprocess.TimeoutExpired:
            error_msg = f"Timeout while cloning ModelSEED database from {git_url}"
            self.log_error(error_msg)
            raise RuntimeError(error_msg)
        except subprocess.CalledProcessError as e:
            error_msg = f"Failed to clone ModelSEED database: {e.stderr}"
            self.log_error(error_msg)
            raise RuntimeError(error_msg)
        except Exception as e:
            error_msg = f"Error downloading ModelSEED database: {e}"
            self.log_error(error_msg)
            raise


    def _parse_id(self, object_or_id):
        """Parse a compound or reaction ID to extract base ID, compartment, and index.

        Supports two notation styles:
        - Bracket notation: "adp[c]", "h[e]", "cpd00001[c]"
        - Underscore notation: "cpd01024_c0", "rxn00001_c"

        Args:
            object_or_id: Either a string ID or an object with an .id attribute

        Returns:
            Tuple of (base_id, compartment, index) where:
            - base_id: The compound/reaction ID without compartment
            - compartment: Single letter compartment code (c, e, p, m)
            - index: Compartment index (usually "" or "0")
        """
        # Check if input is a string or object and if it's an object, set id to object.id
        if isinstance(object_or_id, str):
            id = object_or_id
        else:
            id = object_or_id.id
        # Try bracket notation first (e.g., "adp[c]" or "h[e]")
        baseid = id
        compartment = None
        index = None
        bracket_match = re.search(r"(.+)\[([a-zA-Z]+)(\d*)\]$", id)
        if bracket_match:
            baseid = bracket_match[1]
            compartment = bracket_match[2]
            index = bracket_match[3]
            if compartment.lower() not in compartment_types:
                self.log_warning(f"Compartment type '{compartment}' not recognized in bracket notation.") # Try underscore notation (e.g., "cpd01024_c0")
        elif re.search(r"(.+)_([a-zA-Z]+)(\d*)$", id) != None:
            m = re.search(r"(.+)_([a-zA-Z]+)(\d*)$", id)
            baseid = m[1]
            compartment = m[2]
            index = m[3]
            if compartment.lower() not in compartment_types:
                self.log_warning(f"Compartment type '{compartment}' not recognized in underscore notation.")
        if hasattr(object_or_id, 'compartment') and object_or_id.compartment:
            objcomp = object_or_id.compartment
            if compartment is None:
                compartment = objcomp
                self.log_warning(
                    "Compartment is not encoded in the ID but is encoded in the "
                    f"object: {object_or_id.id} {objcomp}"
                )
            elif objcomp != compartment:
                self.log_warning(
                    "Compartment mismatch between ID and object: "
                    f"{object_or_id.id} {objcomp} {compartment}"
                )
        return (baseid, compartment, index)

    def update_database(self) -> None:
        """Update the ModelSEED database to the latest version."""
        if not os.path.exists(self.modelseed_db_path):
            self._download_database()
            return

        try:
            self.log_info("Updating ModelSEED database...")
            subprocess.run(
                ["git", "pull"],
                cwd=self.modelseed_db_path,
                capture_output=True,
                text=True,
                check=True,
            )

            self.log_info("ModelSEED database updated successfully")

            # Reload the database
            self._biochem_db = None
            self._ensure_database_available()

        except subprocess.CalledProcessError as e:
            error_msg = f"Failed to update ModelSEED database: {e.stderr}"
            self.log_error(error_msg)
            raise RuntimeError(error_msg)

    def search_compounds(
        self,
        query_identifiers: list[str] = [],
        query_structures: list[str] = [],
        query_formula: str = None
    ) -> list[dict[str, Any]]:
        """Search for compounds in the ModelSEED database."""
        identifier_hash = self.identifier_hash
        element_hashes = self.element_hashes
        structure_hash = self.structure_hash
        matches = {}
        for item in query_identifiers:
            item = self._standardize_string(item)
            if item in identifier_hash:
                for hit in identifier_hash[item]["ids"]:
                    matches.setdefault(hit, {"score": 0, "identifier_hits": {}, "formula_hits": {},"structure_hits": {}})
                    matches[hit]["identifier_hits"][item] = 1 * identifier_hash[item]["type"]
                    matches[hit]["score"] += 10
            elif ":" in item:
                array = item.split(":")[1]
                itemid = array[1]
                itemtype = array[0]
                if itemid in identifier_hash:
                    for hit in identifier_hash[item]["ids"]:
                        if itemtype in identifier_hash[itemid]["type"]:
                            matches.setdefault(hit, {"score": 0, "identifier_hits": {}, "formula_hits": {},"structure_hits": {}})
                            matches[hit]["identifier_hits"][item] = 1 * identifier_hash[item]["type"]
                            matches[hit]["score"] += 10
        for item in query_structures:
            if item in structure_hash:
                for hit in structure_hash[item]["ids"]:
                    matches.setdefault(hit, {"score": 0, "identifier_hits": {}, "formula_hits": {},"structure_hits": {}})
                    matches[hit]["structure_hits"][item] = 1 * structure_hash[item]["type"]
                    matches[hit]["score"] += 8
        if query_formula is not None and len(query_formula) > 0:
            elements = self._parse_formula(query_formula)
            accumulated_hits = {}
            element_count = 0
            for element in elements:
                if element != "H":
                    element_count += 1
                    if element in element_hashes["element_hash"] and elements[element] in element_hashes["element_hash"][element]:
                        for hit in element_hashes["element_hash"][element][elements[element]]:
                            accumulated_hits.setdefault(hit, 0)
                            accumulated_hits[hit] += 1
            #Checking if the hits have the same number of elements and the same number of instances of each element
            for hit in accumulated_hits:
                if accumulated_hits[hit] == element_count and element_hashes["element_count"][hit] == element_count:
                    matches.setdefault(hit, {"score": 0, "identifier_hits": {}, "formula_hits": {}, "structure_hits": {}})
                    hittype = "No H"
                    matches[hit]["score"] += 2
                    if "H" in elements and "H" in element_hashes["cpd_elements"][hit] and elements["H"] == element_hashes["cpd_elements"][hit]["H"]:
                        hittype = "H match"
                        matches[hit]["score"] += 2
                    matches[hit]["formula_hits"][query_formula+":"+self.biochem_db.compounds.get_by_id(hit).formula] = hittype
        return matches

    def search_reactions(
        self,
        query_identifiers: Optional[list[str]] = [],
        query_ec: Optional[list[str]] = [],
        query_stoichiometry: Optional[dict[str, Any]] = None,
        cpd_hits: Optional[dict[str, Any]] = None,
        default_missing_count: Optional[float] = 1
    ) -> list[dict[str, Any]]:
        """Search for reactions in the ModelSEED database."""
        identifier_hash = self.rxn_identifier_hash
        stoichiometry_hash = self.rxn_stoichiometry_hash
        matches = {}
        for item in query_identifiers:
            item = self._standardize_string(item)
            if item in identifier_hash:
                for hit in identifier_hash[item]["ids"]:
                    matches.setdefault(hit, {"score": 10, "identifier_hits": {}, "ec_hits": {},"transport_scores":{},"equation_scores":{},"proton_matches":[]})
                    matches[hit]["identifier_hits"][item] = 1 * identifier_hash[item]["type"]
        full_hits = {}
        third_lvl_hits = {}
        for item in query_ec:
            if item in identifier_hash:
                for hit in identifier_hash[item]["ids"]:
                    matches.setdefault(hit, {"score": 0, "identifier_hits": {}, "ec_hits": {},"transport_scores":{},"equation_scores":{},"proton_matches":[]})
                    matches[hit]["ec_hits"][item] = 1 * identifier_hash[item]["type"]
                    full_hits[hit] = 1
            else:
                array = item.split(".")
                item = array[0]+"."+array[1]+"."+array[2]
                if item in identifier_hash:
                    for hit in identifier_hash[item]["ids"]:
                        matches.setdefault(hit, {"score": 0, "identifier_hits": {}, "ec_hits": {}, "transport_scores": {}, "equation_scores": {}, "proton_matches":[]})
                        matches[hit]["ec_hits"][item] = 1 * identifier_hash[item]["type"]
                        third_lvl_hits[hit] = 1
        for hit in full_hits:
            matches[hit]["score"] += 8
        for hit in third_lvl_hits:
            if hit not in full_hits:
                matches[hit]["score"] += 6
        if query_stoichiometry is not None and len(query_stoichiometry) > 0:
            #Checking for best base equation match
            signs = [-1,1]
            missing_count = default_missing_count
            if len(query_stoichiometry["metabolite_hash"]) <= 2:
                missing_count = 0
            for sign in signs:
                highest_hit_scores = {}
                highest_hit_score = 0
                highest_hit = None
                hit_counts = {}
                unmatch_cpd = {}
                unmatch_db_cpd = {}
                for base_id in query_stoichiometry["metabolite_hash"]:
                    querystoich = sign*query_stoichiometry["metabolite_hash"][base_id]
                    if base_id not in cpd_hits:
                        cpd_hits[base_id] = self.search_compounds(query_identifiers=[base_id])
                        if len(cpd_hits[base_id]) == 0:
                            cpd_hits[base_id] = {base_id: {}}
                    for cpdmatch in cpd_hits[base_id]:
                        if cpdmatch in stoichiometry_hash["metabolite_hash"]:
                            if querystoich in stoichiometry_hash["metabolite_hash"][cpdmatch]:
                                for hit in stoichiometry_hash["metabolite_hash"][cpdmatch][querystoich]:
                                    hit_counts.setdefault(hit, {})
                                    hit_counts[hit].setdefault(base_id, {})
                                    hit_counts[hit][base_id].setdefault(cpdmatch, 0)
                                    hit_counts[hit][base_id][cpdmatch] += 1
                                    highest_hit_scores[hit] = len(hit_counts[hit])/len(query_stoichiometry["metabolite_hash"])
                                    if highest_hit_scores[hit] > highest_hit_score:
                                        highest_hit = hit
                                        highest_hit_score = highest_hit_scores[hit]
                    for hit in hit_counts:
                        if base_id not in hit_counts[hit]:
                            unmatch_cpd.setdefault(hit, {})
                            unmatch_cpd[hit][base_id] = querystoich
                for hit in hit_counts:
                    unmatch_cpd.setdefault(hit, {})
                    unmatch_db_cpd.setdefault(hit, {})
                    for cpdmatch in stoichiometry_hash["rxn_hash"][hit]["metabolite_hash"]:
                        found = False
                        for base_id in hit_counts[hit]:
                            if cpdmatch in hit_counts[hit][base_id]:
                                found = True
                        if not found and cpdmatch != "cpd00067":
                            unmatch_db_cpd[hit][cpdmatch] = stoichiometry_hash["rxn_hash"][hit]["metabolite_hash"][cpdmatch]
                if highest_hit != None:
                    for hit in highest_hit_scores:
                        if hit in matches or (highest_hit_scores[hit] >= (len(query_stoichiometry["metabolite_hash"])-missing_count)/len(query_stoichiometry["metabolite_hash"]) and len(query_stoichiometry["metabolite_hash"]) == len(stoichiometry_hash["rxn_hash"][hit]["metabolite_hash"])):
                            matches.setdefault(hit, {"score": 0, "identifier_hits": {}, "ec_hits": {},"transport_scores":{},"equation_scores":{},"proton_matches":[]})
                            matches[hit]["score"] += 20*highest_hit_scores[hit]
                            matches[hit]["equation_scores"] = (highest_hit_scores[hit], len(hit_counts[hit]), sign,unmatch_cpd[hit],unmatch_db_cpd[hit],{})
                            for base_id in hit_counts[hit]:
                                for cpdmatch in hit_counts[hit][base_id]:
                                    cpd_hits[base_id][cpdmatch].setdefault("equation_hits", {})#HERE
                                    cpd_hits[base_id][cpdmatch]["equation_hits"][hit] = highest_hit_scores[hit]
                                    matches[hit]["equation_scores"][4][base_id] = cpdmatch
                #Checking for best transport match from the previous hits
                highest_hit_scores = {}
                highest_hit_score = 0
                highest_hit = None
                hit_counts = {}
                unmatch_cpd = {}
                unmatch_db_cpd = {}
                for base_id in query_stoichiometry["transport_stoichiometry"]:
                    querystoich = sign*query_stoichiometry["transport_stoichiometry"][base_id]
                    if base_id not in cpd_hits:
                        cpd_hits[base_id] = self.search_compounds(query_identifiers=[base_id])
                        if len(cpd_hits[base_id]) == 0:
                            cpd_hits[base_id] = {base_id: {}}
                    for cpdmatch in cpd_hits[base_id]:
                        if cpdmatch in stoichiometry_hash["transport_stoichiometry"]:
                            if querystoich in stoichiometry_hash["transport_stoichiometry"][cpdmatch]:
                                for hit in stoichiometry_hash["transport_stoichiometry"][cpdmatch][querystoich]:
                                    hit_counts.setdefault(hit, {})
                                    hit_counts[hit].setdefault(base_id, {})
                                    hit_counts[hit][base_id].setdefault(cpdmatch, 0)
                                    hit_counts[hit][base_id][cpdmatch] += 1
                                    highest_hit_scores[hit] = len(hit_counts[hit])/len(query_stoichiometry["transport_stoichiometry"])
                                    if highest_hit_scores[hit] > highest_hit_score:
                                        highest_hit = hit
                                        highest_hit_score = highest_hit_scores[hit]
                    for hit in hit_counts:
                        unmatch_cpd[hit] = {}
                        if base_id not in hit_counts[hit]:
                            unmatch_cpd[hit][base_id] = querystoich
                for hit in hit_counts:
                    unmatch_db_cpd[hit] = {}
                    for cpdmatch in stoichiometry_hash["rxn_hash"][hit]["transport_hash"]:
                        found = False
                        for base_id in hit_counts[hit]:
                            if cpdmatch in hit_counts[hit][base_id]:
                                found = True
                        if not found:
                            unmatch_db_cpd[hit][cpdmatch] = stoichiometry_hash["rxn_hash"][hit]["transport_hash"][cpdmatch]
                if highest_hit != None:
                    for hit in highest_hit_scores:
                        if highest_hit_scores[hit] >= 1:
                            # For pure transport reactions (no transformation), add even without identifier match
                            is_pure_transport = query_stoichiometry.get("is_pure_transport", False)
                            if hit in matches or is_pure_transport:
                                matches.setdefault(hit, {"score": 0, "identifier_hits": {}, "ec_hits": {},"transport_scores":{},"equation_scores":{},"proton_matches":[]})
                                matches[hit]["score"] += highest_hit_scores[hit]*10*len(hit_counts[hit])
                                matches[hit]["transport_scores"] = (highest_hit_scores[hit], len(hit_counts[hit]), sign,unmatch_cpd[hit],unmatch_db_cpd[hit])
                                for base_id in hit_counts[hit]:
                                    for cpdmatch in hit_counts[hit][base_id]:
                                        cpd_hits[base_id][cpdmatch].setdefault("transport_hits", {})
                                        cpd_hits[base_id][cpdmatch]["transport_hits"][hit] = highest_hit_scores[hit]
                #Increasing hit scores if the proton stoichiometry matches
                for hit in matches:
                    if hit in stoichiometry_hash["proton_stoichiometry"] and sign*query_stoichiometry["proton_stoichiometry"] == stoichiometry_hash["proton_stoichiometry"][hit]:
                        matches[hit]["score"] += 2
                        matches[hit]["proton_matches"].append(hit)
        return matches

    def get_compound_by_id(self, compound_id: str) -> Optional[Any]:
        """Get a compound by its ModelSEED ID.

        Args:
            compound_id: ModelSEED compound ID

        Returns:
            Compound object or None if not found
        """
        try:
            return self.biochem_db.compounds.get_by_id(compound_id)
        except Exception:
            return None

    def get_reaction_by_id(self, reaction_id: str) -> Optional[Any]:
        """Get a reaction by its ModelSEED ID.

        Args:
            reaction_id: ModelSEED reaction ID

        Returns:
            Reaction object or None if not found
        """
        try:
            return self.biochem_db.reactions.get_by_id(reaction_id)
        except Exception:
            return None

    def get_database_statistics(self) -> dict[str, Any]:
        """Get statistics about the ModelSEED database.

        Returns:
            Dictionary with database statistics
        """
        stats = {
            "database_path": self.modelseed_db_path,
            "total_compounds": len(self.biochem_db.compounds)
            if self.biochem_db.compounds
            else 0,
            "total_reactions": len(self.biochem_db.reactions)
            if self.biochem_db.reactions
            else 0,
        }

        # Count compounds by charge
        charge_distribution = {}
        formula_patterns = {}

        for compound in self.biochem_db.compounds:
            charge = getattr(compound, "charge", 0)
            charge_distribution[charge] = charge_distribution.get(charge, 0) + 1

            # Count common formula patterns
            if compound.formula:
                # Extract major elements
                elements = re.findall(r"[A-Z][a-z]?", compound.formula)
                for element in elements:
                    formula_patterns[element] = formula_patterns.get(element, 0) + 1

        stats["charge_distribution"] = charge_distribution
        stats["common_elements"] = dict(
            sorted(formula_patterns.items(), key=lambda x: x[1], reverse=True)[:10]
        )

        # Count reactions by reversibility
        reversibility_stats = {}
        for reaction in self.biochem_db.reactions:
            reversibility = getattr(reaction, "reversibility", "unknown")
            reversibility_stats[reversibility] = (
                reversibility_stats.get(reversibility, 0) + 1
            )

        stats["reversibility_distribution"] = reversibility_stats

        return stats

    def reaction_to_string(self,reaction):
        """Converts reaction into string representation."""
        [base_id, compartment, index] = self._parse_id(reaction)
        name = re.sub(r'\s*\[[a-zA-Z0-9]+\]$', '', reaction.name)
        output = {"rxnstring": base_id + "(" + name + ")","base_id": base_id,"compartment": compartment,"index": index}
        if compartment != None and compartment != "c":
            output["rxnstring"] += "[" + str(compartment) + "]"
        equation = reaction.build_reaction_string(use_metabolite_names=True)
        if "<--" in equation:
            array = equation.split("<--")
            equation = array[1] + " --> " + array[0]
            output["reversed"] = True
        output["rxnstring"] += ": " + equation
        return output

    def reaction_id_to_msid(self,reaction_id):
        """Converts reaction ID into ModelSEED ID if possible."""
        pattern = re.compile(r"rxn\d+")
        match = pattern.search(reaction_id)
        if match:
            return match.group()
        return None

    def reaction_to_msid(self,reaction):
        """Converts reaction into ModelSEED ID if possible."""
        pattern = re.compile(r"rxn\d+")
        idstring = None
        if isinstance(reaction, str):
            idstring = reaction
        else:
            idstring = reaction.id
        match = pattern.search(idstring)
        if match:
            return match.group()
        if not isinstance(reaction, str):
            for anno_type in reaction.annotation:
                if isinstance(reaction.annotation[anno_type], set):
                    for alias in reaction.annotation[anno_type]:
                        match = pattern.search(alias)
                        if match:
                            return match.group()
        return None

    def reaction_directionality_from_bounds(self, reaction, tol=1e-9):
        """
        Classify directionality from a Reaction's bounds only.

        Returns one of: 'forward', 'reverse', 'reversible', 'blocked'.
        """
        from ..modeling.model_directionality import directionality_from_bounds

        return directionality_from_bounds(reaction, tol)

    def reaction_biochem_directionality(self,reaction):
        """Determines the directionalities of a reaction in the ModelSEED biochemistry database."""
        rxnobj = self.get_reaction_by_id(reaction)
        if rxnobj is None:
            return None
        return self.reaction_directionality_from_bounds(rxnobj)

    def build_model_metabolite_index(self,model):
        """Build a hash of metabolite base IDs linked to compartments"""
        metabolite_index = {}
        base_id_index = {}
        for met in model.metabolites:
            (base_id,compartment,index) = self._parse_id(met)
            metabolite_index[met.id] = {
                "base_id": base_id,
                "compartment": compartment,
                "index": index
            }
            compartment_index = base_id_index.get(base_id,{})
            compartment_index[compartment] = met
        return metabolite_index,base_id_index

    def is_water(self,met):
        (base_id,compartment,index) = self._parse_id(met)
        if base_id in ["h2o","cpd00001"]:
            return True
        if met.formula == "H2O" and met.charge == 0:
            return True
        return False

    def is_proton(self,met):
        (base_id,compartment,index) = self._parse_id(met)
        if base_id in ["h","cpd00067"]:
            return True
        if met.formula == "H" and met.charge == 1:
            return True
        return False

    def find_proton_in_compartment(self,model, compartment):
        """Find or create H+ metabolite in the given compartment."""
        metabolite_index,base_id_index = self.build_model_metabolite_index(model)
        h_base_ids = ["h","cpd00067"]
        for item in h_base_ids:
            if item in base_id_index:
                if compartment in base_id_index[item]:
                    return base_id_index[item][compartment]
        for met in model.metabolites:
            if met.formula == "H" and met.charge == 1 and metabolite_index[met.id]["compartment"] == compartment:
                return met
        return None

    def parse_formula(self,formula_str):
        """Parse a chemical formula string into element counts."""
        if not formula_str or pd.isna(formula_str):
            return {}
        elements = {}
        # Match element symbols followed by optional counts
        import re
        matches = re.findall(r'([A-Z][a-z]?)(\d*)', formula_str)
        for element, count in matches:
            if element:
                elements[element] = elements.get(element, 0) + (int(count) if count else 1)
        return elements

    def check_reaction_balance(self,rxn):
        """Check mass and charge balance for a reaction.

        Returns:
            dict with keys:
            - 'mass_balanced': bool
            - 'charge_balanced': bool
            - 'element_imbalance': dict of element -> imbalance (positive = excess on product side)
            - 'charge_imbalance': int (positive = excess positive charge on product side)
            - 'missing_formulas': list of metabolite IDs missing formulas
        """
        element_balance = defaultdict(float)
        charge_balance = 0
        missing_formulas = []
        stoichiometry = {}

        for met, coeff in rxn.metabolites.items():
            # Check formula using COBRApy's built-in elements property
            if met.formula and not pd.isna(met.formula) and met.formula != '':
                elements = met.elements  # COBRApy parses formula automatically
                for element, count in elements.items():
                    element_balance[element] += coeff * count
            else:
                missing_formulas.append(met.id)

            # Check charge
            if met.charge is not None:
                charge_balance += coeff * met.charge

            stoichiometry[met.id] = {
                'formula': met.formula,
                'charge': met.charge,
                'coefficient': coeff,
                'deltag': met.notes.get('deltag', None)
            }
            if "seed.compound" in met.annotation:
                stoichiometry[met.id]['seed_compound'] = met.annotation['seed.compound']

        # Round to handle floating point errors
        element_imbalance = {k: round(v, 6) for k, v in element_balance.items() if round(v, 6) != 0}
        charge_imbalance = round(charge_balance, 6)

        return {
            'mass_balanced': len(element_imbalance) == 0,
            'charge_balanced': charge_imbalance == 0,
            'element_imbalance': element_imbalance,
            'charge_imbalance': charge_imbalance,
            'missing_formulas': missing_formulas,
            'stoichiometry': stoichiometry
        }

    def can_fix_with_protons(self,balance_result):
        """Check if imbalance can be fixed by adjusting H+ only.

        Returns:
            tuple (can_fix: bool, proton_adjustment: float)
            proton_adjustment is the number of H+ to ADD to the reaction
            (negative means remove H+ from products / add to substrates)
        """
        elem_imbalance = balance_result['element_imbalance']
        charge_imbalance = balance_result['charge_imbalance']

        # If only H is imbalanced (or nothing is imbalanced in mass)
        non_h_imbalance = {k: v for k, v in elem_imbalance.items() if k != 'H'}

        if non_h_imbalance:
            # There's an imbalance in elements other than H
            return False, 0

        # Get H imbalance (positive = excess H on product side)
        h_imbalance = elem_imbalance.get('H', 0)

        # Check if H imbalance matches charge imbalance
        # H+ has +1 charge, so adding 1 H+ adds +1 charge and +1 H
        # To fix: we need to add protons to the substrate side (negative coeff)
        # proton_adjustment = -h_imbalance (to cancel out the H excess)

        # Verify that fixing H also fixes charge
        # If we add -h_imbalance protons (to substrate side),
        # charge change = -h_imbalance * 1 = -h_imbalance
        # This should equal -charge_imbalance to balance

        if h_imbalance == charge_imbalance:
            # Both can be fixed by adjusting H+ by -h_imbalance
            return True, -h_imbalance
        elif h_imbalance == 0 and charge_imbalance != 0:
            # No H imbalance but charge is off - can fix with H+
            return True, -charge_imbalance
        else:
            # H and charge imbalances don't match - can't fix with just H+
            return False, 0


# ── Composition-based implementation ─────────────────────────────────────

import logging as _logging

_biochem_logger = _logging.getLogger(__name__)


class MSBiochemUtilsImpl:
    """Composition-based ModelSEED biochemistry utilities.

    Holds ``env: SharedEnvUtils`` instead of inheriting from it.

    Every method and index property that used to be a copy-pasted duplicate of
    the ``MSBiochemUtils`` body is now the SAME function/property object, bound
    here by class attribute (``identifier_hash = MSBiochemUtils.identifier_hash``).
    Those bodies only touch attributes this class also defines (``biochem_db``,
    the ``_*_hash`` caches, ``_standardize_string``, ``log_*``), so one
    definition serves both classes and the two can no longer drift.

    Deliberately NOT shared: ``_parse_id`` (this class uses the canonical
    ``model_helpers._parse_id``, which normalises compartments and returns
    ``None`` for a missing index; the legacy one returns ``""`` and keeps the
    raw compartment, and ``ModelStandardizationUtils`` string-concatenates that
    index) and the logging hooks.  Methods that call ``self._parse_id`` inherit
    that difference, exactly as before.
    """

    def __init__(self, env, modelseed_db_path=None, auto_download=True):
        self._env = env
        self.modelseed_db_path = _resolve_modelseed_db_path(env, modelseed_db_path)
        self.auto_download = auto_download
        self._biochem_db = None
        self._db_error: Optional[str] = None  # set when DB load fails
        self._identifier_hash = None
        self._structure_hash = None
        self._element_hashes = None
        self._rxn_identifier_hash = None
        self._rxn_stoichiometry_hash = None

        # Attempt DB load; store error instead of raising so the object is
        # still constructable for capability discovery (registry WP3).
        # Any method that actually needs the DB will raise at call time.
        try:
            self._ensure_database_available()
        except Exception as exc:
            self._db_error = str(exc)

    @property
    def available(self) -> bool:
        """Return True if the ModelSEED database loaded successfully."""
        return self._biochem_db is not None

    @property
    def unavailable_reason(self) -> Optional[str]:
        """Return the DB-load error message when unavailable, else None."""
        return self._db_error

    @property
    def env(self):
        return self._env

    def log_info(self, msg):
        _biochem_logger.info(msg)

    def log_warning(self, msg, *a):
        _biochem_logger.warning(msg, *a)

    def log_error(self, msg):
        _biochem_logger.error(msg)

    def log_debug(self, msg):
        _biochem_logger.debug(msg)

    def log_critical(self, msg):
        _biochem_logger.critical(msg)

    def _parse_id(self, object_or_id):
        from ..modeling.model_helpers import _parse_id
        return _parse_id(object_or_id)

    # ── Shared with MSBiochemUtils: one definition each ──────────────────
    _ensure_database_available = MSBiochemUtils._ensure_database_available
    biochem_db = MSBiochemUtils.biochem_db
    identifier_hash = MSBiochemUtils.identifier_hash
    rxn_identifier_hash = MSBiochemUtils.rxn_identifier_hash
    rxn_stoichiometry_hash = MSBiochemUtils.rxn_stoichiometry_hash
    structure_hash = MSBiochemUtils.structure_hash
    element_hashes = MSBiochemUtils.element_hashes
    _standardize_string = MSBiochemUtils._standardize_string
    _parse_formula = MSBiochemUtils._parse_formula
    normalize_compound_name = MSBiochemUtils.normalize_compound_name
    normalize_and_search_compound = MSBiochemUtils.normalize_and_search_compound
    update_database = MSBiochemUtils.update_database
    search_reactions = MSBiochemUtils.search_reactions
    get_database_statistics = MSBiochemUtils.get_database_statistics
    reaction_to_string = MSBiochemUtils.reaction_to_string
    reaction_id_to_msid = MSBiochemUtils.reaction_id_to_msid
    reaction_to_msid = MSBiochemUtils.reaction_to_msid
    reaction_directionality_from_bounds = MSBiochemUtils.reaction_directionality_from_bounds
    reaction_biochem_directionality = MSBiochemUtils.reaction_biochem_directionality
    build_model_metabolite_index = MSBiochemUtils.build_model_metabolite_index
    is_water = MSBiochemUtils.is_water
    is_proton = MSBiochemUtils.is_proton
    find_proton_in_compartment = MSBiochemUtils.find_proton_in_compartment
    parse_formula = MSBiochemUtils.parse_formula
    check_reaction_balance = MSBiochemUtils.check_reaction_balance
    can_fix_with_protons = MSBiochemUtils.can_fix_with_protons

    # Capability-decorated entry points stay as thin wrappers: the decorator
    # tags the function object, and tagging the shared legacy function would
    # also register it on MSBiochemUtils.
    @capability(
        domain="biochem",
        summary="Search ModelSEED biochemistry compounds by identifier, structure, or formula.",
        tags=("biochem", "lookup", "readonly"),
        visibility="public",
    )
    def search_compounds(self, query_identifiers=[], query_structures=[], query_formula=None):
        return MSBiochemUtils.search_compounds(self, query_identifiers, query_structures, query_formula)

    @capability(
        domain="biochem",
        summary="Retrieve a ModelSEED compound object by its ID (e.g. 'cpd00001').",
        tags=("biochem", "lookup", "readonly"),
        visibility="public",
    )
    def get_compound_by_id(self, compound_id):
        return MSBiochemUtils.get_compound_by_id(self, compound_id)

    @capability(
        domain="biochem",
        summary="Retrieve a ModelSEED reaction object by its ID (e.g. 'rxn00001').",
        tags=("biochem", "lookup", "readonly"),
        visibility="public",
    )
    def get_reaction_by_id(self, reaction_id):
        return MSBiochemUtils.get_reaction_by_id(self, reaction_id)


# ---------------------------------------------------------------------------
# Attach pydantic schemas to the capability drafts on MSBiochemUtilsImpl.
#
# This runs once at module-import time (pydantic is always available).
# Keeping the import here (rather than inside the @capability call) keeps
# the decorator call itself concise and schema-free.
# ---------------------------------------------------------------------------

try:
    from ...core.capability import _CAPABILITY_ATTR
    from .schemas import (
        GetCompoundByIdInput,
        GetCompoundByIdOutput,
        GetReactionByIdInput,
        GetReactionByIdOutput,
        SearchCompoundsInput,
        SearchCompoundsOutput,
    )

    _drafts = {
        "search_compounds": (SearchCompoundsInput, SearchCompoundsOutput),
        "get_compound_by_id": (GetCompoundByIdInput, GetCompoundByIdOutput),
        "get_reaction_by_id": (GetReactionByIdInput, GetReactionByIdOutput),
    }
    for _method_name, (_in, _out) in _drafts.items():
        _fn = getattr(MSBiochemUtilsImpl, _method_name)
        _draft = getattr(_fn, _CAPABILITY_ATTR, None)
        if _draft is not None:
            _draft.input_model = _in
            _draft.output_model = _out

    del _drafts, _method_name, _fn, _draft, _in, _out  # noqa: F821
except Exception:
    # Pydantic or schema import failure must never crash the module.
    pass
