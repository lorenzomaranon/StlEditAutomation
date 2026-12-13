#!/usr/bin/env python3
"""orca-slicer falso para tests: acepta los mismos argumentos que la CLI real y reproduce
la comprobación de compatibilidad de OrcaSlicer 2.3.1 (src/OrcaSlicer.cpp):
el proceso es compatible si su `compatible_printers` contiene el nombre de sistema de la
impresora (su `inherits`, o su `name` si `from` es "system")."""
import json
import math
import os
import sys

import trimesh

a = sys.argv[1:]


def arg(k):
    return a[a.index(k) + 1]


settings = arg("--load-settings").split(";")
filament = arg("--load-filaments")
out = arg("--outputdir")
assert arg("--slice") == "0"
cfgs = {}
for f in settings + [filament]:
    d = json.load(open(f, encoding="utf-8"))
    if d.get("from") not in ("system", "User", "user"):
        sys.stderr.write(f"file {f}'s from {d.get('from')} unsupported\n")
        sys.exit(1)
    cfgs[d["type"]] = d
machine, process = cfgs["machine"], cfgs["process"]
system_name = machine["name"] if machine["from"] == "system" else machine.get("inherits", "")
if system_name not in process.get("compatible_printers", []):
    sys.stderr.write("[error] Slic3r::CLI::run 2311: process not compatible with printer.\n")
    sys.exit(239)

merged = {**machine, **cfgs["filament"], **process}
m = trimesh.load(a[-1])
assert abs(m.bounds[0][2]) < 1e-6, "el modelo no está apoyado en Z=0"
H = m.bounds[1][2] - m.bounds[0][2]
h, h1 = float(merged["layer_height"]), float(merged["initial_layer_print_height"])
n = 1 + math.ceil(round((H - h1) / h, 6))
L = ["; HEADER_BLOCK_START", "; total filament used [g] = 21.37",
     "; estimated printing time (normal mode) = 3h 4m 5s"]
z = 0.0
for i in range(n):
    hh = h1 if i == 0 else h
    z = round(z + hh, 4)
    L += ["; CHANGE_LAYER", f";Z:{z:g}", f";HEIGHT:{hh:g}", f"G1 Z{z:g}", "; FEATURE: Outer wall", "G1 X1 Y1 E.1"]
L += ["; CONFIG_BLOCK_START", f"; printer_settings_id = {machine['name']}",
      f"; print_settings_id = {process['name']}", "; CONFIG_BLOCK_END"]
open(os.path.join(out, "plate_1.gcode"), "w").write("\n".join(L) + "\n")
