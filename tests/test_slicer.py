import json
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import slicer as sl  # noqa: E402


def fake_gcode(n, h1=0.2, h=0.2, bbl=False):
    out = ["; HEADER_BLOCK_START", "; total filament used [g] = 12.34",
           "; estimated printing time (normal mode) = 1h 2m 3s", "G28", "M83"]
    z = 0.0
    for i in range(n):
        hh = h1 if i == 0 else h
        z = round(z + hh, 4)
        out += ["; CHANGE_LAYER", f"; Z_HEIGHT: {z:g}" if bbl else f";Z:{z:g}", f";HEIGHT:{hh:g}",
                "G1 E-.8 F1800", f"G1 Z{z:g} F600", ";_SET_FAN_SPEED_CHANGING_LAYER",
                "; FEATURE: Outer wall", "G1 X10 Y10 E1", "; FEATURE: Inner wall", "G1 X20 Y10 E1"]
    out += ["M104 S0"]
    return "\n".join(out) + "\n"


def layer_of_m600(gcode):
    lines = gcode.splitlines()
    layers = sl.parse_layers(lines)
    res = []
    for i, ln in enumerate(lines):
        if ln == "M600":
            k = max(j for j, L in enumerate(layers) if L.start < i) + 1
            # el M600 tiene que ir antes de imprimir nada de esa capa
            seg = lines[layers[k - 1].start:i]
            assert not any(s.startswith("G1 X") for s in seg)
            res.append(k)
    return res


@pytest.mark.parametrize("n,expected", [(150, 76), (151, 76), (10, 6), (11, 6), (3, 2)])
def test_half_rounds_up(n, expected):
    assert sl.fraction_layer(n, 0.5) == expected
    g, ins, w = sl.insert_color_changes(fake_gcode(n), [sl.ColorChange(fraction=0.5, color="#ff0000")])
    assert layer_of_m600(g) == [expected]
    assert ins[0]["layer"] == expected and not w


def test_multiple_and_bbl_markers():
    g, ins, _ = sl.insert_color_changes(fake_gcode(100, bbl=True),
                                        [sl.ColorChange(layer=30, color="#111111"),
                                         sl.ColorChange(layer=70, color="#222222")])
    assert layer_of_m600(g) == [30, 70]
    assert g.count("M600") == 2
    assert "-> #222222" in g


def test_thirds():
    n = 100
    chs = [sl.ColorChange(fraction=k / 3) for k in (1, 2)]
    g, ins, _ = sl.insert_color_changes(fake_gcode(n), chs)
    assert [c["layer"] for c in ins] == [34, 67]


def test_relocate_by_z_when_layer_count_differs():
    # previsto con capas de 0.2 (capa 26 empieza en Z=5.0), pero Orca usó 0.1
    g, ins, w = sl.insert_color_changes(fake_gcode(200, h1=0.2, h=0.1),
                                        [sl.ColorChange(layer=26, z=5.0)], predicted_layers=100)
    assert w and ins[0]["z"] == pytest.approx(5.0, abs=1e-6)
    assert layer_of_m600(g) == [ins[0]["layer"]]


def test_out_of_range_is_ignored():
    g, ins, w = sl.insert_color_changes(fake_gcode(10), [sl.ColorChange(layer=50)])
    assert "M600" not in g and w


def test_stats():
    st = sl.gcode_stats(fake_gcode(5))
    assert st["grams"] == pytest.approx(12.34) and st["time"] == "1h 2m 3s"


def test_layer_count_and_bottoms():
    assert sl.layer_count(10.0, 0.2, 0.2) == 50
    assert sl.layer_count(10.05, 0.2, 0.2) == 51
    assert sl.layer_bottom_z(1, 0.2, 0.3) == 0
    assert sl.layer_bottom_z(2, 0.2, 0.3) == pytest.approx(0.3)
    assert sl.layer_bottom_z(3, 0.2, 0.3) == pytest.approx(0.5)


@pytest.mark.parametrize("n", [[0, 0, -1], [0, 0, 1], [0.835, 0, -0.551], [1, 0, 0], [0.3, -0.5, 0.8]])
def test_base_rotation(n):
    R = sl.base_rotation(n)
    v = np.asarray(n, float) / np.linalg.norm(n)
    assert np.allclose(R @ v, [0, 0, -1])
    assert np.allclose(R @ R.T, np.eye(3)) and np.linalg.det(R) == pytest.approx(1)


def test_resolve_and_flatten(tmp_path):
    sysdir = tmp_path / "resources" / "profiles" / "Vendor" / "process"
    sysdir.mkdir(parents=True)
    (sysdir / "fdm_process_common.json").write_text(json.dumps(
        {"name": "fdm_process_common", "type": "process", "from": "system", "layer_height": "0.2",
         "initial_layer_print_height": "0.2", "wall_loops": "2"}))
    (sysdir / "0.20mm Standard @Vendor.json").write_text(json.dumps(
        {"name": "0.20mm Standard @Vendor", "inherits": "fdm_process_common", "from": "system",
         "wall_loops": "3", "compatible_printers": ["X"]}))
    user = tmp_path / "user" / "123" / "process"
    user.mkdir(parents=True)
    up = user / "Mi perfil.json"
    up.write_text(json.dumps({"name": "Mi perfil", "inherits": "0.20mm Standard @Vendor",
                              "from": "User", "layer_height": "0.16"}))
    idx = sl.PresetIndex([tmp_path / "user", tmp_path / "resources" / "profiles"])
    flat = sl.flatten_preset(up, "process", idx)
    assert flat["layer_height"] == "0.16" and flat["wall_loops"] == "3"
    assert flat["inherits"] == "" and flat["from"] == "User" and flat["type"] == "process"
    assert "compatible_printers" not in flat
    assert sl.layer_heights(flat) == (0.16, 0.2)
    assert sl.list_presets(tmp_path)["process"][0]["name"] == "Mi perfil"


@pytest.mark.parametrize("fractions,expected", [
    ((1 / 4, 3 / 4), [79, 237]),   # España
    ((2 / 5,), [127]),             # Portugal
    ((1 / 3, 2 / 3), [106, 211]),  # Francia, Alemania, Italia
])
def test_flag_fractions(fractions, expected):
    g, ins, w = sl.insert_color_changes(fake_gcode(315), [sl.ColorChange(fraction=f) for f in fractions])
    assert [c["layer"] for c in ins] == expected and layer_of_m600(g) == expected and not w


# --------------------------------------------------------------------------- #
# Compatibilidad impresora/proceso con la CLI de OrcaSlicer 2.3.1
# --------------------------------------------------------------------------- #
def _write(p, d):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(d), encoding="utf-8")
    return p


def _orca_tree(tmp_path):
    """Instalación de Orca falsa con perfiles de sistema + perfiles de usuario como los del usuario."""
    prof = tmp_path / "orca" / "resources" / "profiles" / "Artillery"
    _write(prof / "machine" / "fdm_machine_common.json",
           {"name": "fdm_machine_common", "from": "system", "type": "machine", "nozzle_diameter": ["0.4"]})
    _write(prof / "machine" / "Artillery Sidewinder X4 Pro 0.4 nozzle.json",
           {"name": "Artillery Sidewinder X4 Pro 0.4 nozzle", "inherits": "fdm_machine_common",
            "from": "system", "type": "machine", "printer_model": "Artillery Sidewinder X4 Pro"})
    _write(prof / "process" / "fdm_process_common.json",
           {"name": "fdm_process_common", "from": "system", "type": "process",
            "layer_height": "0.2", "initial_layer_print_height": "0.2", "wall_loops": "2"})
    _write(prof / "process" / "0.20mm Standard @Artillery X4Pro 0.4 nozzle.json",
           {"name": "0.20mm Standard @Artillery X4Pro 0.4 nozzle", "inherits": "fdm_process_common",
            "from": "system", "type": "process",
            "compatible_printers": ["Artillery Sidewinder X4 Pro 0.4 nozzle"]})
    _write(prof / "filament" / "Artillery PETG.json",
           {"name": "Artillery PETG", "from": "system", "type": "filament", "nozzle_temperature": ["240"]})
    user = tmp_path / "home" / ".config" / "OrcaSlicer" / "user" / "123"
    cfg = {
        "machine": _write(user / "machine" / "Artillery Sidewinder X4 Pro 0.4 nozzle - Copiar.json",
                          {"name": "Artillery Sidewinder X4 Pro 0.4 nozzle - Copiar", "from": "User",
                           "inherits": "Artillery Sidewinder X4 Pro 0.4 nozzle"}),
        "process": _write(user / "process" / "0.20mm Standard @Artillery X4Pro 0.4 nozzle - BUENO.json",
                          {"name": "0.20mm Standard @Artillery X4Pro 0.4 nozzle - BUENO", "from": "User",
                           "inherits": "0.20mm Standard @Artillery X4Pro 0.4 nozzle", "wall_loops": "3"}),
        "filament": _write(user / "filament" / "Artillery PETG - 240-85-50%.json",
                           {"name": "Artillery PETG - 240-85-50%", "from": "User", "inherits": "Artillery PETG"}),
    }
    exe = tmp_path / "orca" / "orca-slicer"
    exe.write_text("#!/bin/sh\nexec " + sys.executable + " " + str(Path(__file__).with_name("fake_orca.py"))
                   + ' "$@"\n')
    exe.chmod(0o755)
    return exe, {k: str(v) for k, v in cfg.items()}


def test_system_ancestor(tmp_path):
    exe, cfg = _orca_tree(tmp_path)
    idx = sl.PresetIndex([tmp_path / "home" / ".config" / "OrcaSlicer" / "user", exe.parent / "resources" / "profiles"])
    assert sl.system_ancestor(cfg["machine"], "machine", idx) == "Artillery Sidewinder X4 Pro 0.4 nozzle"
    # cadena usuario -> usuario -> sistema
    u2 = _write(tmp_path / "home" / ".config" / "OrcaSlicer" / "user" / "123" / "machine" / "Otra.json",
                {"name": "Otra", "from": "User", "inherits": "Artillery Sidewinder X4 Pro 0.4 nozzle - Copiar"})
    assert sl.system_ancestor(u2, "machine", idx) == "Artillery Sidewinder X4 Pro 0.4 nozzle"
    # el propio perfil es de sistema
    sysm = exe.parent / "resources" / "profiles" / "Artillery" / "machine" / "Artillery Sidewinder X4 Pro 0.4 nozzle.json"
    assert sl.system_ancestor(sysm, "machine", idx) == "Artillery Sidewinder X4 Pro 0.4 nozzle"
    # impresora propia sin padre de sistema
    solo = _write(tmp_path / "solo.json", {"name": "Solo", "from": "User"})
    assert sl.system_ancestor(solo, "machine", idx) == ""


@pytest.mark.skipif(sys.platform == "win32", reason="el orca-slicer falso es un script POSIX")
def test_slice_mesh_passes_orca_231_compat_check(tmp_path, monkeypatch):
    import trimesh
    exe, cfg = _orca_tree(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    cfg["orca"] = str(exe)
    mesh = trimesh.creation.box(extents=(20, 20, 10))
    gcode, info = sl.slice_mesh(mesh, None, cfg, [sl.ColorChange(fraction=0.5, color="#ff0000")], None)
    assert info["layers"] == 50
    assert [c["layer"] for c in info["changes"]] == [26]
    assert "print_settings_id = 0.20mm Standard @Artillery X4Pro 0.4 nozzle - BUENO" in gcode


# --------------------------------------------------------------------------- #
# OrcaSlicer 2.5+: perfiles de sistema empaquetados en <marca>.opc (sin .json)
# --------------------------------------------------------------------------- #
def _orca25_tree(tmp_path):
    """Como _orca_tree, pero los perfiles de sistema salen de la instalación (van al .opc)."""
    import shutil
    exe, cfg = _orca_tree(tmp_path)
    profiles = exe.parent / "resources" / "profiles"
    system = tmp_path / "opc_contents"
    shutil.move(str(profiles / "Artillery"), str(system))
    (profiles / "Artillery").mkdir()
    (profiles / "Artillery.opc").write_bytes(b"\x00binario")
    return exe, cfg, system


@pytest.mark.skipif(sys.platform == "win32", reason="el orca-slicer falso es un script POSIX")
def test_slice_mesh_orca_25_native_presets(tmp_path, monkeypatch):
    import trimesh
    exe, cfg, system = _orca25_tree(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("FAKE_ORCA_SYSTEM", str(system))
    cfg["orca"] = str(exe)
    mesh = trimesh.creation.box(extents=(20, 20, 10))
    gcode, info = sl.slice_mesh(mesh, None, cfg, [sl.ColorChange(fraction=0.5, color="#ff0000")], 40)
    assert info["preset_mode"] == "native"
    assert info["layers"] == 50 and [c["layer"] for c in info["changes"]] == [26]
    assert info["heights"] == {"layer_height": 0.2, "first_layer": 0.2, "source": "last_slice"}
    assert "print_settings_id = 0.20mm Standard @Artillery X4Pro 0.4 nozzle - BUENO" in gcode


@pytest.mark.skipif(sys.platform == "win32", reason="el orca-slicer falso es un script POSIX")
def test_slice_mesh_orca_231_still_flattens(tmp_path, monkeypatch):
    import trimesh
    exe, cfg = _orca_tree(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("FAKE_ORCA_SYSTEM", raising=False)
    cfg["orca"] = str(exe)
    _, info = sl.slice_mesh(trimesh.creation.box(extents=(20, 20, 10)), None, cfg, [], None)
    assert info["preset_mode"] == "flatten"


def test_preset_heights_fallbacks(tmp_path):
    exe, cfg = _orca_tree(tmp_path)
    user_root = tmp_path / "home" / ".config" / "OrcaSlicer" / "user"
    full = sl.PresetIndex([user_root, exe.parent / "resources" / "profiles"])
    only_user = sl.PresetIndex([user_root])  # como Orca 2.5: los padres de sistema no se leen
    proc = cfg["process"]
    assert sl.preset_heights(proc, full) == {"layer_height": 0.2, "first_layer": 0.2, "source": "profile"}
    est = sl.preset_heights(proc, only_user)
    assert est["source"] == "estimated" and est["estimated"] and est["layer_height"] == 0.2
    cache = {proc: {"layer_height": 0.16, "first_layer": 0.24}}
    assert sl.preset_heights(proc, only_user, cache)["source"] == "last_slice"
    assert sl.preset_heights(proc, only_user, cache)["layer_height"] == 0.16
    own = _write(tmp_path / "own.json", {"name": "Propio", "from": "User", "inherits": "no existe",
                                         "layer_height": "0.12", "initial_layer_print_height": "0.2"})
    assert sl.preset_heights(own, only_user, cache) == {"layer_height": 0.12, "first_layer": 0.2, "source": "profile"}
    assert sl.preset_heights(None, full) is None


def test_gcode_config():
    g = "G1 X1\n; CONFIG_BLOCK_START\n; layer_height = 0.16\n; print_settings_id = Mi perfil\n; CONFIG_BLOCK_END\n"
    assert sl.gcode_config(g) == {"layer_height": "0.16", "print_settings_id": "Mi perfil"}
    assert sl.gcode_config("G1 X1\n") == {}
