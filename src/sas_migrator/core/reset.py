"""Limpia artefactos de state/ y output/ para reiniciar la migración desde cero.

Preserva .gitkeep y recrea state/nodes/. El workspace se recibe explícito:
nunca se deriva de __file__ (el bug del reset original: 4 dirname anidados
resolvían a .github/ y el script reportaba éxito sin borrar nada).
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path


def clean_dir(path: Path) -> int:
    """Elimina archivos (salvo .gitkeep) y subdirectorios vacíos. Devuelve el conteo."""
    count = 0
    if not path.exists():
        return 0
    for root, dirs, files in os.walk(path, topdown=False):
        for f in files:
            if f == ".gitkeep":
                continue
            os.remove(os.path.join(root, f))
            count += 1
        for d in dirs:
            try:
                os.rmdir(os.path.join(root, d))
            except OSError:
                pass
    return count


# Artefactos GANADOS de cada fase: los que costaron una llamada al LLM y que
# la fase, al re-ejecutarse, RETOMA en vez de rehacer. Es lo que permite que un
# Ctrl-C en el nodo 25 de 28 no tire los 24 anteriores — y también la razón de
# que rebobinar a una fase no la haga trabajar: para ella un .json válido en
# disco es trabajo hecho, no puede saber que salió de un plan viejo.
#
# El resto de los artefactos son DERIVADOS: se recalculan solos en cada corrida
# (el plan se compara y se reescribe si cambió, los notebooks se reemiten
# enteros), así que no hay nada que descartar.
EARNED_DIRS: dict[int, tuple[str, ...]] = {
    2: ("analysis_reviews",),
    6: ("translations",),
    9: ("translations",),  # la re-traducción de una iteración escribe el mismo dir
}

_EARNED_LABEL = {
    "analysis_reviews": "análisis de flujo",
    "translations": "traducción",
}


def earned_label(phase: int) -> str:
    """Cómo se llama en castellano lo que la fase retoma ("traducción")."""
    dirs = EARNED_DIRS.get(phase)
    return _EARNED_LABEL.get(dirs[0], "artefacto") if dirs else "artefacto"


def earned_files(state_dir: Path, phase: int, ids: list[str] | None = None) -> list[Path]:
    """Artefactos ganados de ``phase`` que hoy están en disco.

    ``ids``: si viene, solo los de esos nodos (o flujos) — el nombre del
    archivo es el id. Un id que no existe no es error: no había nada que
    descartar y el nodo se traduce igual.
    """
    wanted = set(ids or [])
    out: list[Path] = []
    for name in EARNED_DIRS.get(phase, ()):
        directorio = Path(state_dir) / name
        if not directorio.is_dir():
            continue
        out.extend(
            p for p in sorted(directorio.glob("*.json"))
            if not wanted or p.stem in wanted
        )
    return out


def discard_earned(state_dir: Path, phase: int, ids: list[str] | None = None) -> list[Path]:
    """Borra los artefactos ganados de ``phase`` y devuelve los que borró."""
    borrados = earned_files(state_dir, phase, ids)
    for path in borrados:
        path.unlink()
    return borrados


def reset_workspace(workspace: Path) -> dict[str, int]:
    """Limpia state/, output/ y .sas-migrator-tmp/ bajo el workspace dado."""
    workspace = workspace.resolve()
    if not workspace.is_dir():
        raise FileNotFoundError(f"Workspace no existe: {workspace}")
    counts = {
        "state": clean_dir(workspace / "state"),
        "output": clean_dir(workspace / "output"),
        "tmp": clean_dir(workspace / ".sas-migrator-tmp"),
    }
    (workspace / "state" / "nodes").mkdir(parents=True, exist_ok=True)
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True, type=Path,
                        help="Raíz del workspace de migración (contiene state/ y output/)")
    args = parser.parse_args()
    counts = reset_workspace(args.workspace)
    print(
        f"Reset completado: {counts['state']} archivos en state/, "
        f"{counts['output']} en output/, {counts['tmp']} temporales eliminados."
    )
    print("state/nodes/ recreado.")


if __name__ == "__main__":
    main()
