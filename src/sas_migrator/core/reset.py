"""Artefactos GANADOS por fase — lo que `rewind` retoma o descarta.

El reset TOTAL del workspace vive en `core/utils/workspace_reset.py` (única
implementación, con la defensa de "esto es un workspace de verdad"); este
módulo solo sabe qué archivos costaron una llamada al LLM y cómo
descartarlos selectivamente (`rewind --fresh`, `rewind -n <id>`).
"""

from __future__ import annotations

from pathlib import Path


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


