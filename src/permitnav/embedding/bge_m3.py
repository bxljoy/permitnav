"""BAAI/bge-m3, self-hosted with sentence-transformers (D15).

Install with `uv sync --extra embed`. Uses the Mac GPU (MPS) in half precision when
available, otherwise the CPU. Inputs are capped at `max_tokens` (bge-m3 accepts 8,192, but
long inputs in big batches are what make memory spike; chunks are ~500 tokens).

The library maps the weights from their file: a page is read from disk when it is first used,
and Linux may drop it again whenever it wants the memory. For a command that is no matter.
For the service it made the first question after a start, or after the weights were dropped,
wait for up to 1.2 GB from disk (XIA-131), so it asks for `resident` weights.

Once downloaded, the model is loaded without a word to Hugging Face (XIA-138): a start or a
nightly refresh does not depend on their site, and the model stays the one the stored vectors
were made with.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

log = logging.getLogger(__name__)

# The files that decide the vectors. All of them must be there before the model is loaded
# offline: without modules.json the library does not fail but builds a model that pools
# otherwise, whose vectors do not match the stored ones. Only these: the repository's other
# files change nothing (measured), and a version of the library that does not fetch one of them
# would never be seen to have the model. Should the repository change its files, the model is
# loaded online, as if it had not been downloaded.
MODEL_FILES = (
    "modules.json",
    "config.json",
    "1_Pooling/config.json",
    "tokenizer.json",
    "pytorch_model.bin",
)


def downloaded(model_id: str, folder: str | None = None) -> bool:
    """Whether the model's files are in the cache in `folder` (None: Hugging Face's default
    one). A file still being downloaded is not."""
    from huggingface_hub import (  # pyright: ignore[reportMissingImports]
        try_to_load_from_cache,
    )

    # A path when the file is there; None, or a marker for "the repository has no such file".
    return all(
        isinstance(try_to_load_from_cache(model_id, name, cache_dir=folder), str)
        for name in MODEL_FILES
    )


@contextmanager
def offline() -> Iterator[None]:
    """No request to Hugging Face in here. The same as HF_HUB_OFFLINE=1, which is read once,
    at import, and would hold for the whole process: the reranker could then not be downloaded.
    `local_files_only=True` is not enough: the library still asks for a list of AI agents."""
    from huggingface_hub import constants  # pyright: ignore[reportMissingImports]

    before = constants.HF_HUB_OFFLINE
    constants.HF_HUB_OFFLINE = True
    try:
        yield
    finally:
        constants.HF_HUB_OFFLINE = before


def hold_in_memory(model: Any) -> None:
    """Gives the model its own copy of its weights, read now: without swap (the server has
    none) Linux cannot drop it. The same numbers, so the same vectors.

    The word embeddings stay mapped: a table of 250,000 rows (1 GB) of which a question reads
    a few dozen, so a copy would cost the most memory and save next to nothing."""
    for name, weight in model.named_parameters():
        if not name.endswith("word_embeddings.weight"):
            weight.data = weight.data.clone()


class BgeM3Embedder:
    model_id = "BAAI/bge-m3"
    dims = 1024

    def __init__(
        self,
        device: str | None = None,
        max_tokens: int = 1024,
        batch_size: int = 16,
        resident: bool = False,
    ) -> None:
        """`resident`: hold the weights in memory (`hold_in_memory`): 1.2 GB that cannot be
        given back, for a process that must answer at once at any time. CPU only: a GPU has
        its own copy already."""
        import torch  # pyright: ignore[reportMissingImports]
        from sentence_transformers import SentenceTransformer  # pyright: ignore[reportMissingImports]

        if device is None:
            device = "mps" if torch.backends.mps.is_available() else "cpu"
        self.device = device
        self.batch_size = batch_size
        # Where the library would look by itself. Read here, so that the cache that is checked
        # is the one the model is loaded from.
        folder = os.environ.get("SENTENCE_TRANSFORMERS_HOME")
        self._model: Any = None
        if downloaded(self.model_id, folder):
            try:
                with offline():  # local_files_only too, or it warns that the Hub is away
                    self._model = SentenceTransformer(
                        self.model_id, device=device, cache_folder=folder, local_files_only=True
                    )
            except OSError as error:  # a file that a newer version of the library wants
                log.warning("model not loaded offline (%s); trying online", type(error).__name__)
        if self._model is None:
            self._model = SentenceTransformer(self.model_id, device=device, cache_folder=folder)
        self._model.max_seq_length = max_tokens
        if device == "mps":
            self._model.half()  # about half the memory; no measurable quality loss for retrieval
        if resident and device == "cpu":
            hold_in_memory(self._model)

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        vectors = self._model.encode(
            texts, batch_size=self.batch_size, normalize_embeddings=True, convert_to_numpy=True
        )
        return [v.astype("float32").tolist() for v in vectors]

    def embed_query(self, text: str) -> list[float]:
        return self.embed_documents([text])[0]
