"""BAAI/bge-m3, self-hosted with sentence-transformers (D15).

Install with `uv sync --extra embed`. Uses the Mac GPU (MPS) in half precision when
available, otherwise the CPU. Inputs are capped at `max_tokens` (bge-m3 accepts 8,192, but
long inputs in big batches are what make memory spike; chunks are ~500 tokens).

The library maps the weights from their file: a page is read from disk when it is first used,
and Linux may drop it again whenever it wants the memory. For a command that is no matter.
For the service it made the first question after a start, or after the weights were dropped,
wait for up to 1.2 GB from disk (XIA-131), so it asks for `resident` weights.
"""

from __future__ import annotations

from typing import Any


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
        self._model: Any = SentenceTransformer(self.model_id, device=device)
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
