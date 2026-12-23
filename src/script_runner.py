"""run_script, parent side: start the script in its own process, wait, and write the report.

A separate process because the server's stdout is the MCP connection (a stray print would corrupt
it), and because a process can be stopped at the timeout while a thread cannot. It talks to the
add-in over its own socket connection; the server waits meanwhile, so calls never interleave.
"""

import json
import os
import subprocess
import sys
import tempfile

CHILD = os.path.join(os.path.dirname(os.path.abspath(__file__)), "script_child.py")
ERROR_CHARS = 4000


def run_script(code: str, timeout_s: float = 900, max_output_chars: int = 20000, child: str = CHILD) -> str:
    if timeout_s <= 0:
        raise ValueError("timeout_s must be > 0")
    # ignore_cleanup_errors: Windows can hold a killed child's files open for a moment
    with tempfile.TemporaryDirectory(prefix="fusion_script_", ignore_cleanup_errors=True) as d:
        script, events, raw = (os.path.join(d, n) for n in ("script.py", "events.jsonl", "raw.txt"))
        with open(script, "w", encoding="utf-8") as f:
            f.write(code)
        with open(raw, "wb") as rawf:
            proc = subprocess.Popen([sys.executable, child, script, events, str(max(0, max_output_chars))],
                                    stdin=subprocess.PIPE, stdout=rawf, stderr=subprocess.STDOUT)
            timed_out = False
            try:
                proc.wait(timeout_s)
            except subprocess.TimeoutExpired:
                timed_out = True
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                proc.stdin.close()
        with open(raw, encoding="utf-8", errors="replace") as f:
            raw_text = f.read(ERROR_CHARS)
        return report(_read_events(events), timeout_s if timed_out else None, raw_text)


def _read_events(path: str) -> list[dict]:
    evs = []
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    evs.append(json.loads(line))
                except ValueError:              # last line cut off by a kill
                    pass
    return evs


def report(events: list[dict], timed_out_after: float | None = None, raw: str = "") -> str:
    """The script's own output, then one status line; on failure also what already ran in Fusion."""
    out = "".join(e["s"] for e in events if e["t"] == "out").rstrip("\n")
    calls = {e["n"]: e for e in events if e["t"] == "call"}
    done = {e["n"]: e for e in events if e["t"] == "done"}
    end = next((e for e in events if e["t"] == "end"), None)
    lines = [out] if out else []
    if end and end["dropped"]:
        lines.append(f"[output cut: {end['dropped']} more characters; print less or raise max_output_chars]")

    ok = bool(end and end["ok"])
    if ok:
        if not out:
            lines.append("(the script printed nothing; print() what you want returned)")
        lines.append(f"[script ok: {len(calls)} tool calls, {sum(e['s'] for e in done.values()):.1f} s in tools]")
    else:
        if timed_out_after is not None:
            msg = f"stopped after timeout_s={timed_out_after:g}"
        elif end:
            msg = end["error"]
            if len(msg) > ERROR_CHARS:
                msg = msg[:ERROR_CHARS] + " ..."
        else:
            msg = f"the script process died without reporting. {raw}".strip()
        where = f" at line {end['line']}" if end and end["line"] else ""
        lines.append(f"SCRIPT FAILED{where}: {msg}")
        open_calls = [c for n, c in calls.items() if n not in done]
        if not end and open_calls:
            c = open_calls[-1]
            lines.append(f"In progress: call {c['n']}, {c['tool']}({c['args']}) at line {c['line']}. It may still "
                         "finish in Fusion: call status and cam_status before retrying.")
        if calls:
            lines.append("Calls made (nothing is rolled back; continue from here instead of rerunning it all):")
            for n, c in calls.items():
                state = f"returned, {done[n]['s']:g} s" if n in done else "no result"
                lines.append(f"  {n}. line {c['line']}: {c['tool']}({c['args']}) -> {state}")
    for n, e in done.items():
        lines += [f"[warning from call {n}, {calls[n]['tool']}: {w}]" for w in e["warnings"]]
    ids = [e["scratch"] for e in done.values() if e.get("scratch")]
    if ids and (not ok or not any(calls[n]["tool"] == "close_scratch" for n in done)):
        lines.append(f"[scratch documents this script imported: {', '.join(ids)}; close_scratch when finished]")
    return "\n".join(lines)
