"""Shared pytest configuration.

Two pieces of safety net, both opt-out-able via environment variables:

1. **Network kill-switch** -- ``GPTR_BLOCK_NETWORK=1`` makes any non-loopback
   socket connection raise. CI turns this on so the "offline" suite is proven
   offline rather than assumed: a test that quietly reaches a real search or
   LLM endpoint is both flaky and billable, and we would rather it fail loudly
   on the pull request than pass slowly and charge someone.

2. **Stub isolation** -- many tests exercise a single source file in isolation.
   Some of them therefore install stand-in modules (``bs4``, ``requests``,
   ``backend.*`` …) in ``sys.modules`` while the file is imported or while the
   test runs. Those stubs used to leak into every later test in the same
   process, so a file that passed on its own failed in the full run (or vice
   versa) depending on collection order. ``_snapshot``/``_restore`` track the
   watched slice of ``sys.modules`` around each collection and each test, and
   roll back **only the fakes** afterwards: a hand-built ``types.ModuleType``
   has no ``__file__``, so it is recognisably not a real import, whereas real
   modules are left cached and therefore keep their identity across test files.
   The stubs remain referenced by the test module that built them, so they keep
   working exactly as before -- they just stop escaping.
"""
import os
import socket
import sys
from contextlib import contextmanager

import pytest

# --------------------------------------------------------------------------- #
# Network kill-switch
# --------------------------------------------------------------------------- #

_ALLOWED_HOSTS = {"127.0.0.1", "::1", "localhost", ""}


class NetworkBlocked(RuntimeError):
    """Raised when a test attempts a non-loopback connection."""


def pytest_configure(config):
    if os.environ.get("GPTR_BLOCK_NETWORK") != "1":
        return

    real_connect = socket.socket.connect

    def guarded_connect(self, address, *args, **kwargs):
        host = address[0] if isinstance(address, tuple) else address
        if host in _ALLOWED_HOSTS:
            return real_connect(self, address, *args, **kwargs)
        raise NetworkBlocked(
            f"outbound connection to {address!r} blocked by GPTR_BLOCK_NETWORK. "
            "Mock the client, or run this script from tests/manual/ instead."
        )

    socket.socket.connect = guarded_connect


# --------------------------------------------------------------------------- #
# Stub isolation
# --------------------------------------------------------------------------- #

# Only these roots are tracked. Everything else (pytest's own plugins, stdlib,
# project helpers …) is left alone, which keeps the blast radius small.
_WATCHED_ROOTS = (
    "backend",
    "evals",
    "requests",
    "bs4",
    "arxiv",
    "fastapi",
)


def _watched(name: str) -> bool:
    return name.split(".", 1)[0] in _WATCHED_ROOTS


def _snapshot() -> dict:
    return {name: mod for name, mod in sys.modules.items() if _watched(name)}


def _is_fake(module) -> bool:
    """Hand-built test stubs carry no ``__file__``; real imports always do."""
    return getattr(module, "__file__", None) is None


def _restore(snapshot: dict) -> None:
    # 1. Undo replacements: a stub may sit on a name that already existed.
    for name, module in snapshot.items():
        if sys.modules.get(name) is not module:
            sys.modules[name] = module

    # 2. Drop the fakes added in this window, plus anything that was imported
    #    *through* a fake package path (it resolved to the stub tree).
    added = [name for name in sys.modules if _watched(name) and name not in snapshot]
    fake_roots = [name for name in added if _is_fake(sys.modules[name])]
    for name in added:
        if name in fake_roots or any(name.startswith(root + ".") for root in fake_roots):
            del sys.modules[name]


@contextmanager
def isolated_modules():
    """Roll back test stubs in ``sys.modules`` on exit.

    Use directly when a test has to import a stubbed module while the test
    runs::

        from tests.conftest import isolated_modules

        def test_something():
            with isolated_modules():
                mod = load_my_module()
                ...
    """
    snapshot = _snapshot()
    try:
        yield
    finally:
        _restore(snapshot)


@pytest.hookimpl(hookwrapper=True)
def pytest_make_collect_report(collector):
    """Import a test module with its import-time stubs rolled back afterwards."""
    snapshot = _snapshot()
    try:
        yield
    finally:
        _restore(snapshot)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item, nextitem):
    """Roll back stubs installed from inside a test body."""
    snapshot = _snapshot()
    try:
        yield
    finally:
        _restore(snapshot)