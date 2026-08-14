"""Tests de los scripts deterministas de análisis e índices.

Los scripts viven en .github/skills/ y se cargan por ruta (no son parte del
paquete sas_migrator).
"""
from __future__ import annotations

import json

import pandas as pd
import pytest

import sas_migrator.core.analysis.analyze as ga
import sas_migrator.core.analysis.indexes as bi
import sas_migrator.core.validation.cascade as rv

# ── generate_analysis: detección de librefs ─────────────────────────────────

def test_db_librefs_excludes_sql_aliases_and_formats():
    code = """
    PROC SQL;
    CREATE TABLE GOBGENER.SALIDA AS
    SELECT T1.CAMPO, T2.OTRO FROM GOBGENER.EJECUCION T1
    LEFT JOIN WORK.TEMP T2 ON T1.ID = T2.ID;
    QUIT;
    FORMAT MONTO COMMAX12.2;
    """
    refs = ga.db_librefs_in_code(code)
    assert "GOBGENER.EJECUCION" in refs
    assert "GOBGENER.SALIDA" in refs
    assert not any(r.startswith("T1.") or r.startswith("T2.") for r in refs)
    assert not any(r.startswith("COMMAX") for r in refs)
    assert not any(r.startswith("WORK.") for r in refs)


def test_magic_numbers_only_when_repeated():
    nodes = {
        "n1": {"id": "n1", "code": "WHERE C = 5601"},
        "n2": {"id": "n2", "code": "WHERE C = 5601"},
        "n3": {"id": "n3", "code": "WHERE C = 5601 AND D = 777"},
    }
    magic = ga.find_repeated_magic_numbers(nodes, min_nodes=3)
    assert "5601" in magic and len(magic["5601"]) == 3
    assert "777" not in magic  # aparece en un solo nodo


def test_classification_priority_from_dag_not_labels():
    node = {
        "id": "sink-1", "label": "Nodo Cualquiera", "node_type": "PROC_SQL",
        "code": "PROC SQL; CREATE TABLE GOBGENER.FINAL AS SELECT * FROM GOBGENER.BASE; QUIT;" * 20,
        "inputs": ["GOBGENER.BASE"] * 6, "outputs": ["GOBGENER.FINAL"],
    }
    meta = ga.classify_node(node, sinks={"sink-1"})
    assert meta["migration_priority"] in ("critical", "high")


def test_evidence_is_deterministic(tmp_path):
    nodes = {
        f"n{i}": {"id": f"n{i}", "label": f"Nodo {i}", "node_type": "PROC_SQL",
                  "code": "CREATE TABLE GOBGENER.X AS SELECT CASE WHEN MES IN(1,2,3) THEN 1 ELSE 4 END AS TRIM FROM GOBGENER.EJECUCION WHERE ANO=&Year"}
        for i in range(6)
    }
    magic = ga.find_repeated_magic_numbers(nodes)
    ev1 = ga.build_evidence(nodes, [], magic)
    ev2 = ga.build_evidence(nodes, [], magic)
    ev1.pop("generated_at"); ev2.pop("generated_at")
    assert ev1 == ev2
    assert any(m["variable"] == "Year" and m["node_count"] == 6 for m in ev1["macro_variables"])
    assert any(d["libref"] == "GOBGENER" for d in ev1["db_dependencies"])


# ── generate_analysis: linaje (vista v2, nombres calificados) ────────────────

def test_build_lineage_matches_qualified_names_with_short_fallback():
    nodes = {
        "a": {"id": "a", "node_type": "PROC_SQL", "code": "",
              "inputs": [], "outputs": ["WORK.BASE", "GG.RESUMEN"]},
        "b": {"id": "b", "node_type": "DATA_STEP", "code": "",
              "inputs": ["WORK.BASE", "STAGE.RESUMEN"], "outputs": []},
    }
    fg = {"edges": [{"source": "a", "target": "b"}]}

    entries = ga.build_lineage(nodes, fg)
    by_src = {e["source_dataset"]: e for e in entries}

    # match primario por nombre calificado LIB.TABLA
    assert by_src["WORK.BASE"]["target_dataset"] == "WORK.BASE"
    # fallback por nombre corto cuando los librefs difieren
    assert by_src["GG.RESUMEN"]["target_dataset"] == "STAGE.RESUMEN"
    assert all(e["node_id"] == "b" for e in entries)
    assert all(e["transformation"] == "derive" for e in entries)


def test_build_lineage_qualified_names_do_not_collide_by_short_name():
    """Dos tablas distintas con el mismo nombre corto en librefs distintos NO
    deben cruzarse si el match calificado ya explicó la arista."""
    nodes = {
        "a": {"id": "a", "node_type": "PROC_SQL", "code": "",
              "inputs": [], "outputs": ["GG.VENTAS"]},
        "b": {"id": "b", "node_type": "PROC_SQL", "code": "",
              "inputs": ["GG.VENTAS", "WORK.VENTAS"], "outputs": []},
    }
    fg = {"edges": [{"source": "a", "target": "b"}]}

    entries = ga.build_lineage(nodes, fg)

    assert len(entries) == 1
    assert entries[0]["source_dataset"] == "GG.VENTAS"
    assert entries[0]["target_dataset"] == "GG.VENTAS"


def test_build_lineage_without_shared_datasets_emits_nothing():
    nodes = {
        "a": {"id": "a", "node_type": "PROC_SQL", "code": "",
              "inputs": [], "outputs": ["WORK.X"]},
        "b": {"id": "b", "node_type": "PROC_SQL", "code": "",
              "inputs": ["WORK.Y"], "outputs": []},
    }
    fg = {"edges": [{"source": "a", "target": "b"}]}
    assert ga.build_lineage(nodes, fg) == []


# ── build_indexes: topo_order ────────────────────────────────────────────────

def test_topo_order_respects_dependencies():
    edges = [{"source": "a", "target": "b"}, {"source": "b", "target": "c"}]
    order = bi.topo_order(["c", "b", "a"], edges)
    assert order["a"] < order["b"] < order["c"]


def test_topo_order_handles_cycles_without_crashing():
    edges = [{"source": "a", "target": "b"}, {"source": "b", "target": "a"}]
    order = bi.topo_order(["a", "b"], edges)
    assert set(order) == {"a", "b"}


def test_build_indexes_end_to_end(tmp_path):
    state = tmp_path / "state"
    (state / "nodes").mkdir(parents=True)
    node = {
        "id": "CodeTask-1", "label": "Carga Base", "pfd_id": "PFD-1",
        "pfd_label": "Flujo Uno", "node_type": "PROC_SQL",
        "code": "LIBNAME GG ODBC; CREATE TABLE GG.OUT AS SELECT * FROM GG.IN WHERE A=&Year;",
        "inputs": ["GG.IN"], "outputs": ["GG.OUT"],
        "metadata": {"classification": "transform", "complexity": "low",
                     "migration_priority": "medium"},
    }
    (state / "nodes" / "CodeTask-1.json").write_text(json.dumps(node), encoding="utf-8")
    (state / "flow_graph.json").write_text(json.dumps({"edges": []}), encoding="utf-8")

    bi.build(state)

    idx = json.loads((state / "nodes_index.json").read_text(encoding="utf-8"))
    assert idx["total_nodes"] == 1
    n = idx["nodes"][0]
    assert n["label"] == "Carga Base" and n["flags"]["has_db"] and n["flags"]["has_macro"]

    ev = json.loads((state / "db_evidence.json").read_text(encoding="utf-8"))
    gg = next(l for l in ev["librefs"] if l["libref"] == "GG")
    assert gg["source"] == "libname_statement" and gg["engine_hint"] == "ODBC"
    tables = {t["table"]: t["access"] for t in gg["tables"]}
    assert "IN" in tables and "OUT" in tables


def test_build_indexes_ignora_los_comentarios(tmp_path):
    """Caso real (Proc_Salidas_Gob_REV, nodo 5a-Check Analiticos Var_mod).

    Las secciones del script estaban numeradas en romanos —``/*IIi.PROPONE
    CLASIFICACIONES...*/``— y en mayúsculas eso calza ``LIBREF.TABLA``: el
    índice inventaba los librefs II, III y IV con una tabla PROPONE, y la
    entrevista los preguntaba como prefijos a confirmar.
    """
    state = tmp_path / "state"
    (state / "nodes").mkdir(parents=True)
    node = {
        "id": "CodeTask-1", "label": "Check Analiticos", "pfd_id": "PFD-1",
        "pfd_label": "Flujo Uno", "node_type": "PROC_SQL",
        "code": (
            "/*II.PROPONE CLASIFICACIONES PARA GORE (PARTIDA=88)*/\n"
            "/*IIi.PROPONE CLASIFICACIONES PARA RESTO DE ENTIDADES*/\n"
            "/*IV.PROPONE CLASIFICACIONES, FALTANTES DEL PASO ANTERIOR*/\n"
            "LIBNAME GG ODBC;\n"
            "PROC SQL; CREATE TABLE GG.OUT AS SELECT * FROM GG.IN; QUIT;\n"
            "* comentado: PROC IMPORT DATAFILE='x.xlsx' OUT=OTRO.TABLA;\n"
        ),
        "inputs": ["GG.IN"], "outputs": ["GG.OUT"],
        "metadata": {},
    }
    (state / "nodes" / "CodeTask-1.json").write_text(json.dumps(node), encoding="utf-8")
    (state / "flow_graph.json").write_text(json.dumps({"edges": []}), encoding="utf-8")

    bi.build(state)

    ev = json.loads((state / "db_evidence.json").read_text(encoding="utf-8"))
    fantasmas = {"II", "III", "IV", "OTRO"}
    assert not (fantasmas & {lr["libref"] for lr in ev["librefs"]})
    assert not (fantasmas & {p["prefix"] for p in ev["unverified_prefixes"]})
    assert {lr["libref"] for lr in ev["librefs"]} == {"GG"}

    idx = json.loads((state / "nodes_index.json").read_text(encoding="utf-8"))
    n = idx["nodes"][0]
    assert n["db_refs"] == ["GG.IN", "GG.OUT"]
    assert not n["flags"]["has_import_file"], "el PROC IMPORT está comentado"


# Caso real (Proc_Salidas_Gob_REV): el mismo PROC IMPORT de Excel copiado en 8
# nodos. BCCH es el dominio corporativo dentro del FQDN del file server, no un
# libref — pero `BCCH.LOCAL` calza el patrón LIBREF.TABLA.
IMPORT_EXCELCS = (
    'PROC IMPORT DATAFILE="\\\\FILESERVER\\VOLM\\GEM\\CHECK_TCONS.xlsb"\n'
    "DBMS=EXCELCS\n"
    "OUT= CHECK_TCONS_P replace;\n"
    'SHEET="TCONS";\n'
    'SERVER_NAME="SRVSPCFILES.BCCH.LOCAL";\n'
    'SERVERUSER="DCORREO\\&SYSUSERID";\n'
    'SERVERPASS="&Password_PASSWORD";\n'
    "RUN;\n"
    "PROC SQL; CREATE TABLE GG.SALIDA AS SELECT * FROM CHECK_TCONS_P; QUIT;\n"
)


def test_build_indexes_ignora_el_contenido_de_los_strings(tmp_path):
    """Un hostname citado no declara un libref."""
    state = tmp_path / "state"
    (state / "nodes").mkdir(parents=True)
    node = {
        "id": "CodeTask-1", "label": "6b-Clasif Nvas TCons_mod", "pfd_id": "PFD-1",
        "pfd_label": "Flujo Uno", "node_type": "IMPORT",
        "code": "LIBNAME GG ODBC;\n" + IMPORT_EXCELCS,
        "inputs": [], "outputs": ["GG.SALIDA"], "metadata": {},
    }
    (state / "nodes" / "CodeTask-1.json").write_text(json.dumps(node), encoding="utf-8")
    (state / "flow_graph.json").write_text(json.dumps({"edges": []}), encoding="utf-8")

    bi.build(state)

    ev = json.loads((state / "db_evidence.json").read_text(encoding="utf-8"))
    prefijos = {lr["libref"] for lr in ev["librefs"]} | {p["prefix"] for p in ev["unverified_prefixes"]}
    assert "BCCH" not in prefijos, "BCCH es un hostname, no un libref"
    assert prefijos == {"GG"}

    n = json.loads((state / "nodes_index.json").read_text(encoding="utf-8"))["nodes"][0]
    assert n["db_refs"] == ["GG.SALIDA"]
    # El PROC IMPORT sigue detectándose: lo que se ignora es lo que está citado,
    # no el statement que lo contiene.
    assert n["flags"]["has_import_file"]
    # Y `&Password_PASSWORD` sigue contando como macro var aunque viva dentro de
    # un string: en SAS las comillas dobles la resuelven. Es la regresión que
    # habría causado blanquear los strings para todos los detectores.
    assert n["flags"]["has_macro"]


def test_db_librefs_ignora_el_contenido_de_los_strings():
    refs = ga.db_librefs_in_code(IMPORT_EXCELCS)
    assert not any(r.startswith("BCCH.") for r in refs)
    assert refs == {"GG.SALIDA"}


def test_alias_de_join_implicito_no_es_libref():
    """El Query Builder de EG escribe el join como lista por comas: solo el
    primer alias sigue a FROM. Leyendo únicamente ese, `t2.ACTIVIDAD` pasaba por
    LIBREF.TABLA y B4b preguntaba por una base de datos llamada T2."""
    code = """
    PROC SQL;
    CREATE TABLE GOBGENER.SALIDA AS
    SELECT t1.C_PARTIDA, t2.ACTIVIDAD, t3.C_SCN
    FROM GOBGENER.EJECUCION t1, GOBGENER.CR18_T_SCN_2 t3, GOBGENER.CR18_APERTURA t2
    WHERE t3.ENTIDAD = t2.ENTIDAD AND t1.C_PARTIDA = t3.C_PARTIDA;
    QUIT;
    """
    refs = ga.db_librefs_in_code(code)
    assert refs == {"GOBGENER.SALIDA", "GOBGENER.EJECUCION",
                    "GOBGENER.CR18_T_SCN_2", "GOBGENER.CR18_APERTURA"}


def test_nombre_de_tabla_como_calificador_no_es_libref():
    """Sin alias, SAS deja calificar la columna con el NOMBRE de la tabla. Ese
    `EST_M.` es la tabla WORK que el propio nodo creó, no un libref."""
    code = """
    PROC SQL; CREATE TABLE EST_M AS SELECT * FROM GOBGENER.EST_EXP_MM;
    DELETE FROM EST_M
    WHERE EXISTS(SELECT 1 FROM GOBGENER.EST_EXP_MIXTAS_M
                 WHERE (C_CUENTA = EST_M.C_CUENTA AND ENTIDAD = EST_M.ENTIDAD));
    QUIT;
    """
    refs = ga.db_librefs_in_code(code)
    assert not any(r.startswith("EST_M.") for r in refs)
    assert "GOBGENER.EST_EXP_MIXTAS_M" in refs


def test_las_dos_implementaciones_de_librefs_coinciden():
    """`indexes.qualified_refs` y `analyze.db_librefs_in_code` responden la misma
    pregunta; dos respuestas distintas dejan al analista y al entrevistador con
    inventarios divergentes (está documentado en el docstring de ambas)."""
    from sas_migrator.core.parser.tokenizer import mask_noncode

    code = IMPORT_EXCELCS + (
        "LIBNAME GG ODBC;\n"
        "PROC SQL; SELECT T1.CAMPO FROM GOBGENER.EJECUCION T1; QUIT;\n"
        "/*IIi.PROPONE CLASIFICACIONES*/\n"
    )
    desde_indexes = {f"{lib}.{tab}" for lib, tab in bi.qualified_refs(mask_noncode(code).upper())}
    assert desde_indexes == ga.db_librefs_in_code(code)


def test_build_indexes_sin_nodos_es_runtime_error_no_systemexit(tmp_path):
    state = tmp_path / "state"
    (state / "nodes").mkdir(parents=True)
    with pytest.raises(RuntimeError, match="No hay nodos"):
        bi.build(state)


# ── run_validation: cascada con DataFrames sintéticos ───────────────────────

def test_cascade_pass():
    ref = pd.DataFrame({"AÑO": [2026, 2026], "MONTO": [1.0, 2.0]})
    gen = ref.copy()
    assert rv.compare_schemas(ref, gen)["passed"]
    assert rv.compare_row_count(ref, gen)["passed"]
    assert rv.compare_values(ref, gen)["passed"]
    assert rv.compare_aggregates(ref, gen)["passed"]


def test_cascade_detects_value_mismatch():
    ref = pd.DataFrame({"K": ["a", "b"], "MONTO": [1.0, 2.0]})
    gen = pd.DataFrame({"K": ["a", "b"], "MONTO": [1.0, 5.0]})
    result = rv.compare_values(ref, gen)
    assert not result["passed"]
    assert any(m["column"] == "MONTO" for m in result["mismatches"])


def test_cascade_detects_missing_column():
    ref = pd.DataFrame({"A": [1], "B": [2]})
    gen = pd.DataFrame({"A": [1]})
    result = rv.compare_schemas(ref, gen)
    assert not result["passed"] and result["missing_columns"] == ["B"]


def test_compare_values_nan_contra_nan_no_es_mismatch():
    """NaN != NaN en float crudo; la comparación no puede castigar un nulo
    presente en AMBOS lados."""
    import numpy as np

    ref = pd.DataFrame({"K": ["a", "b"], "MONTO": [1.0, np.nan]})
    gen = pd.DataFrame({"K": ["a", "b"], "MONTO": [1.0, np.nan]})
    assert rv.compare_values(ref, gen)["passed"]


def test_compare_values_tolerancia_de_flotantes():
    """Diferencias de redondeo bajo la tolerancia no son un FAIL; sobre la
    tolerancia sí."""
    ref = pd.DataFrame({"K": ["a"], "MONTO": [1.0]})
    casi = pd.DataFrame({"K": ["a"], "MONTO": [1.0 + 1e-9]})
    lejos = pd.DataFrame({"K": ["a"], "MONTO": [1.01]})
    assert rv.compare_values(ref, casi)["passed"]
    assert not rv.compare_values(ref, lejos)["passed"]


def test_compare_values_fechas_como_texto_normalizadas():
    """Las fechas suelen llegar como texto de ambos lados (CSV vs read_sql);
    espacios y mayúsculas no pueden fabricar un mismatch."""
    ref = pd.DataFrame({"FECHA": ["2026-01-31 ", "2026-02-28"], "V": [1.0, 2.0]})
    gen = pd.DataFrame({"FECHA": ["2026-01-31", "2026-02-28"], "V": [1.0, 2.0]})
    assert rv.compare_values(ref, gen)["passed"]


def test_compare_values_orden_de_filas_distinto_no_es_mismatch():
    ref = pd.DataFrame({"K": ["a", "b"], "MONTO": [1.0, 2.0]})
    gen = pd.DataFrame({"K": ["b", "a"], "MONTO": [2.0, 1.0]})
    assert rv.compare_values(ref, gen)["passed"]


def test_load_target_tables_normalizes_names(tmp_path):
    plan = {"targets": [{"output_tables": ["GOBGENER.EJECUCION", "entidades"]},
                        {"output_tables": []}]}
    (tmp_path / "translation_plan.json").write_text(json.dumps(plan), encoding="utf-8")
    assert rv.load_target_tables(tmp_path) == ["EJECUCION", "ENTIDADES"]
