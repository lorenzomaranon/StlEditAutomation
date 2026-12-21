"""Geometría de impresión y post-proceso del G-code.

- Orientación: el modelo se gira para apoyarlo en su cara "base" (normal -> -Z).
- Capas: fórmulas de la vista previa (las mismas que static/layers.js).
- Cambios de color: se insertan `M600` en el G-code ya laminado, al principio de la capa elegida.

La llamada a OrcaSlicer está en orca.py.
"""
from __future__ import annotations

import math
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

import numpy as np

import orca


# --------------------------------------------------------------------------- #
# Orientación y capas
# --------------------------------------------------------------------------- #
def base_rotation(normal) -> np.ndarray:
    """Matriz 3x3 que gira `normal` hasta -Z (la cara base queda apoyada en la cama)."""
    n = np.asarray(normal, float)
    n = n / np.linalg.norm(n)
    t = np.array([0.0, 0.0, -1.0])
    c = float(n @ t)
    if c > 1 - 1e-9:
        return np.eye(3)
    if c < -1 + 1e-9:  # normal = +Z: media vuelta sobre X
        return np.diag([1.0, -1.0, -1.0])
    v = np.cross(n, t)
    s = np.linalg.norm(v)
    k = v / s
    K = np.array([[0, -k[2], k[1]], [k[2], 0, -k[0]], [-k[1], k[0], 0]])
    ang = math.atan2(s, c)
    return np.eye(3) + math.sin(ang) * K + (1 - math.cos(ang)) * (K @ K)


def layer_count(height: float, layer_h: float, first_h: float) -> int:
    if height <= first_h:
        return 1
    return 1 + math.ceil(round((height - first_h) / layer_h, 6))


def layer_bottom_z(layer: int, layer_h: float, first_h: float) -> float:
    """Z (mm sobre la cama) donde empieza la capa `layer` (1 = primera capa)."""
    return 0.0 if layer <= 1 else first_h + (layer - 2) * layer_h


def fraction_layer(n_layers: int, fraction: float) -> int:
    """Capa donde empieza el color nuevo para que ocupe desde `fraction` del total.
    Redondea hacia arriba: con 151 capas y 1/2 -> capa 76 (75 + 76)."""
    return min(n_layers, max(2, math.floor(n_layers * fraction + 1e-9) + 1))


def _num(v, default: float) -> float:
    if isinstance(v, list):
        v = v[0] if v else default
    try:
        return float(str(v).rstrip("%"))
    except (TypeError, ValueError):
        return default


def layer_heights(process: dict) -> tuple[float, float]:
    h = _num(process.get("layer_height"), 0.2)
    h1 = _num(process.get("initial_layer_print_height", process.get("first_layer_height")), h)
    return h, h1


def gcode_config(gcode: str) -> dict:
    """Ajustes que usó OrcaSlicer, del bloque `; CONFIG_BLOCK_START … ; CONFIG_BLOCK_END`."""
    out: dict = {}
    inside = False
    for line in gcode.splitlines():
        t = line.strip()
        if t == "; CONFIG_BLOCK_START":
            inside = True
        elif t == "; CONFIG_BLOCK_END":
            break
        elif inside and t.startswith(";") and " = " in t:
            k, v = t[1:].split(" = ", 1)
            out[k.strip()] = v.strip()
    return out


# --------------------------------------------------------------------------- #
# Cambios de color en el G-code
# --------------------------------------------------------------------------- #
_LAYER_RE = re.compile(r"^;\s*(CHANGE_LAYER|LAYER_CHANGE)\s*$")
_Z_RE = re.compile(r"^;\s*(?:Z:|Z_HEIGHT:)\s*([-\d.]+)")
_HEIGHT_RE = re.compile(r"^;\s*(?:HEIGHT:|LAYER_HEIGHT:)\s*([-\d.]+)")
_FEATURE_RE = re.compile(r"^;\s*(FEATURE:|TYPE:)")


@dataclass
class Layer:
    start: int          # índice de la línea del marcador de capa
    z: float            # Z superior de la capa
    height: float | None = None

    @property
    def bottom(self) -> float:
        return self.z - (self.height if self.height is not None else 0.0)


def parse_layers(lines: list[str]) -> list[Layer]:
    layers: list[Layer] = []
    for i, line in enumerate(lines):
        if _LAYER_RE.match(line):
            z, h = None, None
            for j in range(i + 1, min(i + 6, len(lines))):
                m = _Z_RE.match(lines[j])
                if m and z is None:
                    z = float(m.group(1))
                m = _HEIGHT_RE.match(lines[j])
                if m and h is None:
                    h = float(m.group(1))
            if z is not None:
                if layers and abs(z - layers[-1].z) < 1e-6:
                    continue  # marcador repetido para la misma capa
                layers.append(Layer(i, z, h))
    for k, L in enumerate(layers):  # completar alturas que falten
        if L.height is None:
            L.height = L.z - (layers[k - 1].z if k else 0.0)
    return layers


def _insert_index(lines: list[str], layers: list[Layer], k: int) -> int:
    """Primera línea de la capa k antes de imprimir nada (antes del primer ;FEATURE/;TYPE)."""
    end = layers[k + 1].start if k + 1 < len(layers) else len(lines)
    for i in range(layers[k].start + 1, end):
        if _FEATURE_RE.match(lines[i]):
            return i
    # sin marcador de tipo: justo después de la cabecera de la capa
    i = layers[k].start + 1
    while i < end and (_Z_RE.match(lines[i]) or _HEIGHT_RE.match(lines[i])):
        i += 1
    return i


@dataclass
class ColorChange:
    layer: int | None = None      # capa (1 = primera) donde empieza el color nuevo
    color: str = "#ffffff"
    fraction: float | None = None  # si viene de "dividir en partes iguales"
    z: float | None = None         # Z de inicio prevista (para recolocar si cambian las capas)


def insert_color_changes(gcode: str, changes: list[ColorChange], predicted_layers: int | None = None
                         ) -> tuple[str, list[dict], list[str]]:
    """Inserta M600 y devuelve (gcode, [{layer, z, color}], avisos)."""
    lines = gcode.splitlines(keepends=True)
    stripped = [ln.rstrip("\r\n") for ln in lines]
    layers = parse_layers(stripped)
    warnings: list[str] = []
    if not layers:
        raise ValueError("No encuentro las capas en el G-code (marcadores ; CHANGE_LAYER / ;Z:)")
    n = len(layers)
    mismatch = predicted_layers is not None and predicted_layers != n
    if mismatch:
        warnings.append(f"OrcaSlicer ha generado {n} capas (la previsión era {predicted_layers}); "
                        "los cambios se han recolocado por altura.")
    targets: list[tuple[int, str]] = []
    for ch in changes:
        if ch.fraction is not None:
            k = fraction_layer(n, ch.fraction)
        elif mismatch and ch.z is not None:
            k = next((i + 1 for i, L in enumerate(layers) if L.bottom >= ch.z - 1e-4), n)
        else:
            k = ch.layer or 1
        if k < 2 or k > n:
            warnings.append(f"Cambio en capa {k} fuera de rango (2–{n}); se ignora.")
            continue
        targets.append((k, ch.color))
    targets = sorted(dict(targets).items())  # una sola vez por capa
    inserted = []
    for k, color in sorted(targets, reverse=True):  # de abajo arriba para no mover índices
        idx = _insert_index(stripped, layers, k - 1)
        block = [f"; Grabador STL: cambio de color en capa {k} -> {color}\n", "M600\n"]
        lines[idx:idx] = block
        stripped[idx:idx] = [b.rstrip("\n") for b in block]
        inserted.append({"layer": k, "z": round(layers[k - 1].bottom, 3), "color": color})
    return "".join(lines), sorted(inserted, key=lambda d: d["layer"]), warnings


def gcode_stats(gcode: str) -> dict:
    out: dict = {}
    m = re.search(r";\s*estimated printing time[^=]*=\s*(.+)", gcode)
    if m:
        out["time"] = m.group(1).strip()
    m = re.search(r";\s*total filament used \[g\]\s*=\s*([\d.]+)", gcode) or \
        re.search(r";\s*filament used \[g\]\s*=\s*([\d.]+)", gcode)
    if m:
        out["grams"] = float(m.group(1))
    return out


# --------------------------------------------------------------------------- #
# Laminado completo: orientar -> OrcaSlicer -> M600
# --------------------------------------------------------------------------- #
def orient_for_print(mesh, base_normal):
    """Copia del mesh girada sobre la base y apoyada en Z=0."""
    m = mesh.copy()
    if base_normal is not None:
        R = np.eye(4)
        R[:3, :3] = base_rotation(base_normal)
        m.apply_transform(R)
    m.apply_translation([0, 0, -m.bounds[0][2]])
    return m


def slice_and_insert(mesh, base_normal, cfg: dict, changes: list[ColorChange],
                     predicted_layers: int | None, log_path: Path | None = None) -> tuple[str, dict]:
    """Lamina el mesh (ya grabado) con los perfiles de `cfg` e inserta los cambios de color."""
    with tempfile.TemporaryDirectory(prefix="grabadorstl_") as tmp:
        tmp = Path(tmp)
        stl = tmp / "modelo.stl"
        orient_for_print(mesh, base_normal).export(stl)
        out = tmp / "out"
        out.mkdir()
        presets = {t: cfg.get(t, "") for t in orca.PRESET_TYPES}
        gpath = orca.slice_stl(cfg.get("orca"), stl, presets, out, log_path=log_path)
        gcode = gpath.read_text(encoding="utf-8", errors="replace")
    gcode, inserted, warnings = insert_color_changes(gcode, changes, predicted_layers)
    info = {"layers": len(parse_layers(gcode.splitlines())), "changes": inserted,
            "warnings": warnings, **gcode_stats(gcode)}
    used = gcode_config(gcode)
    if "layer_height" in used:
        h, h1 = layer_heights(used)
        info["heights"] = {"layer_height": h, "first_layer": h1, "source": "last_slice"}
    return gcode, info
