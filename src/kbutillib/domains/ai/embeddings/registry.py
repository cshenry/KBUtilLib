"""Pinned model metadata and offline staging checks.

The packaged evidence is drawn from agent-io/research/embedding-v2-staging-record.json
and embedding-v2-smoke.json. Staging supplies the pins and the smoke supplies
the named inventory for those same revisions. Live acceptance r2 supplies
default-batch GPU peaks for calibrating public reserves.
"""

from __future__ import annotations

import math
import shlex
from collections.abc import Mapping
from dataclasses import dataclass
from importlib.resources import as_file, files
from pathlib import Path
from types import MappingProxyType

from .guards import PrivateCacheGuard, sha256_file, verify_remote_code
from .sequences import read_json


@dataclass(frozen=True)
class EmbeddingModelSpec:
    key: str
    family: str
    runtime: str
    checkpoint: str
    revision: str
    distribution: str
    license: str
    modalities: frozenset[str]
    model_class: str
    trust_remote_code: bool
    code_sha256: Mapping[str, str] | None
    embedding_dim: int
    n_layers: int
    default_layer: int | str | None
    max_units: Mapping[str, int]
    specials: Mapping[str, tuple[str, ...]]
    pre_tokenise: str
    compute_dtype_gpu: str
    compute_dtype_cpu: str
    native_normalised: bool
    depends_on: tuple[str, ...]
    requires: Mapping[str, str]
    accepted_layer_selectors: tuple[str, ...]
    required_files: Mapping[str, int]
    hidden_state_offset: int
    reserve_gib: int
    reserve_basis: str
    artifact_md5: str | None = None
    max_batch_units: int | None = None

    def biological_span(self, mode: str, n_units: int) -> slice:
        layout = self.specials[mode]
        start = int(bool(layout) and layout[0] == "<cls>")
        return slice(start, start + n_units)

    def hidden_state_index(self, block: int) -> int:
        return block + self.hidden_state_offset


@dataclass(frozen=True)
class SpecStatus:
    loadable: bool
    missing_prerequisite: str | None = None
    reason: str | None = None


# PRD D3 dimensions and D12 footprints. ProtT5's 2.25 GiB checkpoint
# already uses half precision. Other listed HF footprints are fp32.
_ESM2 = (
    ("8m", 320, 6, 0.09),
    ("35m", 480, 12, 0.38),
    ("150m", 640, 30, 1.66),
    ("650m", 1280, 33, 7.29),
    ("3b", 2560, 36, 21.16),
    ("15b", 5120, 48, 56.38),
)
_ESMC = (("300m", 960, 30, 1.24), ("600m", 1152, 36, 2.14), ("6b", 2560, 80, 23.66))
_GENSLM = (
    ("300m", 960, 30, 24, 1.26),
    ("600m", 1152, 36, 32, 2.16),
    ("6b", 2560, 80, 64, 23.77),
)
_GIB = 2**30


def _build_registry(evidence: Mapping) -> tuple[dict[str, EmbeddingModelSpec], dict[str, str]]:
    registry = {}
    blocked = {}
    peaks_gib = evidence.get("live_acceptance_gpu_peaks", {}).get("peaks_gib", {})

    def add(
        key, *, family, runtime, width, layers, default, loader, license,
        gpu_dtype, limits, weights_gib, reserve=None, pre_tokenise="none",
    ):
        private = family == "genslm_esmc"
        artifact = family == "horizyn"
        if artifact:
            staged = evidence.get("horizyn1", {})
            revision = staged.get("sha256")
            checkpoint = Path(staged.get("artifact", "")).name
            measured = evidence.get("horizyn1_smoke", {})
            measured_revision = measured.get("sha256")
            inventory = {checkpoint: staged["bytes"]} if checkpoint and "bytes" in staged else {}
            attestation = evidence.get("prott5_identity_attestation", {})
            prott5_revision = evidence.get("rows", {}).get("prott5", {}).get("revision")
            if revision and (
                not prott5_revision or not attestation.get("attested")
                or attestation.get("revision") != prott5_revision
            ):
                blocked[key] = "prott5 identity not attested"
                return
        else:
            staged = evidence.get("rows", {}).get(key, {})
            revision = staged.get("revision")
            checkpoint = staged.get("repo")
            measured = staged.get("smoke", {})
            measured_revision = measured.get("revision")
            inventory = measured.get("files", {})

        hashes = staged.get("code_sha256")
        hidden_count = measured.get("hidden_state_count")
        expected_counts = (layers, layers + 1) if private else (layers + 1,)
        if not revision:
            blocked[key] = "revision not observed"
        elif private and not hashes:
            blocked[key] = "code_sha256 not measured"
        elif measured.get("status") != "pass":
            blocked[key] = f"smoke gate: {measured.get('status', 'evidence missing')}"
        elif measured_revision != revision:
            blocked[key] = "smoke gate: revision mismatch"
        elif measured.get("width") != width:
            blocked[key] = "smoke gate: embedding width"
        elif not artifact and hidden_count not in expected_counts:
            blocked[key] = "smoke gate: hidden state count"
        elif not inventory:
            blocked[key] = "smoke gate: required-file inventory missing"
        if key in blocked:
            return

        requires = {"torch": "", "transformers": "", "huggingface_hub": "", "safetensors": ""}
        selectors = ("final",)
        if private:
            requires["transformers"] = ">=4.50,<4.51"
        elif family == "esmc":
            requires["transformers"] = "==5.16.0"
            selectors = ("final", "penultimate")
        elif artifact:
            requires = {"torch": "", "horizyn": ""}
            selectors = ()
        elif key == "prott5":
            requires["sentencepiece"] = ""

        if artifact:
            # Its biological span is the dependent ProtT5 pooling span.
            layouts = {"protein": ("</s>",)}
        else:
            layouts = {
                mode: tuple(measured.get("specials", {}).get(mode, ())) for mode in limits
            }
        expected_layout = ("</s>",) if key == "prott5" or artifact else ("<cls>", "<eos>")
        if any(layout != expected_layout for layout in layouts.values()):
            blocked[key] = "smoke gate: special-token layout"
            return

        if private:
            reserve_basis = "fp32 smoke peak, conservative for bf16"
        else:
            reserve = math.ceil(weights_gib + 3 + 1)
            reserve_basis = "GPU dtype weights + 3 GiB activations + 1 GiB context"
            if key in peaks_gib:
                measured_reserve = math.ceil(peaks_gib[key]) + 1
                if measured_reserve > reserve:
                    reserve = measured_reserve
                    reserve_basis = (
                        "measured GPU peak + 1 GiB (live acceptance r2, default batch); "
                        "exceeds weights + 3 GiB activations + 1 GiB context"
                    )

        registry[key] = EmbeddingModelSpec(
            key=key, family=family, runtime=runtime, checkpoint=checkpoint, revision=revision,
            distribution="serve_only" if private else "open", license=license,
            modalities=frozenset({"protein", "dna"}), model_class=loader, trust_remote_code=private,
            code_sha256=MappingProxyType(hashes) if hashes else None, embedding_dim=width,
            n_layers=layers, default_layer=default, max_units=MappingProxyType(limits),
            specials=MappingProxyType(layouts), pre_tokenise=pre_tokenise,
            compute_dtype_gpu=gpu_dtype, compute_dtype_cpu="fp32", native_normalised=artifact,
            depends_on=("prott5",) if artifact else (), requires=MappingProxyType(requires),
            accepted_layer_selectors=selectors, required_files=MappingProxyType(inventory),
            hidden_state_offset=-1 if private and hidden_count == layers else 0,
            reserve_gib=reserve, reserve_basis=reserve_basis,
            artifact_md5=staged.get("md5") if artifact else None,
            max_batch_units=evidence["genslm_6b_max_batch_units"] if private else None,
        )

    if any(evidence.get("rows", {}).get(f"genslm_esmc_{size}", {}).get("revision")
           for size, *_ in _GENSLM):
        peak_gib = evidence["genslm_6b_peak_bytes"] / _GIB
        for size, width, layers, default, fp32_gib in _GENSLM:
            reserve = (math.ceil(peak_gib) + 1 if size == "6b" else
                       math.ceil(fp32_gib + (peak_gib - 23.77) * layers * width / (80 * 2560) + 1))
            add(f"genslm_esmc_{size}", family="genslm_esmc", runtime="genslm_esmc",
                width=width, layers=layers, default=default, loader="remote", license="undeclared",
                gpu_dtype="bf16", limits={"protein": 2046, "codon": 1022}, weights_gib=fp32_gib,
                reserve=reserve, pre_tokenise="codon")
    else:
        blocked.update({f"genslm_esmc_{size}": "revision not observed" for size, *_ in _GENSLM})
    for size, width, layers, fp32_gib in _ESM2:
        dtype = "bf16" if size == "15b" else "fp32"
        add(f"esm2_{size}", family="hf_encoder", runtime="science", width=width, layers=layers,
            default="final", loader="EsmModel", license="MIT", gpu_dtype=dtype,
            limits={"protein": 1022}, weights_gib=fp32_gib / 2 if dtype == "bf16" else fp32_gib)
    for size, width, layers, fp32_gib in _ESMC:
        add(f"esmc_{size}", family="esmc", runtime="esmc", width=width, layers=layers,
            default="penultimate", loader="EsmcModel", license="MIT", gpu_dtype="fp32",
            limits={"protein": 2046}, weights_gib=fp32_gib)
    add("prott5", family="hf_encoder", runtime="science", width=1024, layers=24,
        default="final", loader="T5EncoderModel", license="undeclared", gpu_dtype="fp16",
        limits={"protein": 5000}, weights_gib=2.25, pre_tokenise="uzob_spaced")
    add("horizyn1", family="horizyn", runtime="science", width=512, layers=0,
        default=None, loader="HorizynLitModule", license="open (as deployed)", gpu_dtype="fp32",
        limits={"protein": 5000}, weights_gib=evidence.get("horizyn1", {}).get("bytes", 0) / _GIB)
    return registry, blocked


# The file travels with the installed library so status never depends on a checkout.

with as_file(files(__package__).joinpath("registry_evidence.json")) as _evidence_path:
    MODEL_REGISTRY, BLOCKED_MODELS = _build_registry(read_json(_evidence_path))


def resolve_layer(key: str, value: int | str | None = None) -> tuple[int | None, str]:
    spec = MODEL_REGISTRY[key]
    if spec.family == "horizyn":
        if value is not None:
            raise ValueError(f"{key} does not accept a layer override")
        return None, "target_encoder"
    value = spec.default_layer if value is None else value
    limit = spec.n_layers - (spec.family == "esmc")
    if value == "final":
        if spec.family == "esmc":
            return None, "last_hidden_state"
        value = spec.n_layers
    elif value == "penultimate" and "penultimate" in spec.accepted_layer_selectors:
        value = limit
    if type(value) is not int or not 1 <= value <= limit:
        raise ValueError(f"{key} layer must be in 1..{limit} or one of {spec.accepted_layer_selectors}")
    return value, "hidden_states"


def verify_staging(
    spec: EmbeddingModelSpec, *, cache_dir=None, private_cache_dir=None, artifacts_dir=None,
) -> Path:
    """Verify a pinned local snapshot or artifact without importing a backend."""
    if spec.family == "horizyn":
        root = Path(artifacts_dir) if artifacts_dir is not None else Path(cache_dir) / "artifacts"
        location = root / "horizyn-1"
    else:
        root = Path(private_cache_dir if spec.distribution == "serve_only" else cache_dir).resolve()
        repo = "models--" + spec.checkpoint.replace("/", "--")
        location = root / "hf-hub" / repo / "snapshots" / spec.revision
    guard = PrivateCacheGuard(root) if spec.distribution == "serve_only" else None
    if guard:
        location = guard.check(location)
        if set(spec.required_files) != {member.name for member in location.iterdir()}:
            raise PermissionError("private snapshot inventory does not match the pinned revision")
    for name, size in spec.required_files.items():
        member = location / name
        if guard:
            member = guard.check(member)
        if not member.is_file() or member.stat().st_size != size:
            raise FileNotFoundError(f"missing or wrong size: {name}")
    if guard:
        verify_remote_code(location, spec.code_sha256 or {}, guard)
    if spec.family == "horizyn":
        artifact = location / spec.checkpoint
        if sha256_file(artifact) != spec.revision:
            raise PermissionError("artifact SHA-256 mismatch")
        return artifact
    return location


def ensure_command(key, cache_dir=None, private_cache_dir=None, artifacts_dir=None):
    command = f"python -m kbutillib.domains.ai.embeddings ensure --models {key}"
    command += f" --cache-dir {shlex.quote(str(cache_dir)) if cache_dir is not None else 'ROOT'}"
    if private_cache_dir is not None:
        command += f" --private-cache-dir {shlex.quote(str(private_cache_dir))}"
    if artifacts_dir is not None:
        command += f" --artifacts-dir {shlex.quote(str(artifacts_dir))}"
    return command


def _spec_status(key, cache_dir, private_cache_dir, artifacts_dir) -> SpecStatus:
    if key in BLOCKED_MODELS:
        return SpecStatus(False, reason=BLOCKED_MODELS[key])
    spec = MODEL_REGISTRY.get(key)
    if spec is None:
        return SpecStatus(False, reason=f"unknown embedding model {key!r}")
    private = spec.distribution == "serve_only"
    if private and private_cache_dir is None:
        name = "KBDL_EMBEDDING_PRIVATE_CACHE"
        return SpecStatus(False, name, f"{key} requires {name}. Run {ensure_command(key, cache_dir, 'ROOT')}")
    for dependency in spec.depends_on:
        status = _spec_status(dependency, cache_dir, private_cache_dir, artifacts_dir)
        if not status.loadable:
            return SpecStatus(False, status.missing_prerequisite, f"{key} depends on {dependency}: {status.reason}")

    root = private_cache_dir if private else cache_dir
    if spec.family == "horizyn":
        root = artifacts_dir if artifacts_dir is not None else cache_dir
    command = ensure_command(key, cache_dir, private_cache_dir if private else None,
                             artifacts_dir if spec.family == "horizyn" else None)
    if root is None:
        return SpecStatus(False, "staging", f"{key} is not staged. Run {command}")
    try:
        verify_staging(spec, cache_dir=cache_dir, private_cache_dir=private_cache_dir, artifacts_dir=artifacts_dir)
    except (OSError, ValueError, RuntimeError) as exc:
        # Private cache addresses belong in the direct guard exception, not in status reports.
        detail = str(exc) if not private else type(exc).__name__
        return SpecStatus(False, "staging", f"{key} failed staging verification ({detail}). Run {command}")
    return SpecStatus(True)


def spec_status(
    key: str, *, cache_dir: str | Path | None = None, private_cache_dir: str | Path | None = None,
    artifacts_dir: str | Path | None = None,
) -> SpecStatus:
    """Report static availability. The runner checks runtime imports separately."""
    return _spec_status(key, cache_dir, private_cache_dir, artifacts_dir)
