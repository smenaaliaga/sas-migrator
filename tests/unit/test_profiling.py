"""Tests del perfilado de `input/data/` — qué entra y qué no.

La lista de archivos a perfilar es la frontera de la migración: lo que se
perfila llega a `file_mapping.json`, y de ahí a la entrevista. Un archivo que
no es un dato no se filtra aguas abajo (pidiéndole al matcher que lo descarte
y a la entrevista que lo explique): no se perfila.
"""

from __future__ import annotations

from pathlib import Path

from sas_migrator.core.profiling import (
    EXCEL_SUFFIXES,
    PROFILABLE_SUFFIXES,
    data_files,
    profile_file,
)


def _touch(*paths: Path) -> None:
    for p in paths:
        p.write_text("a,b\n1,2\n", encoding="utf-8")


def test_el_gitkeep_no_se_perfila(tmp_path: Path) -> None:
    """`init` escribe ese marcador para que la carpeta sobreviva un commit.

    Es infraestructura del workspace, no un dato de la migración: perfilarlo lo
    convertía en un match de confianza 0.0 que el usuario tenía que ver.
    """
    _touch(tmp_path / "ventas.csv")
    (tmp_path / ".gitkeep").write_text("", encoding="utf-8")

    assert [f.name for f in data_files(tmp_path)] == ["ventas.csv"]


def test_los_temporales_de_excel_no_se_perfilan(tmp_path: Path) -> None:
    """`~$libro.xlsx` es el lock que Excel deja mientras el archivo está abierto:
    tiene extensión de dato pero no es el dato."""
    _touch(tmp_path / "libro.xlsx", tmp_path / "~$libro.xlsx")

    assert [f.name for f in data_files(tmp_path)] == ["libro.xlsx"]


def test_el_excel_binario_se_perfila(tmp_path: Path) -> None:
    """`.xlsb` es el formato de los libros que importa la migración de Gobierno.

    Sin esto el archivo no llegaba ni a `file_mapping.json`: quedaba fuera de la
    migración sin que nadie lo dijera.
    """
    _touch(tmp_path / "check_tcons.xlsb")

    assert ".xlsb" in PROFILABLE_SUFFIXES and ".xlsb" in EXCEL_SUFFIXES
    assert [f.name for f in data_files(tmp_path)] == ["check_tcons.xlsb"]


def test_un_xlsb_ilegible_no_rompe_el_perfilado(tmp_path: Path) -> None:
    """Pandas no infiere el engine de un binario: el `.xlsb` va con `engine=`
    explícito y, si algo falla, degrada a un artifact en vez de cortar la fase."""
    malo = tmp_path / "roto.xlsb"
    _touch(malo)  # texto plano con extensión .xlsb

    profile = profile_file(malo)

    assert profile["file_type"] == "xlsb"
    assert [a["artifact_type"] for a in profile["artifacts"]] == ["other"]


def test_solo_extensiones_de_datos_y_en_orden_estable(tmp_path: Path) -> None:
    _touch(
        tmp_path / "b.CSV",  # la extensión se compara en minúsculas
        tmp_path / "a.parquet",
        tmp_path / "notas.docx",
    )
    (tmp_path / "sub").mkdir()
    _touch(tmp_path / "sub" / "c.csv")

    assert [f.name for f in data_files(tmp_path)] == ["a.parquet", "b.CSV"]
    assert [f.name for f in data_files(tmp_path, recursive=True)] == [
        "a.parquet",
        "b.CSV",
        "c.csv",
    ]
