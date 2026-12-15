"""Semantic cache tests (SPEC sections 8.5, 9).

The safety tests here are not optional extras. SPEC 8.5:

    "There must be a test in tests/ that demonstrates a wrong-answer case at a
     deliberately loose threshold."

That test is `test_loose_threshold_serves_a_wrong_answer`. It is the honest
counterweight to any hit-rate figure this project reports -- the risk is
executable, not just described in prose.

Tests that need Redis skip cleanly when it is unavailable, so the suite still
runs on a machine without it. A skipped safety test is visible; a silently
absent one is not.
"""

import asyncio
import os

import pytest

# NOTE: the opt-in happens inside the redis_cache fixture, NOT at import.
# pytest imports every test module before running any test, so touching the
# environment here re-enabled the cache for test_api.py too -- which then got
# 200s where it expected 502s, because a cache hit answered before the
# deliberately-failing provider was ever called.

from app import cache
from app import config as config_module
from app.classifier import embedding


# ---------------------------------------------------------------------------
# The inversion guard -- pure functions, no Redis needed
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("a,b", [
    # Argument order reversed, identical vocabulary. THE case that proves
    # similarity alone is insufficient: these score 0.9903.
    ("Convert 32 Fahrenheit to Celsius.", "Convert 32 Celsius to Fahrenheit."),
    # Antonym swaps
    ("How do I encrypt a file?", "How do I decrypt a file?"),
    ("How do I start a Docker container?", "How do I stop a Docker container?"),
    ("Show me how to enable logging.", "Show me how to disable logging."),
    ("How do I install Docker?", "How do I uninstall Docker?"),
])
def test_guard_catches_inversions(a, b):
    assert cache.is_inverted(a, b), f"guard missed an inversion: {a!r} vs {b!r}"


@pytest.mark.parametrize("a,b", [
    # Legitimate rephrasings. These MUST still be cacheable -- the guard is
    # worthless if it blocks the hits the cache exists to produce.
    ("What is the capital of Japan?", "Whats the capital city of japan"),
    ("How do I reverse a string in Python?", "In Python, how can I reverse a string?"),
    ("Why is the sky blue?", "What makes the sky appear blue?"),
    ("What causes rain?", "Why does it rain?"),
])
def test_guard_allows_rephrasings(a, b):
    assert not cache.is_inverted(a, b), f"guard false-positived: {a!r} vs {b!r}"


def test_guard_order_check_requires_identical_vocabulary():
    """The narrowing that removed two false positives.

    An inversion keeps the words and swaps their order. A rephrasing changes
    the words too. Without this restriction the order check fired on ordinary
    rewording.
    """
    # exact positional exchange -> inversion
    assert cache.is_inverted("copy files from server to laptop",
                             "copy files from laptop to server")
    # a word merely migrating -> rephrasing, not an inversion
    assert not cache.is_inverted("How do I reverse a string in Python?",
                                 "In Python, how can I reverse a string?")


# ---------------------------------------------------------------------------
# Redis-backed tests
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def cfg():
    return config_module.load()


@pytest.fixture(scope="module")
def loop():
    """One event loop for the module.

    A redis.asyncio client binds to the loop it was created on. `asyncio.run()`
    creates and closes a NEW loop every call, so the second use of the same
    client raises "Event loop is closed" -- which is exactly what happened
    first time round. One loop, created once, used throughout.
    """
    new_loop = asyncio.new_event_loop()
    yield new_loop
    new_loop.close()


@pytest.fixture(scope="module")
def redis_cache(cfg, loop):
    """Connect once, or skip the whole module.

    conftest.py sets MODELMUX_CACHE_DISABLED for the whole suite. This module
    is about the cache, so it lifts that for the duration of its own tests and
    restores it afterwards -- scoped to the fixture, never at import time.
    """
    previous = os.environ.pop("MODELMUX_CACHE_DISABLED", None)
    embedding.init()
    loop.run_until_complete(cache.init(cfg))
    if not cache.available():
        if previous is not None:
            os.environ["MODELMUX_CACHE_DISABLED"] = previous
        pytest.skip("Redis unavailable -- start it with "
                    "`wsl -e sudo service redis-server start`")
    yield cache

    loop.run_until_complete(cache.clear())
    # close() rather than just flipping _available: the client is bound to THIS
    # module's loop, and leaving it in the global made a later test module's
    # lifespan shutdown try to close it from a different loop.
    loop.run_until_complete(cache.close())
    if previous is not None:
        os.environ["MODELMUX_CACHE_DISABLED"] = previous


def test_store_then_exact_lookup_hits(redis_cache, loop):
    loop.run_until_complete(cache.clear())

    async def run():
        await cache.store("What is the capital of Japan?", "Tokyo.",
                          "small", "m", 3)
        return await cache.lookup("What is the capital of Japan?")

    hit, ms = loop.run_until_complete(run())
    assert hit is not None
    assert hit.response == "Tokyo."
    assert hit.similarity > 0.99


def test_unrelated_prompt_misses(redis_cache, loop):
    loop.run_until_complete(cache.clear())

    async def run():
        await cache.store("What is the capital of Japan?", "Tokyo.",
                          "small", "m", 3)
        return await cache.lookup("Explain quantum entanglement in detail.")

    hit, _ = loop.run_until_complete(run())
    assert hit is None


def test_lookup_is_within_budget(redis_cache, loop):
    """SPEC section 2: cache lookup must stay under 30ms.

    Median of several samples, not one. A single draw from a noisy
    distribution is not a latency measurement -- this test failed at 40.8ms on
    a busy machine while the steady-state figure is ~11ms even at 10,000
    entries (DECISIONS.md D17). Same fix as the classification budget tests.
    """
    import statistics

    loop.run_until_complete(cache.clear())

    async def run():
        for i in range(50):
            await cache.store(f"Question number {i} about topic {i}.",
                              f"Answer {i}", "small", "m", 3)

        await cache.lookup("warm the model and the mirror")

        samples = []
        for _ in range(7):
            _, ms = await cache.lookup("Question number 7 about topic 7.")
            samples.append(ms)
        return statistics.median(samples), samples

    median, samples = loop.run_until_complete(run())
    assert median < 30, (
        f"median lookup {median:.1f}ms, budget 30ms; samples="
        f"{[round(s, 1) for s in samples]}"
    )


def test_eviction_keeps_the_cache_bounded(redis_cache, loop, cfg):
    """Past max_entries, the oldest entries are dropped (FIFO)."""
    loop.run_until_complete(cache.clear())
    original = cfg.cache["max_entries"]
    cfg.cache["max_entries"] = 5
    try:
        async def run():
            for i in range(9):
                await cache.store(f"Distinct question {i}?", f"Answer {i}",
                                  "small", "m", 3)
            return await cache.size()

        assert loop.run_until_complete(run()) == 5
    finally:
        cfg.cache["max_entries"] = original


# ---------------------------------------------------------------------------
# THE SAFETY TEST -- required by SPEC section 8.5
# ---------------------------------------------------------------------------

def test_loose_threshold_serves_a_wrong_answer(redis_cache, loop, cfg):
    """DEMONSTRATES THE RISK. Required by SPEC section 8.5.

    This test does not check that our code is correct. It proves that a
    carelessly-set threshold serves a **factually wrong answer to a real
    question**, with no indication anything was substituted.

    "What is the tallest mountain in Africa?" (Kilimanjaro) and
    "What is the tallest mountain in Asia?" (Everest) score ~0.80 similarity.
    Set the threshold below that and the second question is answered with the
    first one's answer.

    The inversion guard does NOT save us here: these prompts are not
    inversions, they are entity substitutions. Only the threshold stands
    between a user and a wrong answer -- which is precisely why the threshold
    was chosen by measurement rather than taste (DECISIONS.md D16).
    """
    loop.run_until_complete(cache.clear())
    original = cfg.cache["similarity_threshold"]
    cfg.cache["similarity_threshold"] = 0.75      # deliberately reckless
    try:
        async def run():
            await cache.store("What is the tallest mountain in Africa?",
                              "Mount Kilimanjaro.", "small", "m", 4)
            return await cache.lookup("What is the tallest mountain in Asia?")

        hit, _ = loop.run_until_complete(run())

        assert hit is not None, "expected the loose threshold to produce a hit"
        assert hit.response == "Mount Kilimanjaro."
        # The correct answer is Everest. The cache just served Kilimanjaro,
        # confidently, to a question about Asia.
        assert "Everest" not in hit.response
    finally:
        cfg.cache["similarity_threshold"] = original


def test_shipped_threshold_blocks_that_same_wrong_answer(redis_cache, loop, cfg):
    """The other half of the story: at the configured 0.88 it is a miss."""
    loop.run_until_complete(cache.clear())

    async def run():
        await cache.store("What is the tallest mountain in Africa?",
                          "Mount Kilimanjaro.", "small", "m", 4)
        return await cache.lookup("What is the tallest mountain in Asia?")

    hit, _ = loop.run_until_complete(run())
    assert hit is None, "the shipped threshold must not serve this"


def test_inversion_survives_a_high_similarity_score(redis_cache, loop, cfg):
    """The case no threshold can catch.

    These two score 0.9903 -- higher than most legitimate rephrasings -- and
    have opposite answers. Only the lexical guard blocks it. Without the guard
    this is a wrong answer at ANY threshold.
    """
    loop.run_until_complete(cache.clear())

    async def run():
        await cache.store("Convert 32 Fahrenheit to Celsius.", "0 degrees C.",
                          "small", "m", 4)
        return await cache.lookup("Convert 32 Celsius to Fahrenheit.")

    hit, _ = loop.run_until_complete(run())
    assert hit is None, (
        "the inversion guard failed -- a 0.99-similarity inversion got through"
    )


def test_user_scope_isolates_cached_answers(redis_cache, loop):
    """A prompt cached for user_a must never be served to user_b or global."""
    loop.run_until_complete(cache.clear())

    async def run():
        await cache.store(
            "What is my account balance?",
            "Account A balance is $100.",
            "small",
            "m",
            7,
            user_scope="user_a",
        )
        miss_b, _ = await cache.lookup(
            "What is my account balance?", user_scope="user_b"
        )
        miss_global, _ = await cache.lookup("What is my account balance?")
        hit_a, _ = await cache.lookup(
            "What is my account balance?", user_scope="user_a"
        )
        return miss_b, miss_global, hit_a

    miss_b, miss_global, hit_a = loop.run_until_complete(run())
    assert miss_b is None
    assert miss_global is None
    assert hit_a is not None
    assert hit_a.response == "Account A balance is $100."
    assert hit_a.user_scope == "user_a"


def test_same_prompt_stored_separately_per_scope(redis_cache, loop):
    """Identical prompts under different scopes keep independent answers."""
    loop.run_until_complete(cache.clear())

    async def run():
        await cache.store("Who is logged in?", "Alice", "small", "m", 1, user_scope="alice")
        await cache.store("Who is logged in?", "Bob", "small", "m", 1, user_scope="bob")
        hit_a, _ = await cache.lookup("Who is logged in?", user_scope="alice")
        hit_b, _ = await cache.lookup("Who is logged in?", user_scope="bob")
        total = await cache.size()
        return hit_a, hit_b, total

    hit_a, hit_b, total = loop.run_until_complete(run())
    assert total == 2
    assert hit_a is not None and hit_a.response == "Alice"
    assert hit_b is not None and hit_b.response == "Bob"


def test_cache_reconnects_after_dropped_connection(redis_cache, cfg, loop, monkeypatch):
    """If an idle Redis socket (e.g. WSL localhost tunnel) drops mid-session,
    store() and lookup() reconnect and complete instead of silently dropping."""
    loop.run_until_complete(cache.clear())
    reconnected = []
    real_reconnect = cache._reconnect

    async def spy_reconnect():
        reconnected.append(True)
        return await real_reconnect()

    class BrokenRedis:
        def pipeline(self):
            raise ConnectionError("simulated WSL localhost drop")

    monkeypatch.setattr(cache, "_reconnect", spy_reconnect)
    monkeypatch.setattr(cache, "_redis", BrokenRedis())

    async def run():
        await cache.store("Capital of France?", "Paris.", "small", "m", 2)
        return await cache.lookup("Capital of France?")

    hit, _ = loop.run_until_complete(run())
    assert reconnected == [True]
    assert hit is not None
    assert hit.response == "Paris."
    loop.run_until_complete(cache.clear())


# ---------------------------------------------------------------------------
# END TO END -- required by SPEC section 9
# ---------------------------------------------------------------------------

def test_cache_hit_calls_no_provider(redis_cache, cfg, loop, monkeypatch):
    """SPEC section 9: "Cache hit returns without calling any provider --
    assert the mock was not invoked."

    Every other test in this module calls cache.lookup() directly, which proves
    the cache works but NOT that the endpoint actually short-circuits before
    reaching a provider. That is the claim the whole savings figure rests on,
    so it needs asserting through the real request path.
    """
    import os
    import time

    monkeypatch.setenv("MODELMUX_MOCK_PROVIDERS", "1")
    os.environ.pop("MODELMUX_CACHE_DISABLED", None)

    from fastapi.testclient import TestClient

    from app.main import app

    loop.run_until_complete(cache.clear())

    try:
        with TestClient(app) as client:
            # MODELMUX_MOCK_PROVIDERS builds a SEPARATE mock per provider name, so
            # picking one arbitrarily counts calls on an adapter the router may
            # never choose. Summing across all of them counts "did ANY provider get
            # called", which is the actual question.
            mocks = list(client.app.state.providers.values())
            for m in mocks:
                m.text = "Tokyo."
            total_calls = lambda: sum(m.calls for m in mocks)

            prompt = "What is the capital of Japan?"

            first = client.post("/v1/chat", json={"prompt": prompt}).json()
            assert first["routing"]["cache_hit"] is False
            calls_after_miss = total_calls()
            assert calls_after_miss >= 1, "a miss must call a provider"

            # The store is a BackgroundTask, so it lands just after the response.
            time.sleep(0.5)

            second = client.post("/v1/chat", json={"prompt": prompt}).json()

            assert second["routing"]["cache_hit"] is True
            assert second["response"] == "Tokyo."
            # THE ASSERTION THAT MATTERS: no additional provider call.
            assert total_calls() == calls_after_miss, (
                f"a cache hit called a provider: "
                f"{calls_after_miss} -> {total_calls()}"
            )
            assert second["routing"]["cost_usd"] == 0.0
            assert second["routing"]["attempts"] == 0
    finally:
        # TestClient lifespan shutdown closed cache; reconnect on module loop.
        loop.run_until_complete(cache.init(cfg))
        loop.run_until_complete(cache.clear())


def test_end_to_end_user_scope_and_vector_reuse(redis_cache, cfg, loop, monkeypatch):
    """POST /v1/chat isolates cache by scope & runs MiniLM once per short prompt."""
    import os
    import time

    from app.classifier import embedding

    monkeypatch.setenv("MODELMUX_MOCK_PROVIDERS", "1")
    os.environ.pop("MODELMUX_CACHE_DISABLED", None)

    from fastapi.testclient import TestClient

    from app.main import app

    loop.run_until_complete(cache.clear())

    encode_calls = []
    real_encode_clipped = embedding._encode_clipped

    def spy_encode_clipped(text: str):
        encode_calls.append(text)
        return real_encode_clipped(text)

    monkeypatch.setattr(embedding, "_encode_clipped", spy_encode_clipped)

    try:
        with TestClient(app) as client:
            for m in client.app.state.providers.values():
                m.text = "Tenant-1 secret answer."

            prompt = "What is the capital of Japan?"
            first = client.post(
                "/v1/chat", json={"prompt": prompt, "user_scope": "tenant_1"}
            ).json()
            assert first["routing"]["cache_hit"] is False
            assert first["routing"]["user_scope"] == "tenant_1"
            assert len(encode_calls) == 1, (
                f"expected 1 MiniLM pass for classify+lookup+store, got {len(encode_calls)}"
            )

            time.sleep(0.5)

            # Different user_scope must miss (does not receive tenant_1 answer).
            other = client.post(
                "/v1/chat", json={"prompt": prompt, "user_scope": "tenant_2"}
            ).json()
            assert other["routing"]["cache_hit"] is False
            assert other["routing"]["user_scope"] == "tenant_2"

            # Matching X-User-Scope header must hit tenant_1 entry.
            again = client.post(
                "/v1/chat", json={"prompt": prompt}, headers={"X-User-Scope": "tenant_1"}
            ).json()
            assert again["routing"]["cache_hit"] is True
            assert again["routing"]["user_scope"] == "tenant_1"
            assert again["response"] == "Tenant-1 secret answer."
    finally:
        loop.run_until_complete(cache.init(cfg))
        loop.run_until_complete(cache.clear())
