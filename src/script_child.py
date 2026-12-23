"""Child process of run_script: runs one user script with the MCP tools as plain functions.

Started by src/script_runner.py as `python script_child.py <script.py> <events.jsonl> <max_chars>`. It reports
through the events file (one JSON object per line) so that the parent still knows what happened,
including which call was in flight, if it has to kill this process:
  {"t": "out", "s": text}                         printed output (up to max_chars in total)
  {"t": "call", "n": 3, "tool": ..., "args": ..., "line": 7}
  {"t": "done", "n": 3, "s": seconds, "warnings": [...]}
  {"t": "end", "ok": bool, "error": str, "line": int | None, "dropped": chars}

A tool function returns the parsed JSON result and raises ToolError when the tool reports an error,
or reports a result that a person calling tools one at a time would stop to read (`problem`).
"""

import io
import json
import os
import re
import sys
import threading
import time
import traceback

SCRIPT = "<script>"


class ToolError(RuntimeError):
    """A tool call failed. `tool` and `kind` say which and why; `result` is the parsed result when the
    tool did answer but the answer means the job is not right (e.g. parameter_errors)."""

    def __init__(self, tool: str, message: str, kind: str = "error", result=None):
        super().__init__(f"{tool}: {message}")
        self.tool, self.kind, self.result = tool, kind, result


def problem(tool: str, r) -> str | None:
    """Why a returned result should stop the script, or None."""
    if not isinstance(r, dict):
        return None
    if r.get("parameter_errors"):
        return f"parameters not applied: {json.dumps(r['parameter_errors'], ensure_ascii=False)}"
    if tool == "import_step" and r.get("check") and not r["check"].get("ok"):
        return f"imported part does not match the expected size/volume: {json.dumps(r['check'])}"
    if tool == "cam_generate":
        if r.get("timed_out"):
            return r.get("hint") or "generation still running"
        if not r.get("all_valid"):
            bad = [o for o in r.get("operations", []) if not (o.get("toolpath_valid") and o.get("check_ok", True))]
            return f"not every toolpath is valid: {json.dumps(bad or r, ensure_ascii=False)}"
    if tool == "gcode_check" and not r.get("ok"):
        errors = [p for p in r.get("problems", []) if p.get("severity") == "error"]
        return f"G-code problems, do not run the program: {json.dumps(errors[:10], ensure_ascii=False)}"
    return None


def warnings_in(r) -> list[str]:
    """Warnings the script might not print itself."""
    if not isinstance(r, dict):
        return []
    out = [r["warning"]] if r.get("warning") else []
    chk = r.get("check")
    if isinstance(chk, dict):
        out += chk.get("warnings") or []
    out += [f"{p.get('code')}: {p.get('message')}" for p in r.get("problems") or []
            if isinstance(p, dict) and p.get("severity") == "warning"]
    return [str(w) for w in out]


def parse(tool: str, text: str):
    """Tools answer with JSON; anything else is an error message."""
    body = text
    if tool == "status" and text.startswith("WARNING:"):       # last_crash; also in the JSON itself
        body = text.partition("\n")[2]
    try:
        return json.loads(body)
    except ValueError:
        m = re.match(r"ERROR \((\w+)\)", text)
        raise ToolError(tool, text, m.group(1) if m else "error") from None


class Caller:
    """Wraps tools: logs each call, parses the result, raises on failure. After a timeout or a lost
    connection the state of Fusion is unknown, so every later call is refused, even if the script
    caught the error (a retried import_step would make a second document)."""

    def __init__(self, emit):
        self.emit = emit
        self.n = 0
        self.dead = None
        self.lock = threading.Lock()            # the CAM tools act on "the active document"

    def wrap(self, name: str, fn, raw: bool = False):
        def tool(*args, **kwargs):
            with self.lock:
                return self._call(name, fn, raw, args, kwargs)
        tool.__name__, tool.__doc__ = name, fn.__doc__
        return tool

    def _call(self, name, fn, raw, args, kwargs):
        if self.dead:
            raise ToolError(name, f"not run, because an earlier call left Fusion in an unknown state ({self.dead})",
                            "skipped")
        self.n += 1
        n, t0 = self.n, time.monotonic()
        shown = ", ".join([repr(a) for a in args] + [f"{k}={v!r}" for k, v in kwargs.items()])
        self.emit({"t": "call", "n": n, "tool": name, "args": shown[:200], "line": _frame_line(sys._getframe())})
        try:
            text = fn(*args, **kwargs)
            r = text if raw else parse(name, text)
        except Exception as e:
            kind = getattr(e, "kind", None)
            if kind in ("timeout", "not_running"):
                self.dead = f"{name}: {kind}"
            if kind and not isinstance(e, ToolError):          # BridgeError from execute_python
                raise ToolError(name, str(e), kind) from None
            raise
        self.emit({"t": "done", "n": n, "s": round(time.monotonic() - t0, 2), "warnings": warnings_in(r),
                   "scratch": r.get("scratch_id") if name == "import_step" else None})
        why = problem(name, r)
        if why:
            raise ToolError(name, why, "result", r)
        return r


def _frame_line(f) -> int | None:
    while f is not None:
        if f.f_code.co_filename == SCRIPT:
            return f.f_lineno
        f = f.f_back
    return None


class Output(io.TextIOBase):
    """sys.stdout/stderr of the script: goes to the events file, capped."""

    def __init__(self, emit, limit: int):
        self.emit, self.left, self.dropped = emit, limit, 0

    def writable(self):
        return True

    def write(self, s: str) -> int:
        keep = s[:self.left]
        if keep:
            self.left -= len(keep)
            self.emit({"t": "out", "s": keep})
        self.dropped += len(s) - len(keep)
        return len(s)


def load_tools(emit) -> dict:
    import asyncio

    from pydantic import validate_call

    from src import server
    caller = Caller(emit)
    ns = {}
    for t in asyncio.run(server.mcp.list_tools()):
        if t.name not in ("run_script", "execute_python"):
            # validate_call: the same argument checks and conversions as a call through MCP
            ns[t.name] = caller.wrap(t.name, validate_call(getattr(server, t.name)))

    def execute_python(code: str, timeout_s: float = 60) -> str:
        """Returns the printed text (not JSON), so errors come from the bridge, not from the text."""
        return server._client.call("exec", {"code": code}, timeout=timeout_s)
    ns["execute_python"] = caller.wrap("execute_python", validate_call(execute_python), raw=True)
    return ns


def run(source: str, tools: dict) -> tuple[bool, str, int | None]:
    """Execute the script. Returns (ok, error text, script line)."""
    ns = {"__name__": "__main__", "ToolError": ToolError, "json": json, **tools}
    try:
        exec(compile(source, SCRIPT, "exec"), ns)
    except SystemExit as e:
        if e.code in (None, 0):
            return True, "", None
        return False, f"script exited with {e.code!r}", None
    except SyntaxError as e:
        return False, f"SyntaxError: {e.msg}", e.lineno
    except BaseException as e:
        lines = [f.lineno for f in traceback.extract_tb(e.__traceback__) if f.filename == SCRIPT]
        return False, f"{type(e).__name__}: {e}", lines[-1] if lines else None
    return True, "", None


def _exit_with_parent(pipe: int):
    """The server holds the other end: EOF means it is gone, so stop driving Fusion."""
    while os.read(pipe, 1024):
        pass
    os._exit(3)


def main():
    script, events, limit = sys.argv[1], sys.argv[2], int(sys.argv[3])
    sys.path[0] = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))      # repo root, not src/
    # Move the pipe off fd 0: on Windows a program started from here (camsim) would inherit it as stdin
    # and could hang while the thread below is blocked reading it.
    pipe = os.dup(0)
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.close(null)
    threading.Thread(target=_exit_with_parent, args=(pipe,), daemon=True).start()
    with open(script, encoding="utf-8") as f:
        source = f.read()
    log = open(events, "a", encoding="utf-8", buffering=1)
    lock = threading.Lock()

    def emit(ev: dict):
        with lock:
            log.write(json.dumps(ev) + "\n")

    tools = load_tools(emit)
    out = Output(emit, limit)
    sys.stdin, sys.stdout, sys.stderr = io.StringIO(), out, out
    ok, error, line = run(source, tools)
    emit({"t": "end", "ok": ok, "error": error, "line": line, "dropped": out.dropped})
    log.close()
    os._exit(0)                                 # do not wait for threads the script left behind


if __name__ == "__main__":
    main()
