"""Deriva docs ↔ código: lo que la documentación cita tiene que seguir siendo real.

COMO-FUNCIONA.md decía «5 tareas LLM» cuando eran 7, «313 tests» cuando eran
más del doble y «8 ADRs» cuando había 10 — la doc envejecía en silencio. La
regla ahora es doble: sin números volátiles en los docs, y los invariantes
que SÍ se citan (claves de config, prompts, ADRs) se verifican acá. Doc
desactualizada = build rojo, no una sorpresa seis semanas después.
"""

from __future__ import annotations

from pathlib import Path

RAIZ = Path(__file__).resolve().parents[2]
SRC = RAIZ / "src" / "sas_migrator"


def _como_funciona() -> str:
    return (RAIZ / "docs" / "COMO-FUNCIONA.md").read_text(encoding="utf-8")


def _arquitectura() -> str:
    return (RAIZ / "docs" / "ARQUITECTURA.md").read_text(encoding="utf-8")


def test_toda_clave_de_config_aparece_en_como_funciona() -> None:
    """La sección 11 promete «todas las claves del schema»: que sea verdad."""
    from sas_migrator.core.config import ProjectConfig

    doc = _como_funciona()
    cfg = ProjectConfig()
    faltantes = []
    for section in ProjectConfig.model_fields:
        sub = getattr(cfg, section)
        for key in type(sub).model_fields:
            if f"`{key}`" not in doc:
                faltantes.append(f"{section}.{key}")
    assert not faltantes, (
        f"clave(s) de config sin documentar en COMO-FUNCIONA.md §11: {faltantes}"
    )


def test_todo_prompt_del_paquete_aparece_en_como_funciona() -> None:
    doc = _como_funciona()
    prompts = sorted(p.name for p in (SRC / "llm" / "prompts").rglob("*.md"))
    assert prompts, "no se encontraron prompts en el paquete"
    faltantes = [n for n in prompts if n not in doc]
    assert not faltantes, (
        f"prompt(s) sin citar en COMO-FUNCIONA.md §5: {faltantes}"
    )


def test_todo_adr_esta_indexado_en_arquitectura() -> None:
    arq = _arquitectura()
    numeros = sorted(p.name.split("-", 1)[0] for p in (RAIZ / "docs" / "adr").glob("*.md"))
    assert numeros, "no se encontraron ADRs"
    faltantes = [n for n in numeros if n not in arq]
    assert not faltantes, (
        f"ADR(s) sin indexar en ARQUITECTURA.md §12: {faltantes}"
    )


def test_sin_conteos_volatiles_en_los_docs() -> None:
    """Un «~460 tests» envejece el día que se mergea. Se citan invariantes,
    no conteos que cambian solos."""
    import re

    patron = re.compile(r"~?\d+\s+tests\b|\btests?\s*\(\d+\)")
    for nombre in ("COMO-FUNCIONA.md", "ARQUITECTURA.md"):
        texto = (RAIZ / "docs" / nombre).read_text(encoding="utf-8")
        hallado = patron.search(texto)
        assert hallado is None, f"{nombre} cita un conteo volátil: {hallado.group(0)!r}"
