"""MCP server exposing the cascade design pipeline as tools for an LLM agent.

The Model Context Protocol (MCP) is an open standard that lets an AI assistant call external
tools. With this server registered, an agent can check the environment, mesh the blade, run a
CFD case, query the surrogates and solve the inverse problem by itself, and chain those steps.

Transport: stdio. On Windows the server runs in the Windows Python environment and forwards the
heavy work to WSL (OpenFOAM and the ML stack live there) through scripts/ofenv.sh; on Linux it
calls scripts/ofenv.sh directly.

Registration in an MCP client (example .mcp.json in the repository root)::

    {"mcpServers": {"turboai": {"command": "python", "args": ["mcp_server/turboai_mcp.py"]}}}

Requires the ``mcp`` Python package (2.x).
"""
from __future__ import annotations

import json
import os
import platform
import subprocess
from pathlib import Path, PureWindowsPath

from mcp.server.mcpserver import MCPServer

ROOT = Path(__file__).resolve().parents[1]
# the TurboAI core repository (CFD set-up, environment wrapper, results); by default next to this one
CORE = Path(os.environ.get("TURBOAI_CORE", ROOT.parent / "TurboAI")).resolve()
DISTRO = os.environ.get("TURBOAI_WSL_DISTRO", "Ubuntu-24.04")
CHORD = 0.067647          # LS-89 true chord [m] (turboai.config.CHORD; this server does not import turboai)
ON_WINDOWS = platform.system() == "Windows"


def _linux_path(p: Path) -> str:
    """Path of a repository file as seen from WSL (C:\\a\\b -> /mnt/c/a/b) or unchanged on Linux."""
    if not ON_WINDOWS:
        return str(p)
    w = PureWindowsPath(p)
    return f"/mnt/{w.drive[0].lower()}/" + "/".join(w.parts[1:])


OFENV = _linux_path(CORE / "scripts" / "ofenv.sh")

mcp = MCPServer(
    name="turboai",
    title="LS-89 turbine cascade: CFD and surrogate models",
    instructions=(
        "Tools to simulate and design the VKI LS-89 high-pressure turbine vane (2D cascade). "
        "Use predict_performance for instant surrogate answers (milliseconds) and run_cfd for "
        "OpenFOAM simulations (minutes). Surrogate envelope: P0 1.2-1.8 bar, T0 380-460 K, exit "
        "isentropic Mach 0.70-1.05, inlet flow angle -10 to +10 deg. Outside it, use CFD. "
        "Use assess_defect to estimate how much a local bump or dent on the blade surface raises the loss."
    ),
)


def _run(args: list[str], timeout: int = 3600) -> str:
    """Run a command with OpenFOAM and the Python environment loaded; return stdout + stderr."""
    cmd = (["wsl", "-d", DISTRO, "--exec", "bash", OFENV, *args] if ON_WINDOWS else ["bash", OFENV, *args])
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, encoding="utf-8", errors="replace")
    out = (p.stdout or "") + (p.stderr or "")
    # WSL prints harmless warnings when it cannot map some Windows PATH entries
    return "\n".join(line for line in out.splitlines() if "Failed to translate" not in line)


def _result_json(out: str) -> dict:
    for line in reversed(out.splitlines()):
        if line.startswith("RESULT_JSON "):
            return json.loads(line[len("RESULT_JSON "):])
    raise RuntimeError("tool failed:\n" + out[-3000:])


@mcp.tool()
def environment_check() -> str:
    """Report the OpenFOAM version, the Python stack (torch, gmsh, PhysicsNeMo) and the CPU resources."""
    return _run(["bash", _linux_path(CORE / "scripts" / "check_env.sh")], timeout=300)


@mcp.tool()
def generate_mesh(preset: str = "coarse") -> str:
    """Generate the LS-89 periodic cascade mesh with gmsh (y+ ~ 1 boundary layer).

    preset: 'coarse' (~41k cells, used for the data sets) or 'fine' (~105k cells, validation).
    Returns the cell count, the mesh file and a PNG preview path."""
    if preset not in ("coarse", "fine"):
        raise ValueError("preset must be 'coarse' or 'fine'")
    png = CORE / "results" / f"mesh_{preset}.png"
    code = ("from turboai.cfd.validation import mesh_file; from turboai.mesh.plot_mesh import plot; "
            f"m = mesh_file('{preset}'); plot(m, '{_linux_path(png)}'); "
            "import meshio; n = sum(len(c.data) for c in meshio.read(m).cells if c.dim == 3); "
            "print('RESULT_JSON', __import__('json').dumps({'cells': n, 'msh': str(m)}))")
    res = _result_json(_run(["python", "-c", code], timeout=900))
    res["preview_png"] = str(png)
    return json.dumps(res)


@mcp.tool()
def run_cfd(P0: float, T0: float, M2is: float, alpha_in_deg: float = 0.0, nproc: int = 6,
            mesh: str = "coarse", name: str | None = None) -> str:
    """Run an OpenFOAM RANS simulation (rhoSimpleFoam, k-omega SST) of the LS-89 cascade.

    P0 inlet total pressure [Pa], T0 inlet total temperature [K], M2is exit isentropic Mach number
    (sets the outlet static pressure), alpha_in_deg inlet flow angle. Takes 1-5 minutes. Returns loss
    coefficient, exit angle, mass flow, Zweifel coefficient and the paths of the result files."""
    args = ["python", "-m", "turboai.cfd.run_point", "--P0", str(P0), "--T0", str(T0), "--M2is", str(M2is),
            "--alpha", str(alpha_in_deg), "--np", str(nproc), "--mesh", mesh]
    if name:
        args += ["--name", name]
    res = _result_json(_run(args, timeout=3600))
    res["mis_png"] = str(CORE / "results" / "points" / Path(res["published"]).name / "mis.png")
    return json.dumps(res, indent=1)


@mcp.tool()
def aerothermal_boundary_conditions(P0: float = 10e5, T0: float = 1600.0, M2is: float = 0.9,
                                    wall_T: float = 1100.0, name: str = "agent") -> str:
    """Hot-gas boundary conditions for a thermal (FEA) analysis of the vane, from two CFD runs.

    Runs an adiabatic and an isothermal (wall_T [K]) simulation with the viscous work in the energy
    equation and returns, along the blade surface, the adiabatic wall temperature T_aw and the heat
    transfer coefficient h (q = h (T_aw - T_wall)), plus checks against theory (recovery factor,
    Froessling stagnation-point correlation). Takes about 15 minutes. The table is written to
    results/aerothermal/<name>/htc.csv, the input format of the vane FEA project."""
    out = _run(["python", "-m", "turboai.cfd.heat_transfer", "run", "--name", name, "--P0", str(P0),
                "--T0", str(T0), "--M2is", str(M2is), "--Tw", str(wall_T), "--workers", "2"], timeout=7200)
    start = out.find("{")
    if start < 0:
        raise RuntimeError("aero-thermal run failed:\n" + out[-3000:])
    summary = json.loads(out[start:])
    summary["table"] = str(CORE / "results" / "aerothermal" / name / "htc.csv")
    summary["figure"] = str(CORE / "results" / "aerothermal" / name / "htc.png")
    return json.dumps(summary, indent=1)


@mcp.tool()
def predict_performance(P0: float, T0: float, M2is: float, alpha_in_deg: float = 0.0) -> str:
    """Surrogate prediction in milliseconds: loss coefficient, exit angle, mass flow and Zweifel
    coefficient, each with a standard deviation, plus the blade isentropic Mach distribution."""
    return json.dumps(_result_json(_run(["python", "-m", "turboai_surrogates.predict", "--P0", str(P0), "--T0", str(T0),
                                         "--M2is", str(M2is), "--alpha", str(alpha_in_deg)], timeout=300)))


@mcp.tool()
def find_operating_point(target_zeta: float | None = None, target_alpha2_deg: float | None = None,
                         target_mdot_per_m: float | None = None, target_zweifel: float | None = None,
                         P0: float | None = None, T0: float | None = None, M2is: float | None = None) -> str:
    """Inverse problem on the surrogate: operating point that meets the given targets (any subset of
    loss coefficient, exit angle [deg], mass flow [kg/s/m], Zweifel). P0, T0 or M2is can be fixed.
    Check the answer afterwards with run_cfd."""
    args = ["python", "-m", "turboai_surrogates.predict", "--inverse"]
    for flag, v in (("--target-zeta", target_zeta), ("--target-alpha2", target_alpha2_deg),
                    ("--target-mdot", target_mdot_per_m), ("--target-zweifel", target_zweifel),
                    ("--P0", P0), ("--T0", T0), ("--M2is", M2is)):
        if v is not None:
            args += [flag, str(v)]
    return json.dumps(_result_json(_run(args, timeout=600)), indent=1)


@mcp.tool()
def assess_defect(side: str, position: float, height_mm: float, width: float = 0.05, M2is: float = 0.9,
                  alpha_in_deg: float = 0.0) -> str:
    """Loss change caused by a local defect on the LS-89 vane, in milliseconds, without CFD.

    side: 'suction' or 'pressure'. position: normalised surface coordinate from the leading edge (0)
    to the trailing edge (1). height_mm: bump height (> 0, e.g. a deposit) or dent depth (< 0, e.g.
    erosion or foreign-object damage) in millimetres. width: Gaussian width in normalised arc length
    (0.05 is about 4 mm). Uses the hybrid model (parametric surrogate of the intact blade + surface
    graph network for the defect); returns the intact and damaged loss coefficients with a 2-sigma
    ensemble spread. Trained for heights up to about 0.7 mm and exit Mach numbers 0.70-1.05; verify
    important answers with CFD.
    """
    sides = {"suction": "lower", "pressure": "upper"}
    if side not in sides:
        return json.dumps({"error": "side must be 'suction' or 'pressure'"})
    amp = height_mm * 1e-3 / CHORD
    bump = f"{sides[side]},{position},{width},{amp}"
    return json.dumps(_result_json(_run(["python", "-m", "turboai_damage.deviation_model", "predict",
                                         "--bump", bump, "--M2is", str(M2is), "--alpha", str(alpha_in_deg)],
                                        timeout=300)), indent=1)


@mcp.tool()
def dataset_status(name: str = "bc_v1") -> str:
    """Progress of a CFD campaign: planned, finished and failed cases."""
    code = ("import json, sys; from turboai.config import RUNS; d = RUNS / 'datasets' / sys.argv[1]; "
            "n = len(json.loads((d / 'plan.json').read_text())); "
            "ok = len(list(d.glob('cases/*/results/scalars.json'))); bad = len(list(d.glob('cases/*/FAILED'))); "
            "print(f'planned={n} finished={ok} failed={bad}')")
    return _run(["python", "-c", code, name], timeout=120)


@mcp.tool()
def validation_summary() -> str:
    """CFD results for the VKI LS-89 experiments (MUR43, MUR47) on the coarse and fine meshes."""
    d = CORE / "results" / "validation"
    keep = ("zeta", "alpha2_deg", "mdot_per_m", "zweifel", "M2is_actual", "iteration")
    out = {f.stem: json.loads(f.read_text()) for f in sorted(d.glob("*_scalars.json"))}
    return json.dumps({k: {q: v[q] for q in keep if q in v} for k, v in out.items()}, indent=1)


if __name__ == "__main__":
    mcp.run("stdio")
