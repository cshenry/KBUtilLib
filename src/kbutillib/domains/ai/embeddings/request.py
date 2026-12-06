"""Versioned, ordered input for one or more embedding models."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import re

from .registry import BLOCKED_MODELS, MODEL_REGISTRY, resolve_layer
from .sequences import validate_ids
from .translate import _validate_table


@dataclass(frozen=True)
class EmbeddingRequest:
    ids: tuple[str, ...]
    sequences: tuple[str, ...]
    models: tuple[str, ...]
    modality: str
    source_kind: str = "sequences"
    layers: Mapping[str, int | str] = field(default_factory=dict)
    translation_table: int = 11
    max_units: int = 5000
    device: str | None = None
    max_batch_units: int = 4096
    schema_version: int = 1

    def __post_init__(self):
        if type(self.schema_version) is not int or self.schema_version != 1:
            raise ValueError("EmbeddingRequest schema_version must be 1")
        for name in ("ids", "sequences", "models"):
            value = getattr(self, name)
            if not isinstance(value, (tuple, list)) or not value or any(
                not isinstance(item, str) for item in value
            ):
                raise ValueError(f"{name} must be a non-empty array of strings")
            object.__setattr__(self, name, tuple(value))
        validate_ids(self.ids)
        if len(self.ids) != len(self.sequences):
            raise ValueError("ids and sequences must have the same length")
        if len(set(self.models)) != len(self.models):
            raise ValueError("model keys must be unique")
        if self.modality not in ("protein", "dna"):
            raise ValueError("modality must be protein or dna")
        if not isinstance(self.source_kind, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", self.source_kind):
            raise ValueError("source_kind must be a lowercase identifier")
        _validate_table(self.translation_table)
        for name in ("max_units", "max_batch_units"):
            value = getattr(self, name)
            if type(value) is not int or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if self.device is not None and (
            not isinstance(self.device, str) or not re.fullmatch(r"cpu|cuda(?::[0-9]+)?", self.device)
        ):
            raise ValueError("device must be cpu, cuda or cuda:N")
        if not isinstance(self.layers, Mapping) or self.layers.keys() - set(self.models):
            raise ValueError("layers must map requested model keys to layer selectors")
        layers = {}
        for key in self.models:
            if key not in MODEL_REGISTRY:
                raise ValueError(f"unknown embedding model {key!r}")
            spec = MODEL_REGISTRY[key]
            if key in BLOCKED_MODELS:
                raise ValueError(f"{key} is unavailable: {BLOCKED_MODELS[key]}")
            if self.modality not in spec.modalities:
                raise ValueError(f"{key} does not accept {self.modality}")
            if key in self.layers and type(self.layers[key]) not in (int, str):
                raise ValueError("layer selectors must be integers or strings")
            block, selector = resolve_layer(key, self.layers.get(key))
            if block is not None:
                layers[key] = block
            elif selector == "last_hidden_state":
                layers[key] = "final"
        object.__setattr__(self, "layers", layers)

    @classmethod
    def from_dict(cls, document):
        if not isinstance(document, dict) or "schema_version" not in document:
            raise ValueError("expected a versioned EmbeddingRequest object")
        return cls(**document)
