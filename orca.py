"""Integración con OrcaSlicer 2.5+ (CLI).

Desde la versión 2.5, la CLI de OrcaSlicer resuelve por sí misma la herencia (`inherits`) de los
perfiles de usuario, igual que su interfaz. Para eso identifica cada perfil por su **archivo**:
la ruta que recibe en `--load-settings` / `--load-filaments` tiene que ser uno de los perfiles que
ella misma carga de su carpeta de datos (`%APPDATA%\\OrcaSlicer\\user\\<id>\\...`). Por eso aquí:

- solo se ofrecen perfiles guardados en esa carpeta (`list_presets`),
- se pasan sus rutas originales, sin copiarlos ni modificarlos,
- y se indica la misma carpeta de datos con `--datadir`.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

PRESET_TYPES = ("machine", "process", "filament")
PRESET_LABELS = {"machine": "impresora", "process": "proceso", "filament": "filamento"}
TIMEOUT_S = 600


class OrcaError(RuntimeError):
    """Error al laminar, con un mensaje pensado para mostrarse al usuario."""


# --------------------------------------------------------------------------- #
# Dónde está OrcaSlicer
# --------------------------------------------------------------------------- #
def data_dir() -> Path | None:
    """Carpeta de datos de OrcaSlicer (perfiles de usuario, configuración)."""
    if sys.platform == "win32":
        cand = Path(os.environ.get("APPDATA", "")) / "OrcaSlicer"
    elif sys.platform == "darwin":
        cand = Path.home() / "Library/Application Support/OrcaSlicer"
    else:
        cand = Path.home() / ".config/OrcaSlicer"
    return cand if cand.is_dir() else None


def find_exe() -> str | None:
    """Ruta habitual del ejecutable de OrcaSlicer, si está instalado."""
    cands: list[Path] = []
    if sys.platform == "win32":
        for env in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            base = os.environ.get(env)
            if base:
                cands += [Path(base) / "OrcaSlicer" / "orca-slicer.exe",
                          Path(base) / "Programs" / "OrcaSlicer" / "orca-slicer.exe"]
    elif sys.platform == "darwin":
        cands.append(Path("/Applications/OrcaSlicer.app/Contents/MacOS/OrcaSlicer"))
    else:
        cands += [Path("/usr/bin/orca-slicer"), Path.home() / "Applications/OrcaSlicer.AppImage"]
    return next((str(c) for c in cands if c.is_file()), None)


# --------------------------------------------------------------------------- #
# Perfiles de usuario
# --------------------------------------------------------------------------- #
def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def list_presets(ddir: Path | None = None) -> dict[str, list[dict]]:
    """Perfiles de usuario guardados en OrcaSlicer: {"machine": [{"name", "path"}], ...}."""
    ddir = ddir or data_dir()
    out: dict[str, list[dict]] = {t: [] for t in PRESET_TYPES}
    if not ddir:
        return out
    for t in PRESET_TYPES:
        for p in sorted((ddir / "user").glob(f"*/{t}/*.json")):
            d = _read_json(p)
            if d:
                out[t].append({"name": d.get("name", p.stem), "path": str(p)})
    return out


def _is_user_preset(path: Path, ddir: Path) -> bool:
    try:
        path.resolve().relative_to((ddir / "user").resolve())
        return True
    except ValueError:
        return False


def process_heights(process_path: str | None, cache: dict | None = None) -> dict | None:
    """Altura de capa y de primera capa para la vista previa, sin resolver herencias:
    las del propio perfil si el usuario las cambió -> las del último laminado -> 0,2 estimado."""
    if not process_path:
        return None
    own = _read_json(Path(process_path))
    cached = (cache or {}).get(str(process_path))
    if "layer_height" in own and "initial_layer_print_height" in own:
        return {"layer_height": _num(own["layer_height"], 0.2),
                "first_layer": _num(own["initial_layer_print_height"], 0.2), "source": "profile"}
    if cached:
        return {"layer_height": cached["layer_height"], "first_layer": cached["first_layer"],
                "source": "last_slice"}
    h = _num(own.get("layer_height"), 0.2)
    return {"layer_height": h, "first_layer": _num(own.get("initial_layer_print_height"), h),
            "source": "estimated", "estimated": True}


def _num(v, default: float) -> float:
    if isinstance(v, list):
        v = v[0] if v else default
    try:
        return float(str(v).rstrip("%"))
    except (TypeError, ValueError):
        return default


# --------------------------------------------------------------------------- #
# Laminado
# --------------------------------------------------------------------------- #
_RELEVANT = re.compile(r"error|can ?not|failed|unsupported|not found|not compatible|invalid", re.I)


def slice_stl(exe: str | None, stl_path: Path, presets: dict[str, str], out_dir: Path,
          log_path: Path | None = None, ddir: Path | None = None) -> Path:
    """Lamina `stl_path` con los perfiles de usuario indicados y devuelve la ruta del G-code."""
    exe = exe or find_exe()
    if not exe:
        raise OrcaError("No encuentro OrcaSlicer. Indica la ruta de orca-slicer.exe en Laminado.")
    ddir = ddir or data_dir()
    if not ddir:
        raise OrcaError("No encuentro la carpeta de datos de OrcaSlicer. Abre OrcaSlicer una vez "
                        "y guarda tus perfiles.")
    files = {}
    for t in PRESET_TYPES:
        if not presets.get(t):
            raise OrcaError(f"Elige el perfil de {PRESET_LABELS[t]}.")
        p = Path(presets[t])
        if not p.is_file():
            raise OrcaError(f"No encuentro el perfil de {PRESET_LABELS[t]}: {p}")
        if not _is_user_preset(p, ddir):
            raise OrcaError(f"El perfil de {PRESET_LABELS[t]} tiene que ser uno guardado en OrcaSlicer "
                            f"(carpeta {ddir / 'user'}).")
        files[t] = p

    cmd = [exe, "--datadir", str(ddir),
           "--load-settings", f"{files['machine']};{files['process']}",
           "--load-filaments", str(files["filament"]),
           "--arrange", "1", "--slice", "0", "--outputdir", str(out_dir), str(stl_path)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=TIMEOUT_S, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except FileNotFoundError:
        raise OrcaError(f"No encuentro OrcaSlicer en {exe}")
    except subprocess.TimeoutExpired:
        raise OrcaError(f"OrcaSlicer ha tardado más de {TIMEOUT_S // 60} minutos en laminar.")

    output = (r.stdout or "") + (r.stderr or "")
    if log_path:
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_path.write_text("$ " + " ".join(f'"{c}"' if " " in c else c for c in cmd)
                                + f"\n\ncódigo de salida: {r.returncode}\n\n{output}", encoding="utf-8")
        except OSError:
            log_path = None

    gcodes = sorted(out_dir.glob("plate_*.gcode")) or sorted(out_dir.rglob("*.gcode"))
    if r.returncode == 0 and gcodes:
        return gcodes[0]
    lines = [ln.strip() for ln in output.splitlines() if _RELEVANT.search(ln)]
    lines = lines[-8:] or output.strip().splitlines()[-8:]
    msg = f"OrcaSlicer no ha podido laminar (código {r.returncode})."
    if lines:
        msg += "\n" + "\n".join(lines)
    if log_path:
        msg += f"\nDetalles completos en {log_path}"
    raise OrcaError(msg)
