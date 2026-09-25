"""
Grounding's two timeouts must not re-invert.

Two knobs bound the same retrieval: an inner httpx per-request timeout and an
outer `asyncio.wait_for` cap. Only the OUTER one produces the diagnostic that
names the duration and the likely cause; the inner one raises httpx's
`ReadTimeout`, whose message is empty after the colon.

They were inverted — inner 4.0s, outer 8s — so httpx always fired first and
the outer cap never ran. Raising the outer cap to 8s therefore changed nothing,
and the explanatory branch written to replace a silent log line was
unreachable, so the silence it was meant to fix persisted. Symptoms appeared
repeatedly as:

    router.grounding - WARNING - Knowledge retrieval failed (request will be
    ungrounded): ReadTimeout:

Nothing about that error says "4 seconds", which is why it survived a fix
aimed straight at it. These tests exist so the ordering is asserted rather than
assumed.
"""

import importlib

import pytest

from router import config


class TestTheOrderingInvariant:
    def test_inner_timeout_exceeds_the_outer_cap(self):
        # If this fails, the outer cap is dead code and the good message never
        # prints. See the module docstring.
        assert config.GROUNDING_HTTP_TIMEOUT > config.GROUNDING_RETRIEVE_TIMEOUT

    def test_outer_cap_is_the_documented_eight_seconds(self):
        # The value the cold-embedding-model fix settled on. Pinned so a
        # future change to it is deliberate rather than incidental.
        assert config.GROUNDING_RETRIEVE_TIMEOUT == 8

    def test_inner_timeout_leaves_the_outer_room_to_fire(self):
        # Equal would be as bad as less: the race would be decided by
        # scheduling, so the diagnostic would fire only sometimes.
        assert config.GROUNDING_HTTP_TIMEOUT - config.GROUNDING_RETRIEVE_TIMEOUT >= 1


class TestOverridesCannotInvertThem:
    def _reloaded(self, monkeypatch, **env):
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        return importlib.reload(config)

    def test_raising_the_outer_cap_raises_the_inner_one_too(self, monkeypatch):
        # The inner value is DERIVED, which is the actual fix: an operator who
        # raises the cap gets a raised inner timeout for free, instead of
        # silently keeping a 4s ceiling they never chose.
        reloaded = self._reloaded(monkeypatch, ROUTER_GROUNDING_RETRIEVE_TIMEOUT="20")

        assert reloaded.GROUNDING_RETRIEVE_TIMEOUT == 20
        assert reloaded.GROUNDING_HTTP_TIMEOUT > 20
        importlib.reload(config)

    def test_an_explicit_inner_timeout_is_still_honoured(self, monkeypatch):
        # The escape hatch stays; it is only the DEFAULT that is derived.
        reloaded = self._reloaded(monkeypatch, ROUTER_GROUNDING_HTTP_TIMEOUT="30")

        assert reloaded.GROUNDING_HTTP_TIMEOUT == 30
        importlib.reload(config)

    @pytest.mark.parametrize("bad", ["1", "4.0", "7.9"])
    def test_an_operator_can_still_invert_them_by_hand(self, monkeypatch, bad):
        # Documented honestly rather than prevented: an explicit override is
        # taken at face value, so the guard below is what tells an operator
        # they have done it. This test asserts the RISK is real, not that it
        # is caught — the invariant test above covers the shipped defaults.
        reloaded = self._reloaded(monkeypatch, ROUTER_GROUNDING_HTTP_TIMEOUT=bad)

        assert reloaded.GROUNDING_HTTP_TIMEOUT <= reloaded.GROUNDING_RETRIEVE_TIMEOUT
        importlib.reload(config)
