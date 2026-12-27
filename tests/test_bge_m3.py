"""Loading the embedding model, without PyTorch and the library, which CI does not install:
which weights are held in memory and when (XIA-131), and when the model is loaded without a
request to Hugging Face (XIA-138). That the vectors stay the same was measured
(docs/DESIGN.md)."""

import sys
from types import SimpleNamespace

import pytest

from permitnav.embedding.bge_m3 import MODEL_FILES, BgeM3Embedder, hold_in_memory, offline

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


class Hub:
    """huggingface_hub, as far as it is used here. `cached`: the model's files on disk, in
    the cache in `folder` (None: the default one)."""

    def __init__(self, cached: tuple[str, ...]) -> None:
        self.cached = cached
        self.folder: str | None = None
        self.constants = SimpleNamespace(HF_HUB_OFFLINE=False)
        self.not_upstream: tuple[str, ...] = ()  # known not to be in the repository
        self._no_such_file = object()  # the library's marker for those, which is not None

    def try_to_load_from_cache(
        self, _model: str, name: str, cache_dir: str | None = None
    ) -> str | object | None:
        if name in self.cached and cache_dir == self.folder:
            return f"/models/{name}"
        return self._no_such_file if name in self.not_upstream else None


@pytest.fixture
def libraries(monkeypatch: pytest.MonkeyPatch):
    def install(cached: tuple[str, ...] = MODEL_FILES, model: type = Model) -> Hub:
        hub = Hub(cached)
        monkeypatch.delenv("SENTENCE_TRANSFORMERS_HOME", raising=False)
        monkeypatch.setitem(sys.modules, "torch", SimpleNamespace())
        monkeypatch.setitem(
            sys.modules, "sentence_transformers", SimpleNamespace(SentenceTransformer=model)
        )
        monkeypatch.setitem(sys.modules, "huggingface_hub", hub)
        return hub

    return install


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
    libraries, device: str, resident: bool, expected: dict[str, str]
) -> None:
    libraries()
    embedder = BgeM3Embedder(device=device, resident=resident)
    assert embedder._model.where() == expected


@pytest.mark.parametrize(
    ("cached", "expected"),
    [
        (MODEL_FILES, True),
        ((), False),  # a new server: the model is downloaded
        *[(tuple(f for f in MODEL_FILES if f != gone), False) for gone in MODEL_FILES],
    ],
)
def test_the_model_is_loaded_offline_only_when_all_of_it_is_here(
    libraries, cached: tuple[str, ...], expected: bool
) -> None:
    seen: list[bool] = []

    class Watched(Model):
        def __init__(self, *_, **__) -> None:
            super().__init__()
            seen.append(hub.constants.HF_HUB_OFFLINE)

    hub = libraries(cached, Watched)
    BgeM3Embedder(device="cpu")
    assert seen == [expected]
    assert hub.constants.HF_HUB_OFFLINE is False  # another model can still be downloaded


@pytest.mark.parametrize(
    ("configured", "model_is_in", "offline_load"),
    [
        ("/own", "/own", True),
        ("/own", None, False),  # complete in the default cache, which is not the one used
        (None, "/own", False),
        (None, None, True),
    ],
)
def test_the_cache_that_is_checked_is_the_one_the_model_is_loaded_from(
    libraries, monkeypatch, configured: str | None, model_is_in: str | None, offline_load: bool
) -> None:
    seen: list[tuple[str | None, bool]] = []

    class Watched(Model):
        def __init__(self, *_, cache_folder=None, local_files_only=False, **__) -> None:
            super().__init__()
            seen.append((cache_folder, local_files_only))

    libraries(MODEL_FILES, Watched).folder = model_is_in
    if configured:
        monkeypatch.setenv("SENTENCE_TRANSFORMERS_HOME", configured)
    BgeM3Embedder(device="cpu")
    assert seen == [(configured, offline_load)]


def test_a_file_that_is_missing_after_all_is_fetched(libraries, caplog) -> None:
    """A newer version of the library may read a file that the older one did not fetch."""
    seen: list[bool] = []

    class Newer(Model):
        def __init__(self, *_, local_files_only: bool = False, **__) -> None:
            super().__init__()
            assert local_files_only is hub.constants.HF_HUB_OFFLINE
            seen.append(local_files_only)
            if local_files_only:
                raise OSError("no such file")

    hub = libraries(MODEL_FILES, Newer)
    embedder = BgeM3Embedder(device="cpu")
    assert seen == [True, False] and isinstance(embedder._model, Newer)
    assert "trying online" in caplog.text


def test_a_file_the_repository_no_longer_has_is_not_a_file_that_is_here(libraries) -> None:
    from permitnav.embedding.bge_m3 import downloaded

    hub = libraries(MODEL_FILES[:-1])
    hub.not_upstream = MODEL_FILES[-1:]
    assert not downloaded(BgeM3Embedder.model_id)


@pytest.mark.parametrize("before", [False, True])
def test_a_failed_load_leaves_the_offline_setting_as_it_was(libraries, before: bool) -> None:
    hub = libraries()
    hub.constants.HF_HUB_OFFLINE = before
    with pytest.raises(OSError), offline():
        assert hub.constants.HF_HUB_OFFLINE is True
        raise OSError("damaged file")
    assert hub.constants.HF_HUB_OFFLINE is before
