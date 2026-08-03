"""Invariantes de arquitectura que la documentación promete.

ARQUITECTURA.md declara que ``core/`` es determinista puro (ADR-0001) y decía
que «hay un test que lo impide» — no lo había: la invariante se cumplía por
disciplina, y una importación accidental la habría roto en silencio. Ahora
sí lo hay.
"""

from __future__ import annotations

import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src" / "sas_migrator"

# Import de primer nivel o diferido — da igual dónde esté en el archivo.
_PROHIBIDOS_EXTERNOS = re.compile(
    r"^\s*(?:from|import)\s+(?:langgraph|anthropic|typer|click)\b", re.MULTILINE
)
_PROHIBIDOS_INTERNOS = re.compile(
    r"^\s*(?:from|import)\s+sas_migrator\.(?:llm|graph|service|cli|mcp_server)\b",
    re.MULTILINE,
)


def _culpables(patron: re.Pattern[str], raiz: Path) -> list[str]:
    return sorted(
        str(p.relative_to(SRC)).replace("\\", "/")
        for p in raiz.rglob("*.py")
        if patron.search(p.read_text(encoding="utf-8"))
    )


def test_core_no_importa_orquestador_proveedor_ni_cli() -> None:
    """ADR-0001: core/ corre sin langgraph, sin anthropic y sin CLI."""
    culpables = _culpables(_PROHIBIDOS_EXTERNOS, SRC / "core")
    assert not culpables, (
        f"core/ importa un paquete prohibido en: {culpables} — core es "
        "determinista puro; la orquestación va en graph/, el proveedor en llm/"
    )


def test_core_no_importa_capas_de_arriba() -> None:
    """La dirección de dependencias es core ← llm/graph/service/cli, nunca al
    revés: un import de vuelta convierte el grafo de capas en un ovillo."""
    culpables = _culpables(_PROHIBIDOS_INTERNOS, SRC / "core")
    assert not culpables, (
        f"core/ importa una capa de arriba en: {culpables}"
    )


def test_llm_no_importa_langgraph() -> None:
    """llm/ son los runners por fase: los orquesta graph/, no al revés."""
    patron = re.compile(
        r"^\s*(?:from|import)\s+(?:langgraph\b|sas_migrator\.graph\b)", re.MULTILINE
    )
    culpables = _culpables(patron, SRC / "llm")
    assert not culpables, f"llm/ importa el orquestador en: {culpables}"
