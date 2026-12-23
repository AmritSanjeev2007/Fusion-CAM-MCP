"""Add-in start/stop without Fusion: two copies of FusionMCP in one Fusion."""

import importlib.util
import os
import sys
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_bridge import ROOT, free_port  # noqa: E402  (also stubs adsk)

MAIN = os.path.join(ROOT, "addin", "FusionMCP", "FusionMCP.py")


class FakeEvent:
    def __init__(self):
        self.handlers = []

    def add(self, h):
        self.handlers.append(h)

    def remove(self, h):
        self.handlers.remove(h)


class FakeApp:
    """Custom events are shared by ID across add-ins, as in Fusion."""
    version = "test"

    def __init__(self):
        self.events = {}
        self.logged = []

    def log(self, line):
        self.logged.append(line)

    def registerCustomEvent(self, eid):
        if eid in self.events:
            return None
        self.events[eid] = FakeEvent()
        return self.events[eid]

    def unregisterCustomEvent(self, eid):
        return self.events.pop(eid, None) is not None

    def fireCustomEvent(self, eid, info):
        for h in self.events[eid].handlers if eid in self.events else []:
            h.notify(types.SimpleNamespace(additionalInfo=info))
        return False                    # seen on Fusion 2707.1.38


@pytest.fixture
def two_copies(tmp_path, monkeypatch):
    app = FakeApp()
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setenv("FUSION_MCP_PORT", str(free_port()))
    core = sys.modules["adsk.core"]
    monkeypatch.setattr(sys.modules["adsk"], "core", core, raising=False)
    monkeypatch.setattr(core, "Application", type("A", (), {"get": staticmethod(lambda: app)}), raising=False)
    monkeypatch.setattr(core, "CustomEventHandler", object, raising=False)
    mods = []
    for name in ("FusionMCP.copy_a", "FusionMCP.copy_b"):
        spec = importlib.util.spec_from_file_location(name, MAIN)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        mods.append(m)
    yield app, *mods
    for m in mods:
        m.stop(None)


def test_second_copy_does_not_break_the_first(two_copies):
    app, a, b = two_copies
    a.run(None)
    assert a._server and app.events[a.EVENT_ID].handlers
    b.run(None)
    assert b._server is None and any("Another copy of FusionMCP" in line for line in app.logged)
    assert app.events[a.EVENT_ID].handlers            # the first copy can still reach the main thread
    b.stop(None)
    assert app.events[a.EVENT_ID].handlers


def test_request_runs_even_if_fire_returns_false(two_copies, monkeypatch):
    _, a, _ = two_copies
    a.run(None)
    monkeypatch.setattr(a, "_handle", lambda req: req["op"])
    assert a._queue.submit({"id": "1", "op": "ping"}, 1)["result"] == "ping"
