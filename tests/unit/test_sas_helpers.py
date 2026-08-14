"""Helpers SAS inyectables: fidelidad a la doc oficial y detección de uso.

Los snippets de ``SAS_HELPERS`` son el código que corre en el notebook
entregado, así que acá se ejecutan tal cual (``exec``) y se validan contra los
ejemplos NUMÉRICOS de la documentación de SAS — no contra una reimplementación
paralela que podría compartir el mismo error.
"""

from __future__ import annotations

import pytest

from sas_migrator.core.assembly.sas_helpers import SAS_HELPERS, helpers_usados


@pytest.fixture(scope="module")
def ns() -> dict:
    espacio: dict = {}
    for src in SAS_HELPERS.values():
        exec(src, espacio)  # el snippet exacto que se inyecta en el notebook
    return espacio


# ── SPEDIS: ejemplos de la doc de SAS (tabla de costos oficial) ─────────────

@pytest.mark.parametrize(
    ("query", "keyword", "esperado"),
    [
        ("fuzzy", "fuzzy", 0),    # match
        ("fuzy", "fuzzy", 6),     # singlet 25 // 4
        ("fuuzzy", "fuzzy", 8),   # doublet 50 // 6
        ("fzuzy", "fuzzy", 10),   # swap 50 // 5
        ("fuzzys", "fuzzy", 5),   # append 35 // 6
        ("fuzz", "fuzzy", 12),    # truncate 50 // 4
    ],
)
def test_spedis_ejemplos_de_la_doc(ns: dict, query: str, keyword: str, esperado: int) -> None:
    assert ns["_spedis"](query, keyword) == esperado


def test_spedis_es_asimetrica(ns: dict) -> None:
    """SPEDIS(q, k) != SPEDIS(k, q): borrar al final (50) vs append (35)."""
    assert ns["_spedis"]("fuzzy", "fuzzys") == 10
    assert ns["_spedis"]("fuzzys", "fuzzy") == 5


def test_spedis_entradas_degeneradas(ns: dict) -> None:
    assert ns["_spedis"](None, "x") is None
    assert ns["_spedis"]("x", float("nan")) is None
    assert ns["_spedis"]("", "") == 0
    assert ns["_spedis"]("", "abc") is None
    # Blancos finales se recortan, como en SAS.
    assert ns["_spedis"]("fuzzy  ", "fuzzy") == 0


# ── SOUNDEX: variante Knuth de SAS (largo variable, sin ceros) ──────────────

@pytest.mark.parametrize(
    ("texto", "esperado"),
    [
        ("Paul", "P4"),        # vocales separan, no rellena a 4
        ("Pfister", "P236"),   # P y F comparten código: la F no se emite
        ("Tymczak", "T522"),   # Y separa; CZ colapsa en un solo 2
        ("Ashcraft", "A2613"), # la H no separa (S y C colapsan) y NO se trunca a 4
        ("herman", "H655"),
    ],
)
def test_soundex_variante_knuth(ns: dict, texto: str, esperado: str) -> None:
    assert ns["_soundex"](texto) == esperado


def test_soundex_entradas_degeneradas(ns: dict) -> None:
    assert ns["_soundex"](None) == ""
    assert ns["_soundex"](float("nan")) == ""
    assert ns["_soundex"]("123 - !") == ""
    assert ns["_soundex"]("robert") == ns["_soundex"]("RoBeRt")


# ── Detección de uso (qué inyecta el ensamblador) ───────────────────────────

def test_helpers_usados_detecta_por_ast_no_por_texto() -> None:
    assert helpers_usados(['df["s"] = df["n"].apply(_soundex)\n']) == ["_soundex"]
    # Un comentario o un string que lo mencionan no cuentan.
    assert helpers_usados(["# usar _soundex aca\nx = 1\n"]) == []
    assert helpers_usados(['msg = "_spedis pendiente"\n']) == []
    # Celda que no parsea: la reporta el chequeo de sintaxis, no este.
    assert helpers_usados(["def def def\n"]) == []


def test_helpers_usados_orden_estable_del_catalogo() -> None:
    celdas = [
        'd = _spedis(a, b)\n',
        's = _soundex(x)\n',
    ]
    assert helpers_usados(celdas) == ["_soundex", "_spedis"]
