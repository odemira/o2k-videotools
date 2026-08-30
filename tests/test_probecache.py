"""The ffprobe result cache.

Keyed by ``(win_path, size, mtime_ns)``, so a source that changed underneath a project is
a miss rather than a stale hit -- which matters because every offset, cut position and
snapped in-point downstream is derived from what was probed.

It is also allowed to fail.  A corrupt or unwritable cache must degrade to "slower", never
to "the app will not start".
"""

from __future__ import annotations

import os

import pytest

from o2k.probe import probe, probe_many
from o2k.probecache import CacheKey, ProbeCache, cache_dir, key_for

pytestmark = pytest.mark.requires_wsl


@pytest.fixture
def cache(tmp_path):
    store = ProbeCache(path=str(tmp_path / "probe.sqlite"), probe_version=1)
    yield store
    store.close()


def key(path) -> CacheKey:
    from o2k.winexec import WinPath

    wp = WinPath.of(str(path))
    return key_for(wp.win, wp.linux)


# --------------------------------------------------------------------------------------
# hit / miss
# --------------------------------------------------------------------------------------


def test_a_stored_document_comes_back(cache, tmp_path):
    target = tmp_path / "a.MP4"
    target.write_bytes(b"x" * 10)

    cache.put(key(target), {"streams": [], "format": {"duration": "4.004"}})
    cache.flush()

    assert cache.get(key(target)) == {"streams": [], "format": {"duration": "4.004"}}
    assert cache.count() == 1


def test_a_file_that_changed_size_is_a_miss(cache, tmp_path):
    """A stale hit here would carry a duration, a stream layout and a gpmd index that no
    longer describe the file."""
    target = tmp_path / "a.MP4"
    target.write_bytes(b"x" * 10)
    cache.put(key(target), {"marker": "old"})
    cache.flush()

    target.write_bytes(b"x" * 20)

    assert cache.get(key(target)) is None


def test_a_file_that_changed_mtime_is_a_miss(cache, tmp_path):
    target = tmp_path / "a.MP4"
    target.write_bytes(b"x" * 10)
    cache.put(key(target), {"marker": "old"})
    cache.flush()

    stat = target.stat()
    os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))

    assert cache.get(key(target)) is None


def test_an_unknown_file_is_a_miss(cache, tmp_path):
    target = tmp_path / "a.MP4"
    target.write_bytes(b"x")
    assert cache.get(key(target)) is None


def test_invalidate_drops_every_entry_for_one_path(cache, tmp_path):
    target = tmp_path / "a.MP4"
    target.write_bytes(b"x")
    cache.put(key(target), {"marker": "v1"})
    cache.flush()

    cache.invalidate(key(target).win_path)

    assert cache.get(key(target)) is None


def test_clear_empties_the_store(cache, tmp_path):
    for n in range(3):
        target = tmp_path / f"{n}.MP4"
        target.write_bytes(b"x")
        cache.put(key(target), {"n": n})
    cache.flush()
    assert cache.count() == 3

    cache.clear()
    assert cache.count() == 0


def test_a_batch_lookup_is_one_query_not_one_per_file(cache, tmp_path):
    """A warm library scan must cost a couple of sqlite round trips, not 450 launches."""
    keys = []
    for n in range(20):
        target = tmp_path / f"{n:03d}.MP4"
        target.write_bytes(b"x" * n)
        keys.append(key(target))
        cache.put(keys[-1], {"n": n})
    cache.flush()

    found = cache.get_many(keys)
    assert len(found) == 20
    assert found[keys[7]] == {"n": 7}


# --------------------------------------------------------------------------------------
# versioning and degradation
# --------------------------------------------------------------------------------------


def test_a_different_probe_version_does_not_see_the_old_entries(tmp_path):
    """Bumping the probe command line must partition the store, not return documents
    that were captured with different flags."""
    path = str(tmp_path / "probe.sqlite")
    target = tmp_path / "a.MP4"
    target.write_bytes(b"x")

    with ProbeCache(path=path, probe_version=1) as one:
        one.put(key(target), {"marker": "v1"})
        one.flush()

    with ProbeCache(path=path, probe_version=2) as two:
        assert two.get(key(target)) is None

    with ProbeCache(path=path, probe_version=1) as one_again:
        assert one_again.get(key(target)) == {"marker": "v1"}


def test_a_corrupt_store_degrades_to_slower_never_to_broken(tmp_path):
    """The cache is an optimisation.  Losing it must not stop the app."""
    path = tmp_path / "probe.sqlite"
    path.write_bytes(b"this is not a database, not even slightly")

    store = ProbeCache(path=str(path), probe_version=1)
    target = tmp_path / "a.MP4"
    target.write_bytes(b"x")

    assert store.get(key(target)) is None  # no exception
    store.put(key(target), {"marker": "v1"})
    store.flush()
    store.close()


def test_the_cache_can_be_disabled_by_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("O2K_NO_PROBE_CACHE", "1")
    store = ProbeCache(path=str(tmp_path / "probe.sqlite"), probe_version=1)
    target = tmp_path / "a.MP4"
    target.write_bytes(b"x")

    assert not store.enabled
    store.put(key(target), {"marker": "v1"})
    assert store.get(key(target)) is None


def test_the_cache_directory_follows_the_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("O2K_CACHE_DIR", str(tmp_path / "elsewhere"))
    assert cache_dir() == str(tmp_path / "elsewhere")


def test_the_json_backend_is_selected_by_suffix(tmp_path):
    with ProbeCache(path=str(tmp_path / "probe.json"), probe_version=1) as store:
        assert store.backend == "json"
        target = tmp_path / "a.MP4"
        target.write_bytes(b"x")
        store.put(key(target), {"marker": "json"})
        store.flush()
        assert store.get(key(target)) == {"marker": "json"}


# --------------------------------------------------------------------------------------
# against the real prober
# --------------------------------------------------------------------------------------


def test_probing_twice_uses_the_cache_the_second_time(media, tmp_path):
    """Measured cost is ~0.25 s per file; a warm 400-file scan must not pay it again."""
    store = ProbeCache(path=str(tmp_path / "probe.sqlite"), probe_version=1)
    try:
        cold = probe(media.chapters[0], cache=store)
        store.flush()
        misses_after_cold = store.stats.misses

        warm = probe(media.chapters[0], cache=store)

        assert store.stats.misses == misses_after_cold, "re-probed a file it had cached"
        assert store.stats.hits >= 1
        assert warm.stream_layout == cold.stream_layout
        assert warm.gpmd_index == cold.gpmd_index
        assert warm.copy_signature() == cold.copy_signature()
    finally:
        store.close()


def test_a_cached_probe_is_bypassed_on_request(media, tmp_path):
    store = ProbeCache(path=str(tmp_path / "probe.sqlite"), probe_version=1)
    try:
        probe(media.chapters[0], cache=store)
        store.flush()
        hits = store.stats.hits

        probe(media.chapters[0], cache=store, use_cache=False)

        assert store.stats.hits == hits
    finally:
        store.close()


def test_probe_many_returns_results_in_input_order(media, tmp_path):
    store = ProbeCache(path=str(tmp_path / "probe.sqlite"), probe_version=1)
    try:
        order = [media.chapters[2], media.chapters[0], media.chapters[1]]
        infos = probe_many(order, cache=store)
        assert [i.path.name for i in infos] == [p.name for p in order]
    finally:
        store.close()


def test_probing_a_file_that_vanished_reports_the_path(tmp_path):
    from o2k.probe import ProbeError

    with pytest.raises(ProbeError) as exc:
        probe(str(tmp_path / "gone.MP4"), use_cache=False)
    assert "gone.MP4" in str(exc.value)
