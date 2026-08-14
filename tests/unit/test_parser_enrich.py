"""Integración del parser v2 al pipeline: placement en nodes_index sobre el
.egp sintético completo.
"""

from __future__ import annotations

import json
from pathlib import Path

from sas_migrator.core.parser.enrich import enrich_state
from sas_migrator.graph.builder import build_graph, initial_state
from sas_migrator.testing.egp_builder import build_egp


def _run(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    (ws / "input" / "egp").mkdir(parents=True)
    (ws / "input" / "data").mkdir()
    (ws / "input" / "docs").mkdir()
    egp = build_egp(ws / "input" / "egp" / "demo.egp")
    result = build_graph().invoke(initial_state(ws, egp))
    assert result["done"] is True
    return ws


def test_every_index_node_has_placement_with_evidence(tmp_path: Path) -> None:
    ws = _run(tmp_path)
    index = json.loads((ws / "state" / "nodes_index.json").read_text(encoding="utf-8"))
    for node in index["nodes"]:
        assert node.get("placement") in (
            "sql_passthrough", "sql_pushdown", "pandas", "hybrid", "ambiguous", "utility",
        ), f"nodo {node['id']} sin placement"
        assert node.get("placement_reasons"), f"nodo {node['id']} sin evidencia"


def test_parser_v2_recovers_create_table_output(tmp_path: Path) -> None:
    """CodeTask-1 del .egp sintético crea WORK.VENTAS_AGG vía CREATE TABLE —
    invisible para el regex del v1, recuperado por el parser v2 (la vista v2
    es la única fuente de inputs/outputs de los nodos)."""
    ws = _run(tmp_path)
    graph = json.loads((ws / "state" / "flow_graph.json").read_text(encoding="utf-8"))
    task1 = next(n for n in graph["nodes"] if n["id"] == "CodeTask-1")
    assert "WORK.VENTAS_AGG" in task1["outputs"]


def test_enrich_uses_custom_db_engines_from_project_config(tmp_path: Path) -> None:
    """Un engine custom declarado en project_config.yaml (parser.extra_db_engines)
    debe confirmar el libref como BD sin tocar código del migrador."""
    ws = tmp_path / "ws"
    state = ws / "state"
    (state / "nodes").mkdir(parents=True)
    node = {
        "id": "CodeTask-9",
        "label": "Carga",
        "code": (
            "libname cli miengine server=x; proc sql; "
            "create table cli.r as select * from cli.v; quit;"
        ),
    }
    (state / "nodes" / "CodeTask-9.json").write_text(json.dumps(node), encoding="utf-8")
    (state / "nodes_index.json").write_text(
        json.dumps({"nodes": [{"id": "CodeTask-9"}]}), encoding="utf-8"
    )
    (ws / "project_config.yaml").write_text(
        "parser:\n  extra_db_engines: [miengine]\n", encoding="utf-8"
    )

    enrich_state(state)

    idx = json.loads((state / "nodes_index.json").read_text(encoding="utf-8"))
    assert idx["nodes"][0]["placement"] == "sql_pushdown"


def test_las_opciones_del_proc_import_llegan_al_indice(tmp_path: Path) -> None:
    """El nodo que importa un Excel deja sus opciones en nodes_index.json; el
    que no importa nada no agrega la clave (el índice lo lee todo el pipeline)."""
    ws = tmp_path / "ws"
    state = ws / "state"
    (state / "nodes").mkdir(parents=True)
    nodes = [
        {"id": "CodeTask-IMP", "label": "Importa",
         "code": ("proc import datafile='\\\\FS\\CHECK_TCONS.xlsb' out=work.t "
                  "dbms=excelcs replace; sheet='TCONS'; run;")},
        {"id": "CodeTask-SIN", "label": "Sin import",
         "code": "data work.b; set work.t; run;"},
    ]
    for n in nodes:
        (state / "nodes" / f"{n['id']}.json").write_text(json.dumps(n), encoding="utf-8")
    (state / "nodes_index.json").write_text(
        json.dumps({"nodes": [{"id": n["id"]} for n in nodes]}), encoding="utf-8"
    )

    enrich_state(state)

    by_id = {n["id"]: n for n in
             json.loads((state / "nodes_index.json").read_text(encoding="utf-8"))["nodes"]}
    imports = by_id["CodeTask-IMP"]["file_imports"]
    assert len(imports) == 1
    assert imports[0]["sheet"] == "TCONS" and imports[0]["dbms"] == "EXCELCS"
    assert imports[0]["path"] == "\\\\FS\\CHECK_TCONS.xlsb"
    assert "file_imports" not in by_id["CodeTask-SIN"]


def test_synthetic_placements_route_unconfirmed_librefs_to_interview(tmp_path: Path) -> None:
    """Comportamiento diseñado sobre el .egp sintético:

    - CodeTask-1 y Query-1 leen del libref SRC, que no tiene LIBNAME en ningún
      nodo → ``ambiguous`` (va a entrevista B4b; el placement no se adivina).
    - CodeTask-2 solo toca WORK → ``pandas`` (localidad SAS replicada).
    """
    ws = _run(tmp_path)
    index = json.loads((ws / "state" / "nodes_index.json").read_text(encoding="utf-8"))
    by_id = {n["id"]: n for n in index["nodes"]}

    assert by_id["CodeTask-2"]["placement"] == "pandas"
    for nid in ("CodeTask-1", "Query-1"):
        node = by_id[nid]
        assert node["placement"] == "ambiguous", f"{nid}: {node['placement']}"
        assert any("SRC" in r for r in node["placement_reasons"]), (
            "la evidencia debe nombrar el libref sin confirmar"
        )


def test_enrich_consume_los_prefijos_resueltos_por_b4b(tmp_path: Path) -> None:
    """Re-correr enrich DESPUÉS de la entrevista no degrada el índice: los
    prefijos de placement_decisions.yaml valen tanto como un LIBNAME. Sin esto,
    un prefijo que solo el usuario conoce como BD (GOBGENER sin LIBNAME en el
    .egp) dejaba sql_pushdown inalcanzable con default_target: sql, y los
    placement_segments decían "librefs sin confirmar" para siempre."""
    ws = _run(tmp_path)
    state = ws / "state"
    (state / "placement_decisions.yaml").write_text(
        "decisions: []\nconfirmed_prefixes: [SRC]\nnoise_prefixes: []\nexcel_prefixes: []\n",
        encoding="utf-8",
    )

    enrich_state(state)

    index = json.loads((state / "nodes_index.json").read_text(encoding="utf-8"))
    by_id = {n["id"]: n for n in index["nodes"]}
    # SRC confirmado + default_target sql (el default): WORK es tabla temporal
    # del server y ambos nodos son SQL puro → pushdown, también por bloque.
    for nid in ("CodeTask-1", "Query-1"):
        assert by_id[nid]["placement"] == "sql_pushdown", by_id[nid]["placement_reasons"]
        assert all(
            s["placement"] != "ambiguous"
            for s in by_id[nid].get("placement_segments", [])
        )

    # Y si el usuario dijo "ruta de archivos", tampoco queda ambiguous: pandas.
    (state / "placement_decisions.yaml").write_text(
        "decisions: []\nconfirmed_prefixes: []\nnoise_prefixes: [SRC]\nexcel_prefixes: []\n",
        encoding="utf-8",
    )
    enrich_state(state)
    index = json.loads((state / "nodes_index.json").read_text(encoding="utf-8"))
    by_id = {n["id"]: n for n in index["nodes"]}
    assert by_id["CodeTask-1"]["placement"] == "pandas"


def test_enrich_honra_temp_table_strategy_y_overrides(tmp_path: Path) -> None:
    """B4d:temp-tables en el índice: dataframe devuelve WORK a memoria (los
    nodos que mezclan BD+WORK dejan de ser pushdown) y un override por nodo
    gana sobre el global — sin re-preguntar nada."""
    ws = _run(tmp_path)
    state = ws / "state"

    (state / "placement_decisions.yaml").write_text(
        "decisions: []\nconfirmed_prefixes: [SRC]\nnoise_prefixes: []\n"
        "excel_prefixes: []\ntemp_table_strategy: dataframe\n",
        encoding="utf-8",
    )
    resumen = enrich_state(state)
    assert resumen["temp_table_strategy"] == "dataframe"
    index = json.loads((state / "nodes_index.json").read_text(encoding="utf-8"))
    by_id = {n["id"]: n for n in index["nodes"]}
    # CodeTask-1 mezcla SRC (BD) con WORK: con WORK en memoria ya no es
    # pushdown entero.
    assert by_id["CodeTask-1"]["placement"] != "sql_pushdown"

    # Override por nodo: CodeTask-1 vuelve a session_sql aunque el global
    # diga dataframe.
    (state / "placement_decisions.yaml").write_text(
        "decisions: []\nconfirmed_prefixes: [SRC]\nnoise_prefixes: []\n"
        "excel_prefixes: []\ntemp_table_strategy: dataframe\n"
        "temp_table_overrides:\n"
        "  - {node_id: CodeTask-1, strategy: session_sql, reason: ''}\n",
        encoding="utf-8",
    )
    enrich_state(state)
    index = json.loads((state / "nodes_index.json").read_text(encoding="utf-8"))
    by_id = {n["id"]: n for n in index["nodes"]}
    assert by_id["CodeTask-1"]["placement"] == "sql_pushdown"
