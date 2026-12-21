"""Tests de la integración con OrcaSlicer 2.5 (orca.py + slicer.slice_and_insert),
usando tests/fake_orca.py, que carga los perfiles como la CLI real."""
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import trimesh

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import orca  # noqa: E402
import slicer as sl  # noqa: E402

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="el orca-slicer falso es un script POSIX")

MACHINE = "Artillery Sidewinder X4 Pro 0.4 nozzle - Copiar"
PROCESS = "0.20mm Standard @Artillery X4Pro 0.4 nozzle - BUENO"
FILAMENT = "Artillery PETG - 240-85-50%"


def _write(p: Path, d: dict) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(d), encoding="utf-8")
    return p


@pytest.fixture
def orca_env(tmp_path, monkeypatch):
    """Instalación de OrcaSlicer 2.5 falsa con los perfiles del usuario (como en su PC)."""
    system = tmp_path / "opc"  # contenido de Artillery.opc
    _write(system / "machine" / "Artillery Sidewinder X4 Pro 0.4 nozzle.json",
           {"name": "Artillery Sidewinder X4 Pro 0.4 nozzle", "from": "system", "type": "machine"})
    _write(system / "process" / "0.20mm Standard @Artillery X4Pro 0.4 nozzle.json",
           {"name": "0.20mm Standard @Artillery X4Pro 0.4 nozzle", "from": "system", "type": "process",
            "layer_height": "0.2", "initial_layer_print_height": "0.2",
            "compatible_printers": ["Artillery Sidewinder X4 Pro 0.4 nozzle"]})
    _write(system / "filament" / "Artillery PETG.json",
           {"name": "Artillery PETG", "from": "system", "type": "filament"})

    home = tmp_path / "home"
    ddir = home / ".config" / "OrcaSlicer"
    user = ddir / "user" / "123456"
    presets = {
        "machine": _write(user / "machine" / f"{MACHINE}.json",
                          {"name": MACHINE, "from": "User", "inherits": "Artillery Sidewinder X4 Pro 0.4 nozzle"}),
        "process": _write(user / "process" / f"{PROCESS}.json",
                          {"name": PROCESS, "from": "User", "inherits": "0.20mm Standard @Artillery X4Pro 0.4 nozzle",
                           "wall_loops": "3"}),
        "filament": _write(user / "filament" / f"{FILAMENT}.json",
                           {"name": FILAMENT, "from": "User", "inherits": "Artillery PETG"}),
    }
    exe = tmp_path / "orca" / "orca-slicer"
    exe.parent.mkdir()
    exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{Path(__file__).with_name("fake_orca.py")}" "$@"\n')
    exe.chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("FAKE_ORCA_SYSTEM", str(system))
    cfg = {"orca": str(exe), **{t: str(p) for t, p in presets.items()}}
    return {"cfg": cfg, "ddir": ddir, "exe": exe, "tmp": tmp_path}


def test_list_presets(orca_env):
    found = orca.list_presets(orca_env["ddir"])
    assert [p["name"] for p in found["machine"]] == [MACHINE]
    assert [p["name"] for p in found["process"]] == [PROCESS]
    assert [p["name"] for p in found["filament"]] == [FILAMENT]
    assert orca.list_presets(orca_env["tmp"] / "no-existe") == {t: [] for t in orca.PRESET_TYPES}


@posix_only
def test_slice_with_user_presets(orca_env):
    mesh = trimesh.creation.box(extents=(20, 20, 10))
    spain = [sl.ColorChange(fraction=0.25, color="#F1BF00"), sl.ColorChange(fraction=0.75, color="#AA151B")]
    gcode, info = sl.slice_and_insert(mesh, None, orca_env["cfg"], spain, predicted_layers=50)
    assert info["layers"] == 50
    assert [c["layer"] for c in info["changes"]] == [13, 38]
    assert info["heights"] == {"layer_height": 0.2, "first_layer": 0.2, "source": "last_slice"}
    assert info["warnings"] == [] and info["grams"] == pytest.approx(21.37)
    assert gcode.count("M600") == 2
    assert f"print_settings_id = {PROCESS}" in gcode


@posix_only
def test_copied_preset_is_rejected_by_orca(orca_env):
    """El fallo del PR #6: Orca 2.5 no acepta una copia del perfil fuera de su carpeta de datos."""
    cfg = orca_env["cfg"]
    copy = orca_env["tmp"] / "copia" / "process.json"
    copy.parent.mkdir()
    shutil.copy(cfg["process"], copy)
    stl = orca_env["tmp"] / "m.stl"
    sl.orient_for_print(trimesh.creation.box(extents=(5, 5, 5)), None).export(stl)
    out = orca_env["tmp"] / "out"
    out.mkdir()
    r = subprocess.run([cfg["orca"], "--datadir", str(orca_env["ddir"]),
                        "--load-settings", f"{cfg['machine']};{copy}", "--load-filaments", cfg["filament"],
                        "--slice", "0", "--outputdir", str(out), str(stl)], capture_output=True, text=True)
    assert r.returncode != 0 and "Preset was not found in the loaded bundle" in r.stderr
    # orca.py ni siquiera llega a llamar a Orca con una copia: avisa antes
    with pytest.raises(orca.OrcaError, match="guardado en OrcaSlicer"):
        orca.slice_stl(cfg["orca"], stl, {**cfg, "process": str(copy)}, out, ddir=orca_env["ddir"])


@posix_only
def test_orca_error_is_reported_with_log(orca_env):
    cfg = dict(orca_env["cfg"])
    proc = Path(cfg["process"])  # proceso incompatible con la impresora
    d = json.loads(proc.read_text())
    d["compatible_printers"] = ["Otra impresora"]
    proc.write_text(json.dumps(d))
    log = orca_env["tmp"] / "GrabadorSTL" / "orca.log"
    with pytest.raises(orca.OrcaError) as e:
        sl.slice_and_insert(trimesh.creation.box(extents=(5, 5, 5)), None, cfg, [], None, log_path=log)
    assert "not compatible with printer" in str(e.value) and str(log) in str(e.value)
    assert "--load-settings" in log.read_text() and "not compatible" in log.read_text()


def test_missing_preset_or_exe(orca_env, tmp_path):
    stl, out = tmp_path / "m.stl", tmp_path
    with pytest.raises(orca.OrcaError, match="Elige el perfil de proceso"):
        orca.slice_stl(orca_env["cfg"]["orca"], stl, {**orca_env["cfg"], "process": ""}, out, ddir=orca_env["ddir"])
    with pytest.raises(orca.OrcaError, match="No encuentro el perfil de filamento"):
        orca.slice_stl(orca_env["cfg"]["orca"], stl, {**orca_env["cfg"], "filament": str(tmp_path / "x.json")},
                       out, ddir=orca_env["ddir"])


def test_process_heights(orca_env):
    proc = orca_env["cfg"]["process"]
    est = orca.process_heights(proc)  # el perfil del usuario no cambia la altura: se hereda
    assert est["source"] == "estimated" and est["layer_height"] == 0.2
    cache = {proc: {"layer_height": 0.16, "first_layer": 0.24}}
    assert orca.process_heights(proc, cache) == {"layer_height": 0.16, "first_layer": 0.24, "source": "last_slice"}
    own = _write(orca_env["tmp"] / "own.json", {"name": "x", "layer_height": "0.12",
                                                "initial_layer_print_height": "0.3"})
    assert orca.process_heights(str(own), cache) == {"layer_height": 0.12, "first_layer": 0.3, "source": "profile"}
    assert orca.process_heights(None) is None
