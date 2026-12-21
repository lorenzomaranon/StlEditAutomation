#!/usr/bin/env python3
"""orca-slicer falso para tests: acepta los mismos argumentos que la CLI de OrcaSlicer 2.5 y
reproduce cómo carga los perfiles (src/OrcaSlicer.cpp + PresetBundle::resolve_preset_config):

- carga los perfiles de usuario de `<datadir>/user/*/{machine,process,filament}/*.json`;
- cada archivo de --load-settings / --load-filaments con `from: User` tiene que ser *el mismo
  archivo* que uno de esos perfiles; si no: "Preset was not found in the loaded bundle";
- resuelve `inherits` con sus perfiles de usuario y de sistema (los de sistema van empaquetados en
  <marca>.opc; aquí se leen de la carpeta indicada en FAKE_ORCA_SYSTEM);
- comprueba la compatibilidad impresora/proceso (lista vacía = compatible).
Escribe <outputdir>/plate_1.gcode con capas y CONFIG_BLOCK, como el real.
"""
import json
import math
import os
import sys
from pathlib import Path

import trimesh

args = sys.argv[1:]


def arg(key):
    if key not in args:
        sys.stderr.write(f"missing {key}\n")
        sys.exit(2)
    return args[args.index(key) + 1]


def fail(msg, code=251):
    sys.stderr.write(f"[error] {msg}\n")
    sys.exit(code)


datadir = Path(arg("--datadir"))
settings = arg("--load-settings").split(";")
filament = arg("--load-filaments")
outdir = Path(arg("--outputdir"))
assert arg("--slice") == "0"


def load_dir(root, pattern):
    out = {}
    for p in sorted(Path(root).glob(pattern)):
        d = json.loads(p.read_text(encoding="utf-8"))
        out[p.resolve()] = d
    return out


user = load_dir(datadir, "user/*/*/*.json")
system = load_dir(os.environ.get("FAKE_ORCA_SYSTEM", datadir / "no-system"), "**/*.json")
by_name = {d["name"]: d for d in list(system.values()) + list(user.values())}


def resolve(d):
    parent = d.get("inherits")
    if not parent:
        return dict(d)
    if parent not in by_name:
        fail(f"can not resolve preset: parent preset '{parent}' not found")
    return {**resolve(by_name[parent]), **d}


cfgs, names = {}, {}
for f in settings + [filament]:
    p = Path(f)
    if not p.is_file():
        fail(f"load_config_file: can not find setting file: {f}")
    d = json.loads(p.read_text(encoding="utf-8"))
    if d.get("from") not in ("system", "User", "user"):
        fail(f"load_config_file:file {f}'s from {d.get('from')} unsupported")
    if d.get("from") != "system" and p.resolve() not in user:
        fail(f"load_config_file: can not resolve preset {f}: Preset was not found in the loaded bundle")
    t = d.get("type") or next(k for k in ("machine", "process", "filament") if f"{os.sep}{k}{os.sep}" in str(p))
    cfgs[t] = resolve(d)
    names[t] = d["name"]

machine, process = cfgs["machine"], cfgs["process"]
printer_system_name = names["machine"] if machine.get("from") == "system" else machine.get("inherits", "")
compat = process.get("compatible_printers", [])
if compat and printer_system_name not in compat:
    fail("Slic3r::CLI::run: process not compatible with printer.", 239)

mesh = trimesh.load(args[-1])
if abs(mesh.bounds[0][2]) > 1e-6:
    fail("model is not on the bed")
height = mesh.bounds[1][2] - mesh.bounds[0][2]
h, h1 = float(process["layer_height"]), float(process["initial_layer_print_height"])
n = 1 + math.ceil(round((height - h1) / h, 6))
lines = ["; HEADER_BLOCK_START", "; total filament used [g] = 21.37",
         "; estimated printing time (normal mode) = 3h 4m 5s"]
z = 0.0
for i in range(n):
    hh = h1 if i == 0 else h
    z = round(z + hh, 4)
    lines += ["; CHANGE_LAYER", f";Z:{z:g}", f";HEIGHT:{hh:g}", f"G1 Z{z:g}",
              "; FEATURE: Outer wall", "G1 X1 Y1 E.1"]
lines += ["; CONFIG_BLOCK_START", f"; printer_settings_id = {names['machine']}",
          f"; print_settings_id = {names['process']}", f"; filament_settings_id = \"{names['filament']}\"",
          f"; layer_height = {h:g}", f"; initial_layer_print_height = {h1:g}", "; CONFIG_BLOCK_END"]
(outdir / "plate_1.gcode").write_text("\n".join(lines) + "\n", encoding="utf-8")
print("Slicing finished")
