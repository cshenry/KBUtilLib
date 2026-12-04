"""Legacy ProtT5 mapping API backed by :mod:`kbutillib.domains.ai.embeddings`.

The shared driver handles lazy model loading, device placement and precision,
forward passes with OOM back-off, and pooling over residues without padding or
EOS. This adapter preserves the legacy UZOB tokenisation, residue-budget
batching, truncation reporting, and one float32 vector per input id.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from kbutillib.core.shared_env_utils import SharedEnvUtils

__all__ = ["ProtT5Utils", "ProtT5UtilsImpl"]

# Default HuggingFace model id / path for the ProtT5 encoder.
DEFAULT_MODEL_PATH = "Rostlab/prot_t5_xl_half_uniref50-enc"

# ProtT5 embedding dimensionality (per-residue and, after mean-pooling,
# per-protein).
EMBEDDING_DIM = 1024

# Rare / ambiguous residues ProtT5 was trained to treat as ``X``.
_UZOB = re.compile(r"[UZOB]")


class ProtT5Utils(SharedEnvUtils):
    """Embed protein sequences with the ProtT5 encoder.

    The single public method, :meth:`embed_proteins`, maps ``{id: sequence}`` to
    ``{id: 1024-d float32 vector}``. Everything else — tokenisation, residue-count
    batching, padding-safe mean-pooling, device selection, half precision, OOM
    back-off and truncation reporting — is handled internally.

    Args:
        model_path: HuggingFace model id or local path for the ProtT5 encoder.
            Defaults to ``Rostlab/prot_t5_xl_half_uniref50-enc``.
        device: Compute device override (``"cpu"`` or ``"cuda"``). When ``None``
            (default), CUDA is used if available, otherwise CPU.
        max_residues: Sequences longer than this are truncated to this length,
            and their ids reported to the caller. Defaults to 5000.
        max_batch_residues: Upper bound on the total residue count per forward
            pass. Batches are packed greedily up to this bound. Defaults to 4096.
        model_name: Guard-only, keyword-only. Not a real parameter — the
            checkpoint is selected via ``model_path``. Passing ``model_name``
            (anything other than ``None``) raises :class:`TypeError` so the
            once-shipped mistake of calling ``ProtT5Utils(model_name=...)``
            fails loudly instead of being silently absorbed as a dead attribute.
        **kwargs: Additional keyword arguments forwarded to
            :class:`~kbutillib.core.shared_env_utils.SharedEnvUtils`.

    Attributes:
        truncated_ids: Ids of the sequences truncated during the most recent
            :meth:`embed_proteins` call.

    Example::

        from kbutillib.domains.ai.prott5_utils import ProtT5Utils

        util = ProtT5Utils()
        vectors = util.embed_proteins({"p1": "MKV...", "p2": "MTA..."})
        vectors["p1"].shape  # (1024,)
        util.truncated_ids    # ids of any sequences that were truncated
    """

    def __init__(
        self,
        model_path: str = DEFAULT_MODEL_PATH,
        device: Optional[str] = None,
        max_residues: int = 5000,
        max_batch_residues: int = 4096,
        *,
        model_name: Optional[str] = None,
        **kwargs: Any,
    ) -> None:
        # Guard against the constructor-keyword mistake that once shipped
        # silently: a caller passing ``model_name=`` meant ``model_path=``, but
        # BaseUtils.__init__ swallows unknown kwargs (setattr), so the intended
        # checkpoint was discarded with no error. Fail loudly instead of aliasing
        # or warning — silence is the exact failure mode being prevented.
        if model_name is not None:
            raise TypeError(
                "ProtT5Utils has no 'model_name' parameter; "
                "use 'model_path' instead."
            )

        super().__init__(**kwargs)

        if max_residues < 1:
            raise ValueError("max_residues must be >= 1")
        if max_batch_residues < 1:
            raise ValueError("max_batch_residues must be >= 1")

        self.model_path = model_path
        self._device_override = device
        self.max_residues = max_residues
        self.max_batch_residues = max_batch_residues

        # Lazy: loaded on first embed_proteins call.
        self._tokenizer = None
        self._model = None
        self._device: Optional[str] = None

        # Ids truncated during the most recent embed_proteins call.
        self.truncated_ids: List[str] = []

    # ------------------------------------------------------------------
    # Device / model loading
    # ------------------------------------------------------------------

    def _get_device(self) -> str:
        """Return the compute device string, auto-selecting CUDA when available.

        Falls back to CPU when torch is missing or reports no CUDA device.
        """
        if self._device_override is not None:
            return self._device_override
        try:
            import torch  # type: ignore[import]

            return "cuda" if torch.cuda.is_available() else "cpu"
        except ImportError:
            return "cpu"

    @staticmethod
    def _clean_sequence(sequence: str) -> str:
        """Prepare one raw sequence for the ProtT5 tokenizer.

        Uppercases, strips whitespace, maps the rare residues ``U``, ``Z``,
        ``O`` and ``B`` to ``X``, and space-separates the residues (ProtT5
        requires one space between each residue).

        Args:
            sequence: Raw amino-acid sequence (no spaces expected).

        Returns:
            A space-separated, UZOB-mapped residue string ready for the
            tokenizer.
        """
        seq = sequence.upper().strip()
        # Drop any internal whitespace the caller may have included so residue
        # separation is exactly single-spaced.
        seq = re.sub(r"\s+", "", seq)
        seq = _UZOB.sub("X", seq)
        return " ".join(seq)

    # ------------------------------------------------------------------
    # Batching (pure — by total residue count, not sequence count)
    # ------------------------------------------------------------------

    def _make_batches(
        self, items: List[Tuple[str, str]]
    ) -> List[List[Tuple[str, str]]]:
        """Pack (id, sequence) items into batches bounded by residue count.

        Items are packed greedily in the given order. A single sequence longer
        than :attr:`max_batch_residues` still forms its own (over-budget) batch
        rather than being dropped; the per-batch forward pass will fall back to
        smaller batches via OOM back-off if needed.

        Args:
            items: List of ``(id, cleaned_sequence)`` where ``cleaned_sequence``
                is space-separated so residue count == number of tokens minus
                any special tokens (counted here as the residue count).

        Returns:
            A list of batches, each a list of ``(id, cleaned_sequence)``.
        """
        batches: List[List[Tuple[str, str]]] = []
        current: List[Tuple[str, str]] = []
        current_residues = 0

        for seq_id, cleaned in items:
            # residue count of a space-separated cleaned sequence
            n_res = len(cleaned.split()) if cleaned else 0
            if current and current_residues + n_res > self.max_batch_residues:
                batches.append(current)
                current = []
                current_residues = 0
            current.append((seq_id, cleaned))
            current_residues += n_res

        if current:
            batches.append(current)
        return batches

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def embed_proteins(
        self, sequences: Mapping[str, str]
    ) -> Dict[str, "Any"]:
        """Return one 1024-d float32 vector per id and update `truncated_ids`."""
        from .embeddings import compute_embeddings

        self.truncated_ids = []
        if not sequences:
            return {}

        # Truncate over-long sequences and record which ids were truncated.
        prepared: List[Tuple[str, str]] = []
        for seq_id, raw in sequences.items():
            seq = raw.upper().strip()
            seq = re.sub(r"\s+", "", seq)
            if len(seq) > self.max_residues:
                seq = seq[: self.max_residues]
                self.truncated_ids.append(seq_id)
            cleaned = self._clean_sequence(seq)
            prepared.append((seq_id, cleaned))

        if self.truncated_ids:
            self.log_warning(
                f"Truncated {len(self.truncated_ids)} sequence(s) to "
                f"{self.max_residues} residues: {self.truncated_ids}"
            )

        local_checkpoint = Path(self.model_path).is_dir()
        return compute_embeddings(
            sequences,
            models=["prott5"],
            modality="protein",
            cache_dir=getattr(self, "cache_dir", self.get_config_value("cache_dir")),
            device=self._device if self._model is not None else self._get_device(),
            checkpoint_override=self.model_path if local_checkpoint else None,
            _prott5_batches=self._make_batches(prepared),
            _prott5_checkpoint=None if local_checkpoint else self.model_path,
            _prott5_loaded=(self._tokenizer, self._model) if self._model is not None else None,
        )


# ── Composition-based implementation ─────────────────────────────────────


class ProtT5UtilsImpl:
    """Composition-based ProtT5Utils.

    Holds ``env: SharedEnvUtils`` instead of inheriting from it. Delegates all
    method calls to an internal :class:`ProtT5Utils` instance.
    """

    def __init__(self, env, **kwargs: Any) -> None:
        self._env = env
        _kwargs: Dict[str, Any] = {
            "config_file": False,
            "token_file": None,
            "kbase_token_file": None,
        }
        _kwargs.update(kwargs)
        self._delegate = ProtT5Utils(**_kwargs)

    @property
    def env(self):
        return self._env

    def __getattr__(self, name: str):
        return getattr(self._delegate, name)
