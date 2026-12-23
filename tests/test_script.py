"""run_script without Fusion: the real tool, child process and bridge against a fake add-in."""

import asyncio
import json
import os
import subprocess
import sys
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_bridge import TOKEN, FakeFusion, free_port  # noqa: E402  (also stubs adsk)
from FusionMCP.bridge import protocol, tcp_server  # noqa: E402
from src import script_runner, server  # noqa: E402


class Cam:
    """Answers the ops a small job needs, in the shapes the add-in returns."""

    def __init__(self):
        self.calls = []

    def __call__(self, req):
        op, a = req["op"], req["args"]
        self.calls.append((op, a))
        if op == "import_step":
            if a["path"] == "slow":
                time.sleep(3)
            return {"document": "Untitled", "scratch_id": "abc123",
                    "check": {"ok": a["path"] != "wrong", "warnings": ["axes differ"] if a["path"] == "yup" else []}}
        if op == "cam_add_operation":
            r = {"operation": a["strategy"], "tool": {"number": 1}}
            if "typo" in a.get("params", {}):
                r["parameter_errors"] = {"typo": "no such parameter"}
            return r
        if op == "cam_generate_start":
            return {"job": "j1"}
        if op == "cam_generate_poll":
            return {"completed": True, "all_valid": True, "operations": []}
        if op == "cam_machining_time":
            return {"total_s": 151.2}
        if op == "exec":
            return "ERROR is only what the user's code printed"
        if op == "close_scratch":
            return {"closed": ["Untitled"]}
        raise ValueError(f"Refusing to run {op}: not a scratch document")

    def ops(self):
        return [c[0] for c in self.calls]


@pytest.fixture
def cam(tmp_path, monkeypatch):
    handler = Cam()
    fake = FakeFusion(handler)
    port = free_port()
    srv = tcp_server.start(fake.q.submit, TOKEN, port=port, log=lambda m: None)
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setenv("FUSION_MCP_PORT", str(port))
    with open(protocol.token_path(), "w", encoding="ascii") as f:
        f.write(TOKEN)
    yield handler
    tcp_server.stop(srv)
    fake.close()


def test_job_returns_only_what_is_printed(cam):
    out = server.run_script("""
part = import_step("plate.step", expected_size_mm=[80, 50, 10])
for s in ("face", "contour2d"):
    cam_add_operation(s, tool_id="t")
assert cam_generate()["all_valid"]
print("ø", cam_machining_time()["total_s"])
close_scratch(scratch_id=part["scratch_id"])
""")
    lines = out.splitlines()
    assert lines[0] == "ø 151.2"
    assert len(lines) == 2 and lines[1].startswith("[script ok: 6 tool calls")
    assert cam.ops() == ["import_step", "cam_add_operation", "cam_add_operation", "cam_generate_start",
                         "cam_generate_poll", "cam_machining_time", "close_scratch"]


def test_stops_at_first_failure_and_says_what_ran(cam):
    out = server.run_script('import_step("plate.step")\nprint("imported")\ncam_create_setup()\ncam_generate()\n')
    assert cam.ops() == ["import_step", "cam_create_setup"]
    assert out.startswith("imported\nSCRIPT FAILED at line 3: ToolError: cam_create_setup: ERROR (exception)")
    assert "not a scratch document" in out
    assert "1. line 1: import_step('plate.step') -> returned" in out
    assert "2. line 3: cam_create_setup() -> no result" in out
    assert "scratch documents this script imported: abc123" in out


@pytest.mark.parametrize("code, message", [
    ('cam_add_operation("face", "t", params={"typo": 1})', "parameters not applied"),
    ('import_step("wrong")', "does not match the expected size"),
])
def test_bad_results_stop_the_script(cam, code, message):
    out = server.run_script(code + "\nprint('went on')")
    assert "SCRIPT FAILED at line 1" in out and message in out and "went on" not in out


def test_script_can_catch_a_failure(cam):
    out = server.run_script("""
try:
    cam_add_operation("face", "t", params={"typo": 1})
except ToolError as e:
    print(e.kind, e.result["parameter_errors"]["typo"])
print(cam_machining_time()["total_s"])
""")
    assert out.startswith("result no such parameter\n151.2\n[script ok")


def test_no_calls_after_a_timeout_even_if_caught(cam):
    out = server.run_script("""
for _ in range(3):
    try:
        import_step("slow", timeout_s=0.3)
    except ToolError as e:
        print(e.kind)
""")
    assert out.startswith("timeout\nskipped\nskipped\n")
    assert cam.ops() == ["import_step"]


def test_script_timeout_names_the_call_in_progress(cam):
    t0 = time.monotonic()
    # long enough for the child to import mcp, shorter than the 30 s sleep
    out = server.run_script("import time\nprint('start')\nimport_step('x')\ntime.sleep(30)", timeout_s=6)
    assert time.monotonic() - t0 < 15
    assert out.startswith("start\nSCRIPT FAILED: stopped after timeout_s=6")
    assert "import_step('x') -> returned" in out and "In progress" not in out


def test_report_names_a_call_cut_off_by_the_timeout():
    out = script_runner.report([{"t": "call", "n": 1, "tool": "import_step", "args": "'x'", "line": 4}], 5)
    assert "In progress: call 1, import_step('x') at line 4. It may still finish" in out


def test_warnings_are_reported_unprinted(cam):
    assert "[warning from call 1, import_step: axes differ]" in server.run_script('import_step("yup")')


def test_execute_python_text_is_not_mistaken_for_an_error(cam):
    assert server.run_script('print(execute_python("x"))').startswith("ERROR is only what")


def test_arguments_are_checked_like_mcp_calls(cam):
    out = server.run_script('gcode_check(paths="one.nc")')
    assert "SCRIPT FAILED at line 1: ValidationError" in out


def test_output_is_capped(cam):
    out = server.run_script("print('x' * 500)", max_output_chars=100)
    assert out.startswith("x" * 100 + "\n[output cut: 401 more characters")


@pytest.mark.parametrize("code, message", [
    ("x = 1\ny = (", "SCRIPT FAILED at line 2: SyntaxError"),
    ("x = 1\n1 / 0", "SCRIPT FAILED at line 2: ZeroDivisionError"),
    ("import sys; sys.exit('no')", "SCRIPT FAILED: script exited with 'no'"),
    ("import os; os._exit(5)", "died without reporting"),
    ("import sys; sys.exit()", "printed nothing"),
])
def test_script_errors(cam, code, message):
    assert message in server.run_script(code)


def test_every_tool_is_available_except_itself(cam):
    names = sorted(t.name for t in asyncio.run(server.mcp.list_tools()) if t.name != "run_script")
    out = server.run_script(f"print([n for n in {names!r} if n not in globals()], 'run_script' in globals())")
    assert out.startswith("[] False\n")


def test_child_exits_when_the_server_goes_away(tmp_path):
    script, events = tmp_path / "s.py", tmp_path / "e.jsonl"
    script.write_text("import time\nprint('up')\ntime.sleep(60)")
    p = subprocess.Popen([sys.executable, script_runner.CHILD, str(script), str(events), "100"],
                         stdin=subprocess.PIPE)
    deadline = time.monotonic() + 20
    while not (events.exists() and events.read_text()) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert json.loads(events.read_text().splitlines()[0])["s"] == "up"
    p.stdin.close()
    assert p.wait(10) == 3
