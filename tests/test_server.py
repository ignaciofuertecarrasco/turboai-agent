"""The server module imports without OpenFOAM and exposes the documented tools."""
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load():
    spec = importlib.util.spec_from_file_location("turboai_mcp", ROOT / "mcp_server" / "turboai_mcp.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_tools_are_defined():
    mod = _load()
    for name in ("environment_check", "generate_mesh", "run_cfd", "aerothermal_boundary_conditions",
                 "predict_performance", "find_operating_point", "assess_defect", "dataset_status",
                 "validation_summary"):
        assert callable(getattr(mod, name)), name


def test_result_json_parsing():
    mod = _load()
    assert mod._result_json("log line\nRESULT_JSON {\"zeta\": 0.048}\n") == {"zeta": 0.048}
