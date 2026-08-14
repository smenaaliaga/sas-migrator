"""Tests del audit de traducción: los nodos ignorados por el usuario no
bloquean la cobertura, y los no ignorados sin mapping sí."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import sas_migrator.core.audit as audit


def _write_state(tmp_path: Path, *, ignored: list[str]) -> None:
    state = tmp_path / "state"
    (state / "nodes").mkdir(parents=True)
    output = tmp_path / "output"
    output.mkdir()

    nodes = [
        {"id": "CodeTask-1", "label": "Carga datos"},
        {"id": "CodeTask-2", "label": "Nodo excluido"},
    ]
    (state / "nodes_index.json").write_text(
        json.dumps({"nodes": nodes}), encoding="utf-8"
    )
    for n in nodes:
        (state / "nodes" / f"{n['id']}.json").write_text(
            json.dumps({"id": n["id"], "code": "proc sort data=a; by x; run;"}),
            encoding="utf-8",
        )

    notebook = {
        "cells": [
            {"cell_type": "markdown", "source": ["## Carga datos\n"]},
            {"cell_type": "code", "source": ["df = df.sort_values('x')\n"]},
        ]
    }
    (output / "NB-01_test.ipynb").write_text(json.dumps(notebook), encoding="utf-8")

    mapping = {
        "mappings": [
            {
                "node_id": "CodeTask-1",
                "node_label": "Carga datos",
                "notebook_path": "output/NB-01_test.ipynb",
                "cell_index": 1,
            }
        ]
    }
    (state / "sas_python_mapping.json").write_text(json.dumps(mapping), encoding="utf-8")

    if ignored:
        (state / "ignored_nodes.yaml").write_text(
            "ignored_nodes:\n" + "".join(f"  - {nid}\n" for nid in ignored),
            encoding="utf-8",
        )


def _run_audit(tmp_path: Path, monkeypatch) -> dict:
    monkeypatch.chdir(tmp_path)
    sys_argv = sys.argv
    try:
        sys.argv = ["audit_node_translation.py", "--state-dir", "state", "--output-dir", "output"]
        audit.main()
    finally:
        sys.argv = sys_argv
    return json.loads(
        (tmp_path / "state" / "node_translation_audit.json").read_text(encoding="utf-8")
    )


def test_ignored_node_does_not_block_coverage(tmp_path, monkeypatch):
    _write_state(tmp_path, ignored=["CodeTask-2"])
    report = _run_audit(tmp_path, monkeypatch)

    assert report["summary"]["missing_mapping_count"] == 0
    assert report["summary"]["ignored_count"] == 1
    assert report["summary"]["nodes_in_scope"] == 1
    assert report["ignored_nodes"] == ["CodeTask-2"]


def test_unignored_node_without_mapping_blocks_coverage(tmp_path, monkeypatch):
    _write_state(tmp_path, ignored=[])
    report = _run_audit(tmp_path, monkeypatch)

    assert report["summary"]["missing_mapping_count"] == 1
    assert any(
        i["node_id"] == "CodeTask-2" and i["category"] == "coverage"
        for i in report["issues"]
    )


# ── Semántica de escritura: espejo del SAS, no invención ────────────────────

def _write_pair(tmp_path: Path, sas_code: str, py_source: str) -> None:
    state = tmp_path / "state"
    (state / "nodes").mkdir(parents=True)
    output = tmp_path / "output"
    output.mkdir()
    (state / "nodes_index.json").write_text(
        json.dumps({"nodes": [{"id": "CT-1", "label": "Escritura"}]}), encoding="utf-8"
    )
    (state / "nodes" / "CT-1.json").write_text(
        json.dumps({"id": "CT-1", "code": sas_code}), encoding="utf-8"
    )
    notebook = {
        "cells": [
            {"cell_type": "markdown", "source": ["## Escritura\n"]},
            {"cell_type": "code", "source": [py_source]},
        ]
    }
    (output / "NB-01_w.ipynb").write_text(json.dumps(notebook), encoding="utf-8")
    (state / "sas_python_mapping.json").write_text(json.dumps({"mappings": [{
        "node_id": "CT-1", "node_label": "Escritura",
        "notebook_path": "output/NB-01_w.ipynb", "cell_index": 1,
    }]}), encoding="utf-8")


def _semantic_details(tmp_path, monkeypatch) -> list[str]:
    report = _run_audit(tmp_path, monkeypatch)
    return [i["detail"] for i in report["issues"] if i["category"] == "semantic"]


def test_sas_append_with_invented_delete_is_high(tmp_path, monkeypatch):
    _write_pair(
        tmp_path,
        "proc append base=tablas.bd data=work.nuevo force; run;",
        "with engine.begin() as c:\n"
        "    c.execute(text('DELETE FROM dbo.BD'))\n"
        "nuevo.to_sql('BD', engine, if_exists='append', index=False)\n",
    )
    details = _semantic_details(tmp_path, monkeypatch)
    assert any("ACUMULA" in d for d in details), details


def test_reescritura_en_sitio_no_es_delete_inventado(tmp_path, monkeypatch):
    """`DATA tablas.BD (COMPRESS=YES); SET tablas.BD;` se traduce copiando a una
    #tmp, borrando y reinsertando: la tabla queda con las mismas filas. Sin esta
    excepción, S2_05_Ptmos bloqueaba el gate 6 de Síntesis_M_CR18 con dos HIGH
    por un DELETE que no borra nada."""
    _write_pair(
        tmp_path,
        "DATA tablas.BD (COMPRESS=YES); SET tablas.BD; RUN;\n"
        "proc append base=tablas.bd data=work.nuevo force; run;",
        "c.execute(text('SELECT * INTO #bd_comp FROM TABLAS.dbo.BD'))\n"
        "c.execute(text('DELETE FROM TABLAS.dbo.BD'))\n"
        "c.execute(text('INSERT INTO TABLAS.dbo.BD SELECT * FROM #bd_comp'))\n",
    )
    assert _semantic_details(tmp_path, monkeypatch) == []


def test_delete_suelto_junto_a_una_reescritura_sigue_marcado(tmp_path, monkeypatch):
    """La excepción exige el viaje de ida y vuelta para TODAS las tablas
    borradas: un DELETE sobre otra tabla vuelve a marcar el nodo."""
    _write_pair(
        tmp_path,
        "DATA tablas.BD (COMPRESS=YES); SET tablas.BD; RUN;\n"
        "proc append base=tablas.bd data=work.nuevo force; run;",
        "c.execute(text('SELECT * INTO #bd_comp FROM TABLAS.dbo.BD'))\n"
        "c.execute(text('DELETE FROM TABLAS.dbo.BD'))\n"
        "c.execute(text('INSERT INTO TABLAS.dbo.BD SELECT * FROM #bd_comp'))\n"
        "c.execute(text('DELETE FROM TABLAS.dbo.RESUMEN'))\n",
    )
    details = _semantic_details(tmp_path, monkeypatch)
    assert any("ACUMULA" in d for d in details), details


def test_un_comentario_que_menciona_delete_from_no_es_un_delete(tmp_path, monkeypatch):
    """El paso que la traducción decide NO hacer se documenta en un comentario,
    y ahí la frase «DELETE FROM» aparece escrita. La semántica de escritura se
    lee sobre el código, no sobre la prosa."""
    _write_pair(
        tmp_path,
        "proc append base=tablas.bd data=work.nuevo force; run;",
        "# el DELETE FROM que replicaba el COMPRESS del SAS no se traduce: vaciaba\n"
        "# la tabla si la celda se cortaba a la mitad\n"
        "nuevo.to_sql('BD', engine, if_exists='append', index=False)\n",
    )
    assert _semantic_details(tmp_path, monkeypatch) == []


def test_sas_append_translated_as_append_is_clean(tmp_path, monkeypatch):
    _write_pair(
        tmp_path,
        "proc append base=tablas.bd data=work.nuevo force; run;",
        "nuevo.to_sql('BD', engine, if_exists='append', index=False)\n",
    )
    assert _semantic_details(tmp_path, monkeypatch) == []


def test_sas_replace_translated_as_bare_append_is_flagged(tmp_path, monkeypatch):
    _write_pair(
        tmp_path,
        "proc sql; create table tablas.resumen as select * from work.r; quit;",
        "r.to_sql('RESUMEN', engine, if_exists='append', index=False)\n",
    )
    details = _semantic_details(tmp_path, monkeypatch)
    assert any("REEMPLAZA" in d for d in details), details


def test_sas_replace_translated_as_delete_plus_append_is_clean(tmp_path, monkeypatch):
    _write_pair(
        tmp_path,
        "proc sql; create table tablas.resumen as select * from work.r; quit;",
        "with engine.begin() as c:\n"
        "    c.execute(text('DELETE FROM dbo.RESUMEN'))\n"
        "r.to_sql('RESUMEN', engine, if_exists='append', index=False)\n",
    )
    assert _semantic_details(tmp_path, monkeypatch) == []


# ── endpoint inferido del SAS: el traductor no puede cambiarlo ───────────────

_SAS_HTTP = (
    'FILENAME resp TEMP;\n'
    'PROC HTTP URL = "https://api.cliente.cl/ws?serie=X" METHOD = "get" OUT = resp; RUN;'
)


def test_http_to_same_host_is_clean(tmp_path, monkeypatch):
    _write_pair(
        tmp_path,
        _SAS_HTTP,
        'r = requests.get("https://api.cliente.cl/ws", params={"serie": "X"})\n',
    )
    assert _semantic_details(tmp_path, monkeypatch) == []


def test_http_to_other_host_is_flagged_without_any_config(tmp_path, monkeypatch):
    """El host sale del URL= del propio nodo: no hay nada que declarar."""
    _write_pair(
        tmp_path,
        _SAS_HTTP,
        'r = requests.get("https://otro.endpoint.com/v2", params={"serie": "X"})\n',
    )
    details = _semantic_details(tmp_path, monkeypatch)
    assert any("api.cliente.cl" in d and "endpoint" in d for d in details), details


def test_macro_built_url_infers_no_host(tmp_path, monkeypatch):
    """Sin host literal no se infiere nada: mejor callar que dar un falso positivo."""
    _write_pair(
        tmp_path,
        'PROC HTTP URL = "&base./ws?serie=X" METHOD = "get" OUT = resp; RUN;',
        'r = requests.get(f"{BASE}/ws", params={"serie": "X"})\n',
    )
    assert _semantic_details(tmp_path, monkeypatch) == []


def test_extract_http_hosts_reads_url_from_sas() -> None:
    assert audit.extract_http_hosts(_SAS_HTTP) == ["api.cliente.cl"]
    assert audit.extract_http_hosts('FILENAME f URL "https://a.cl:443/x";') == ["a.cl"]
    assert audit.extract_http_hosts('PROC HTTP URL="&base./x";') == []


def test_extract_dest_tables_ignores_work() -> None:
    code = (
        "proc append base=tablas.pib data=work.nuevo; run;\n"
        "proc sql; create table work.tmp as select * from x; quit;"
    )
    assert audit.extract_dest_tables(code) == ["tablas.pib"]


# ── la API reemplazada por un SELECT de la tabla que ella misma puebla ───────

_SAS_HTTP_TO_TABLE = (
    'PROC HTTP URL = "https://api.cliente.cl/ws?serie=X" METHOD = "get" OUT = resp; RUN;\n'
    "PROC APPEND BASE = tablas.pib DATA = work.serie FORCE; RUN;"
)


def test_http_replaced_by_read_of_own_destination_is_flagged(tmp_path, monkeypatch):
    _write_pair(
        tmp_path,
        _SAS_HTTP_TO_TABLE,
        'df = pd.read_sql("SELECT * FROM dbo.PIB", engine)\n',
    )
    details = _semantic_details(tmp_path, monkeypatch)
    assert any("tablas.pib" in d and "populates" in d for d in details), details


def test_http_kept_while_writing_its_table_is_clean(tmp_path, monkeypatch):
    _write_pair(
        tmp_path,
        _SAS_HTTP_TO_TABLE,
        'r = requests.get("https://api.cliente.cl/ws", params={"serie": "X"})\n'
        'serie.to_sql("PIB", engine, if_exists="append", index=False)\n',
    )
    assert _semantic_details(tmp_path, monkeypatch) == []


# ── B4c mode=sdk: la exención de host y su regla compensatoria ───────────────

def _write_api_connections(tmp_path: Path, *, mode: str, package: str = "") -> None:
    (tmp_path / "state" / "api_connections.yaml").write_text(
        "connections:\n"
        "  - host: api.cliente.cl\n"
        f"    mode: {mode}\n"
        + (f"    package: {package}\n" if package else ""),
        encoding="utf-8",
    )


def test_sdk_mode_with_package_used_is_clean(tmp_path, monkeypatch):
    """FP curado: el usuario eligió SDK y la traducción lo usa — 0 hallazgos,
    aunque el host del SAS no aparezca en el Python (el SDK encapsula la URL)."""
    _write_pair(
        tmp_path,
        _SAS_HTTP,
        "cliente = clienteapi.Session()\nserie = cliente.get_series('X')\n",
    )
    _write_api_connections(tmp_path, mode="sdk", package="clienteapi")
    assert _semantic_details(tmp_path, monkeypatch) == []


def test_sdk_mode_with_package_missing_is_medium(tmp_path, monkeypatch):
    """Declaró SDK pero la traducción no usa el paquete: medium visible, no high."""
    _write_pair(
        tmp_path,
        _SAS_HTTP,
        'r = requests.get("https://otro.endpoint.com/v2", params={"serie": "X"})\n',
    )
    _write_api_connections(tmp_path, mode="sdk", package="clienteapi")
    report = _run_audit(tmp_path, monkeypatch)
    semantic = [i for i in report["issues"] if i["category"] == "semantic"]
    assert len(semantic) == 1, semantic
    assert semantic[0]["severity"] == "medium"
    assert "clienteapi" in semantic[0]["detail"]


def test_http_mode_still_requires_same_host(tmp_path, monkeypatch):
    """mode=http NO exime: el endpoint cambiado se sigue marcando high."""
    _write_pair(
        tmp_path,
        _SAS_HTTP,
        'r = requests.get("https://otro.endpoint.com/v2", params={"serie": "X"})\n',
    )
    _write_api_connections(tmp_path, mode="http")
    details = _semantic_details(tmp_path, monkeypatch)
    assert any("api.cliente.cl" in d and "endpoint" in d for d in details), details


# ── Categorías tipadas y nodos degradados ───────────────────────────────────

def test_toda_categoria_emitida_es_miembro_del_enum(tmp_path, monkeypatch):
    """Blinda el drift que rompió la corrida Síntesis_M_CR18.

    `Issue.category` era `str`, así que "verification" se coló sin estar en
    `NodeTranslationIssueCategory`. El gate valida el artefacto contra el JSON
    Schema generado DESDE ese enum: cada veredicto `revise` del verificador
    producía un issue inválido y tumbaba la fase 6 entera.
    """
    import re

    from sas_migrator.core.models.validation import NodeTranslationIssueCategory

    fuente = Path(audit.__file__).read_text(encoding="utf-8")
    usados = set(re.findall(r"\bCat\.([A-Z_]+)\b", fuente))
    assert usados, "el audit dejó de usar el enum tipado"
    assert usados <= {c.name for c in NodeTranslationIssueCategory}
    # y ningún call site quedó con la categoría como string suelto
    assert not re.search(r"category=\"", fuente)


def test_nodo_degradado_bloquea_el_gate_con_su_propia_senal(tmp_path, monkeypatch):
    """El nodo degradado tiene mapping, así que ya no hay `missing_mapping`.

    Esa era la "doble señal" de ADR-0006 §2: sin reemplazarla, emitir el nodo
    haría que el gate dejara de bloquear — silencio, justo lo contrario del
    objetivo. La reemplaza un issue `degraded` de severidad high.
    """
    _write_pair(tmp_path, "proc sort data=a; by x; run;", "df = df.sort_values('x')\n")
    mapping_path = tmp_path / "state" / "sas_python_mapping.json"
    doc = json.loads(mapping_path.read_text(encoding="utf-8"))
    doc["mappings"][0]["degraded"] = True
    doc["mappings"][0]["degraded_reason"] = "undefined_name: usa 1 nombre(s)…"
    mapping_path.write_text(json.dumps(doc), encoding="utf-8")

    report = _run_audit(tmp_path, monkeypatch)
    degradados = [i for i in report["issues"] if i["category"] == "degraded"]
    assert len(degradados) == 1
    assert degradados[0]["severity"] == "high"
    assert "undefined_name" in degradados[0]["detail"]
    assert report["summary"]["missing_mapping_count"] == 0
    assert report["summary"]["issues_by_severity"]["high"] >= 1


def test_las_heuristicas_semanticas_no_leen_el_markdown(tmp_path, monkeypatch):
    """La etiqueta de confianza dice "SAS: PROC COMPARE" — es prosa, no código.

    Correr las heurísticas sobre el markdown dejaba que un banner diera por
    cubierto un chequeo que el Python no cubre.
    """
    _write_pair(
        tmp_path,
        "proc compare base=a compare=b; run;",
        "resumen = a.shape\n",  # no compara nada
    )
    nb_path = tmp_path / "output" / "NB-01_w.ipynb"
    nb = json.loads(nb_path.read_text(encoding="utf-8"))
    nb["cells"][0]["source"] = ["## Escritura\n\n*confianza: low · SAS: PROC COMPARE*"]
    nb_path.write_text(json.dumps(nb), encoding="utf-8")

    details = _semantic_details(tmp_path, monkeypatch)
    assert any("PROC COMPARE" in d for d in details), details
