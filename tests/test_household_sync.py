"""The household sync between sibling Kibble entries (Feeder and Founty) that runs in each
entry's start-up task: the cat roster is merged both ways, and a peer is told to relearn only
when its models were really built without the new entry's training gallery. Before 0.30.14 every
restart bumped both stores' training generations, so both devices relearned (about 45 s of model
building each) after every Home Assistant restart."""

from __future__ import annotations

import asyncio
import importlib.util
import pathlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from kibble.store import KibbleStore

# `conftest.py` stubs the `kibble` package without running `__init__.py`; load it directly, as
# `test_platform_isolation.py` does.
_spec = importlib.util.spec_from_file_location(
    "kibble.__init__",
    pathlib.Path(__file__).parent.parent / "custom_components" / "kibble" / "__init__.py",
    submodule_search_locations=[],
)
_kibble_init = importlib.util.module_from_spec(_spec)
_kibble_init.__package__ = "kibble"
_spec.loader.exec_module(_kibble_init)
_async_sync_household_cats = _kibble_init._async_sync_household_cats


async def _store(tmp_path: pathlib.Path, entry_id: str, peers: list[KibbleStore]) -> KibbleStore:
    hass = SimpleNamespace(
        loop=asyncio.get_running_loop(),
        config=SimpleNamespace(path=lambda *parts: str(tmp_path.joinpath(*parts))),
    )
    store = KibbleStore(hass, entry_id)
    store.set_peer_stores_provider(lambda: list(peers))
    await store.async_setup()
    return store


def _coordinator(store: KibbleStore, title: str) -> SimpleNamespace:
    return SimpleNamespace(
        store=store,
        learning=object(),
        entry=SimpleNamespace(title=title),
        async_refresh_identity_snapshot=AsyncMock(),
    )


def _add_training(store: KibbleStore) -> None:
    store._sync.conn.execute(
        "INSERT INTO training(uid, cat, source, created) VALUES ('t1', 'Kitty', 'upload', 0)"
    )
    store._sync.conn.commit()


async def _gen(store: KibbleStore) -> int:
    return (await store.async_learning_state())["gen"]


@pytest.fixture
async def household(tmp_path: pathlib.Path):
    """A feeder store and a fountain store that see each other as peers once both are open."""
    stores: list[KibbleStore] = []
    feeder = await _store(tmp_path, "feeder", stores)
    stores.append(feeder)
    yield feeder, stores, tmp_path
    for store in stores:
        await store.async_close()


async def test_the_roster_is_merged_both_ways_and_a_description_never_overwritten(household) -> None:
    feeder, stores, tmp_path = household
    fountain = await _store(tmp_path, "fountain", stores)
    stores.append(fountain)
    await feeder._async_own_add_cat("Kitty")
    await feeder.async_set_cat_description("Kitty", "brown mackerel tabby")
    await fountain._async_own_add_cat("Pancake")
    await fountain.async_set_cat_description("Pancake", "orange")
    await fountain._async_own_add_cat("Kitty")
    await fountain.async_set_cat_description("Kitty", "a different description")

    await _async_sync_household_cats(SimpleNamespace(title="Founty"), fountain, [_coordinator(feeder, "Cat Feeder")])

    assert dict(await feeder.async_cat_roster()) == {"Kitty": "brown mackerel tabby", "Pancake": "orange"}
    assert dict(await fountain.async_cat_roster()) == {"Pancake": "orange", "Kitty": "a different description"}


async def test_an_ordinary_restart_relearns_nothing(household) -> None:
    """Both stores open before either builds a model: each build pools the other, so neither
    generation moves and no learning pass is owed."""
    feeder, stores, tmp_path = household
    fountain = await _store(tmp_path, "fountain", stores)
    stores.append(fountain)
    _add_training(feeder)
    _add_training(fountain)
    before = (await _gen(feeder), await _gen(fountain))

    await _async_sync_household_cats(SimpleNamespace(title="Cat Feeder"), feeder, [_coordinator(fountain, "Founty")])
    await _async_sync_household_cats(SimpleNamespace(title="Founty"), fountain, [_coordinator(feeder, "Cat Feeder")])

    assert (await _gen(feeder), await _gen(fountain)) == before


async def test_a_peer_that_built_its_models_without_this_store_relearns(household) -> None:
    feeder, stores, tmp_path = household
    await feeder.async_all_training_features()  # the feeder's model, built while alone
    fountain = await _store(tmp_path, "fountain", stores)
    stores.append(fountain)
    _add_training(fountain)
    feeder_gen, fountain_gen = await _gen(feeder), await _gen(fountain)

    await _async_sync_household_cats(SimpleNamespace(title="Founty"), fountain, [_coordinator(feeder, "Cat Feeder")])

    assert await _gen(feeder) == feeder_gen + 1
    assert await _gen(fountain) == fountain_gen  # its own models are built after this, pooled


async def test_a_new_store_with_no_training_rows_makes_no_peer_relearn(household) -> None:
    feeder, stores, tmp_path = household
    await feeder.async_all_training_features()
    fountain = await _store(tmp_path, "fountain", stores)
    stores.append(fountain)
    feeder_gen = await _gen(feeder)

    await _async_sync_household_cats(SimpleNamespace(title="Founty"), fountain, [_coordinator(feeder, "Cat Feeder")])

    assert await _gen(feeder) == feeder_gen


async def test_a_store_that_opens_during_a_peers_read_counts_as_left_out(household) -> None:
    """The read decides its peers before it starts, so a store opening while it runs is not in
    that model, and `models_lack` must say so."""
    feeder, stores, tmp_path = household
    read = asyncio.create_task(feeder.async_all_training_features())
    await asyncio.sleep(0)  # the read has picked its peers
    fountain = await _store(tmp_path, "fountain", stores)
    stores.append(fountain)
    await read

    assert feeder.models_lack("fountain")
    await feeder.async_all_training_features()  # the next build includes it
    assert not feeder.models_lack("fountain")


async def test_a_peer_unloaded_since_is_skipped_and_no_longer_pooled(household, caplog) -> None:
    feeder, stores, tmp_path = household
    fountain = await _store(tmp_path, "fountain", stores)
    stores.append(fountain)
    await fountain.async_close()

    await _async_sync_household_cats(SimpleNamespace(title="Cat Feeder"), feeder, [_coordinator(fountain, "Founty")])

    assert not fountain.is_open
    assert "could not sync" not in caplog.text
    await feeder.async_all_training_features()
    assert feeder.models_lack("fountain")  # read without it: it was closed
