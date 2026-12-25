"""Holding the embedding model's weights in memory (XIA-131), without PyTorch, which CI does
not install: only what is copied and when. That the vectors stay the same was measured
(docs/DESIGN.md)."""

import sys
from types import SimpleNamespace

import pytest

from permitnav.embedding.bge_m3 import BgeM3Embedder, hold_in_memory

TABLE = "0.model.embeddings.word_embeddings.weight"
LAYER = "0.model.encoder.layer.0.output.dense.weight"
POSITIONS = "0.model.embeddings.position_embeddings.weight"


class Tensor:
    def __init__(self, where: str) -> None:
        self.where = where

    def clone(self) -> "Tensor":
        return Tensor("memory")


class Model:
    def __init__(self, *_, **__) -> None:
        self.weights = {n: SimpleNamespace(data=Tensor("file")) for n in (TABLE, POSITIONS, LAYER)}

    def named_parameters(self):
        return self.weights.items()

    def half(self) -> None:
        pass

    def where(self) -> dict[str, str]:
        return {name: weight.data.where for name, weight in self.weights.items()}


HELD = {TABLE: "file", POSITIONS: "memory", LAYER: "memory"}
MAPPED = dict.fromkeys(HELD, "file")


def test_every_weight_but_the_word_table_gets_its_own_copy() -> None:
    model = Model()
    hold_in_memory(model)
    assert model.where() == HELD


@pytest.mark.parametrize(
    ("device", "resident", "expected"),
    [("cpu", True, HELD), ("cpu", False, MAPPED), ("mps", True, MAPPED)],
)
def test_the_weights_are_held_only_when_asked_and_only_on_the_cpu(
    monkeypatch: pytest.MonkeyPatch, device: str, resident: bool, expected: dict[str, str]
) -> None:
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace())
    library = SimpleNamespace(SentenceTransformer=Model)
    monkeypatch.setitem(sys.modules, "sentence_transformers", library)
    embedder = BgeM3Embedder(device=device, resident=resident)
    assert embedder._model.where() == expected
