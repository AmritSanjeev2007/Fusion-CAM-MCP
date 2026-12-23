"""Live run_script check: one script faces the test plate and prints the cycle time.

Run: .venv\\Scripts\\python.exe -m pytest -m fusion tests/test_live_script.py -v
Imports test_output/MCP_Test_Plate.step into one scratch document and closes it.
"""

import os
import re
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from src import server  # noqa: E402
from src.bridge_client import BridgeClient  # noqa: E402

pytestmark = pytest.mark.fusion

PLATE_STEP = os.path.join(ROOT, "test_output", "MCP_Test_Plate.step")


def test_job_in_one_script():
    if not os.path.exists(PLATE_STEP):
        pytest.skip(f"export the Inventor test plate to {PLATE_STEP} first")
    c = BridgeClient()
    st = c.call("status", timeout=10)
    c.close()
    if not st["idle"] or st.get("last_crash"):
        pytest.skip("Fusion is not idle, or crashed last time")
    out = server.run_script(f"""
part = import_step({PLATE_STEP!r}, expected_size_mm=[80, 50, 10], expected_volume_mm3=37395)
try:
    cam_create_setup(stock_offset_mm=1, wcs="top-centre")
    cam_add_operation("face", "49d0ef72-1d9e-4d80-aa4c-2fd9384de358")
    cam_generate()
    print("total_s", cam_machining_time()["total_s"])
finally:
    close_scratch(scratch_id=part["scratch_id"])
""")
    assert re.match(r"total_s \d", out) and "[script ok: 6 tool calls" in out, out
