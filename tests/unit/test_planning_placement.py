"""planning: la strategy de cada target sale del placement efectivo
(clasificador + overrides de la entrevista B4b), no de un valor fijo."""

from __future__ import annotations

import json
from pathlib import Path

import yaml

from sas_migrator.core import planning


def test_strategy_map_covers_all_placements() -> None:
    from sas_migrator.core.parser.placement import PLACEMENTS

    for placement in PLACEMENTS:
        assert placement in planning.STRATEGY_BY_PLACEMENT, placement
    assert planning.choose_strategy("utility") == "python"
    assert planning.choose_strategy("sql_pushdown") == "sql_pushdown"
    assert planning.choose_strategy(None) == "pandas"
    assert planning.choose_strategy("ambiguous") == "pandas"


def _state(tmp_path: Path, *, placements: dict[str, str],
           decisions: list[dict] | None = None) -> Path:
    state = tmp_path / "state"
    state.mkdir()
    node_ids = sorted(placements)
    (state / "migration_state.json").write_text(
        json.dumps({"project_name": "demo", "egp_file": "demo.egp",
                    "output_strategy": "notebook-flow"}),
        encoding="utf-8",
    )
    (state / "flow_summary.json").write_text(
        json.dumps({
            "flows": [{
                "pfd_id": "PFD-1", "pfd_label": "Flujo", "migratable_candidate": True,
                "node_count": len(node_ids), "node_ids": node_ids,
                "notebook_slug": "flujo",
            }]
        }),
        encoding="utf-8",
    )
    (state / "nodes_index.json").write_text(
        json.dumps({
            "nodes": [
                {"id": nid, "label": nid, "node_type": "PROC_SQL",
                 "topo_order": i, "placement": placements[nid]}
                for i, nid in enumerate(node_ids)
            ]
        }),
        encoding="utf-8",
    )
    if decisions is not None:
        (state / "placement_decisions.yaml").write_text(
            yaml.safe_dump({"decisions": decisions}), encoding="utf-8"
        )
    return state


def test_targets_get_strategy_from_placement(tmp_path: Path) -> None:
    state = _state(tmp_path, placements={
        "A": "sql_pushdown", "B": "pandas", "C": "utility", "D": "ambiguous",
    })
    plan = planning.build(state)
    by_id = {t["node_id"]: t for t in plan["targets"]}

    assert by_id["A"]["strategy"] == "sql_pushdown"
    assert by_id["B"]["strategy"] == "pandas"
    assert by_id["C"]["strategy"] == "python" and by_id["C"]["placement"] == "utility"
    assert by_id["D"]["strategy"] == "pandas"
    # ambiguous sin resolver → supuesto VISIBLE en el plan
    assert any("ambiguous sin resolver en D" in a for a in plan["assumptions"])


def test_solo_el_nodo_mixto_lleva_placement_segments(tmp_path: Path) -> None:
    """El veredicto por bloque viaja en el target SOLO cuando hay bloques de
    tipos distintos: en un nodo homogéneo la strategy ya lo dice, y un plan
    con segmentos en cada nodo duplicaría el índice."""
    segs_mixtos = [
        {"index": 0, "offset": 0, "kind": "proc sql", "placement": "sql_pushdown",
         "reasons": ["entradas y salidas en BD"]},
        {"index": 1, "offset": 90, "kind": "proc sort", "placement": "pandas",
         "reasons": ["PROC dependiente del orden de filas: sort"]},
    ]
    segs_homogeneos = [
        {"index": 0, "offset": 0, "kind": "proc sql", "placement": "pandas",
         "reasons": ["solo WORK"]},
        {"index": 1, "offset": 70, "kind": "data", "placement": "pandas",
         "reasons": ["solo WORK"]},
    ]
    state = _state(tmp_path, placements={"MIX": "hybrid", "PLANO": "pandas"})
    index = json.loads((state / "nodes_index.json").read_text(encoding="utf-8"))
    for n in index["nodes"]:
        n["placement_segments"] = segs_mixtos if n["id"] == "MIX" else segs_homogeneos
    (state / "nodes_index.json").write_text(json.dumps(index), encoding="utf-8")

    plan = planning.build(state)
    by_id = {t["node_id"]: t for t in plan["targets"]}
    assert by_id["MIX"]["placement_segments"] == segs_mixtos
    assert not by_id["PLANO"].get("placement_segments")


def test_ambiguous_strategy_es_configurable_y_el_supuesto_lo_dice(tmp_path: Path) -> None:
    """El default pandas siempre ejecuta pero falla hacia el lado caro con
    default_target: sql (baja tablas de servidor a memoria). La política es
    configurable por proyecto y el supuesto nombra la clave."""
    state = _state(tmp_path, placements={"D": "ambiguous"})
    (state.parent / "project_config.yaml").write_text(
        "translation:\n  ambiguous_strategy: hybrid\n", encoding="utf-8"
    )
    plan = planning.build(state)
    assert plan["targets"][0]["strategy"] == "hybrid"
    assert any(
        "ambiguous sin resolver en D" in a and "hybrid" in a
        for a in plan["assumptions"]
    )

    # Con el default (pandas) y default_target sql, el supuesto declara el costo.
    (state.parent / "project_config.yaml").write_text(
        "translation:\n  default_target: sql\n", encoding="utf-8"
    )
    plan = planning.build(state)
    assert plan["targets"][0]["strategy"] == "pandas"
    assert any("enteras a memoria" in a for a in plan["assumptions"])


def test_b4b_override_wins_over_classifier(tmp_path: Path) -> None:
    state = _state(
        tmp_path,
        placements={"A": "ambiguous"},
        decisions=[{"node_id": "A", "placement": "hybrid", "reason": "SRC = BD"}],
    )
    plan = planning.build(state)
    target = plan["targets"][0]
    assert target["placement"] == "hybrid"
    assert target["strategy"] == "hybrid"
    assert not any("ambiguous sin resolver" in a for a in plan["assumptions"])


def test_notebook_paths_are_workspace_relative(tmp_path: Path) -> None:
    state = _state(tmp_path, placements={"A": "pandas"})
    plan = planning.build(state)
    assert plan["targets"][0]["notebook_path"] == "output/NB-01_flujo.ipynb"


def test_datasets_se_pueblan_desde_los_node_files(tmp_path: Path) -> None:
    """La info existía en state/nodes/*.json y el plan la dejaba [] — el
    traductor trabajaba a ciegas y _declared_input_names comparaba contra vacío."""
    state = _state(tmp_path, placements={"A": "pandas"})
    (state / "nodes").mkdir()
    (state / "nodes" / "A.json").write_text(
        json.dumps({
            "id": "A",
            "inputs": ["WORK.BASE", "GG.CLIENTES"],
            "outputs": ["WORK.RESULT", "GG.SALIDA"],
        }),
        encoding="utf-8",
    )
    plan = planning.build(state)
    target = plan["targets"][0]
    assert target["input_datasets"] == ["GG.CLIENTES", "WORK.BASE"]
    assert target["output_datasets"] == ["GG.SALIDA", "WORK.RESULT"]
    assert target["output_tables"] == ["GG.SALIDA"]  # solo no-WORK calificadas


def test_los_sas7bdat_declarados_tabla_entran_al_plan(tmp_path: Path) -> None:
    """B4e: el extractor corrió en la fase 1 y vio esas rutas como archivos, así
    que el plan tiene que agregar las tablas — si no, el traductor recibe una
    tabla que el plan no declara y el chequeo de nombres la rechaza por
    `unknown_table`."""
    state = _state(tmp_path, placements={"A": "sql_pushdown", "B": "pandas"})
    (state / "nodes").mkdir()
    for nid in ("A", "B"):
        (state / "nodes" / f"{nid}.json").write_text(
            json.dumps({"id": nid, "inputs": ["GG.CLIENTES"], "outputs": []}),
            encoding="utf-8",
        )
    (state / "placement_decisions.yaml").write_text(
        yaml.safe_dump({
            "decisions": [],
            "dataset_file_strategy": "db_table",
            "dataset_file_tables": [
                {"path": "/sasdata/pre/BD_CIERRE.sas7bdat",
                 "table": "TABLAS.BD_CIERRE", "access": "read", "node_ids": ["A"]},
                {"path": "/sasdata/res/SALIDA.sas7bdat",
                 "table": "TABLAS.SALIDA", "access": "write", "node_ids": ["A"]},
            ],
        }),
        encoding="utf-8",
    )

    plan = planning.build(state)
    by_id = {t["node_id"]: t for t in plan["targets"]}
    assert by_id["A"]["input_datasets"] == ["GG.CLIENTES", "TABLAS.BD_CIERRE"]
    assert by_id["A"]["output_datasets"] == ["TABLAS.SALIDA"]
    # La escritura también es una tabla que el nodo declara producir: sin esto
    # el chequeo de tablas inventadas la rechazaría.
    assert by_id["A"]["output_tables"] == ["TABLAS.SALIDA"]
    # La ruta con su tabla viaja al prompt SOLO en el nodo que la cita.
    assert by_id["A"]["dataset_file_tables"] == [
        {"path": "/sasdata/pre/BD_CIERRE.sas7bdat", "table": "TABLAS.BD_CIERRE"},
        {"path": "/sasdata/res/SALIDA.sas7bdat", "table": "TABLAS.SALIDA"},
    ]
    assert "dataset_file_tables" not in by_id["B"]
    assert by_id["B"]["input_datasets"] == ["GG.CLIENTES"]


def test_sin_decision_b4e_las_rutas_siguen_siendo_archivos(tmp_path: Path) -> None:
    """La estrategia «son archivos» (o una corrida vieja sin la tarjeta) no
    agrega nada al plan: el yaml manda y el comportamiento es el histórico."""
    state = _state(tmp_path, placements={"A": "hybrid"})
    (state / "nodes").mkdir()
    (state / "nodes" / "A.json").write_text(
        json.dumps({"id": "A", "inputs": ["GG.CLIENTES"], "outputs": []}),
        encoding="utf-8",
    )
    (state / "placement_decisions.yaml").write_text(
        yaml.safe_dump({
            "decisions": [],
            "dataset_file_strategy": "file",
            "dataset_file_tables": [
                {"path": "/sasdata/pre/BD_CIERRE.sas7bdat",
                 "table": "TABLAS.BD_CIERRE", "access": "read", "node_ids": ["A"]},
            ],
        }),
        encoding="utf-8",
    )

    target = planning.build(state)["targets"][0]
    assert target["input_datasets"] == ["GG.CLIENTES"]
    assert "dataset_file_tables" not in target


def test_temp_table_strategy_viaja_global_y_solo_en_targets_relevantes(
    tmp_path: Path,
) -> None:
    """La decisión B4d:temp-tables viaja en el plan: global siempre, y por
    target SOLO en nodos con datasets WORK y lado SQL (misma regla condicional
    que file_imports — presente en todos cambiaría el header de TODOS los
    prompts). El override por nodo llega ya resuelto."""
    state = _state(tmp_path, placements={
        "A": "sql_pushdown", "B": "sql_pushdown", "C": "pandas",
    })
    (state / "nodes").mkdir()
    for nid, inputs, outputs in (
        ("A", ["GG.EJECUCION"], ["WORK.EJEC", "GG.SALIDA"]),   # WORK + SQL → lleva
        ("B", ["GG.CLIENTES"], ["GG.RESUMEN"]),                # sin WORK → no lleva
        ("C", ["WORK.EJEC"], ["WORK.OTRA"]),                   # WORK pero pandas → no
    ):
        (state / "nodes" / f"{nid}.json").write_text(
            json.dumps({"id": nid, "inputs": inputs, "outputs": outputs}),
            encoding="utf-8",
        )
    (state / "placement_decisions.yaml").write_text(
        yaml.safe_dump({
            "decisions": [],
            "temp_table_strategy": "dataframe",
            "temp_table_overrides": [
                {"node_id": "A", "strategy": "session_sql", "reason": ""}
            ],
        }),
        encoding="utf-8",
    )

    plan = planning.build(state)
    assert plan["temp_table_strategy"] == "dataframe"
    by_id = {t["node_id"]: t for t in plan["targets"]}
    assert by_id["A"]["temp_table_strategy"] == "session_sql"  # override resuelto
    assert "temp_table_strategy" not in by_id["B"]
    assert "temp_table_strategy" not in by_id["C"]
    assert any(
        "temp_table_strategy=dataframe" in a and "entrevista B4d" in a
        for a in plan["assumptions"]
    )

    # Sin decisión de entrevista: el default del config, declarado como tal.
    (state / "placement_decisions.yaml").unlink()
    plan = planning.build(state)
    assert plan["temp_table_strategy"] == "session_sql"
    assert any(
        "temp_table_strategy=session_sql" in a and "config" in a
        for a in plan["assumptions"]
    )


def test_el_modelo_no_borra_claves_del_plan_construido(tmp_path: Path) -> None:
    """Anti-deriva plan↔modelo: validar el dict que build() produce y volver a
    dumpear tiene que conservar TODAS las claves. macro_params y
    macro_param_values eran campos fantasma: el dict los traía y el modelo los
    tiraba en silencio."""
    from sas_migrator.core.models.translation import TranslationPlan

    state = _state(tmp_path, placements={"A": "pandas"})
    plan = planning.build(state)
    round_tripped = TranslationPlan.model_validate(plan).model_dump(mode="json")

    assert set(plan) <= set(round_tripped), (
        f"claves perdidas al validar: {set(plan) - set(round_tripped)}"
    )
    target_keys = set(plan["targets"][0])
    model_target_keys = set(round_tripped["targets"][0])
    assert target_keys <= model_target_keys, (
        f"claves de target perdidas: {target_keys - model_target_keys}"
    )


def test_cell_logging_viaja_en_el_plan(tmp_path: Path) -> None:
    """La decisión B5b (cell_logging.yaml) sube al plan; sin artefacto cae al
    config del workspace, y sin nada es False."""
    state = _state(tmp_path, placements={"A": "pandas"})
    assert planning.build(state)["cell_logging"] is False

    (tmp_path / "project_config.yaml").write_text(
        "translation:\n  cell_logging: true\n", encoding="utf-8"
    )
    assert planning.build(state)["cell_logging"] is True, "fallback a config (legado)"

    (state / "cell_logging.yaml").write_text(
        yaml.safe_dump({"cell_logging": {"enabled": False}}), encoding="utf-8"
    )
    assert planning.build(state)["cell_logging"] is False, "la entrevista manda sobre config"


# ── Notebook de consultas de inspección ─────────────────────────────────────

def _state_con_consultas(tmp_path: Path) -> Path:
    """Dos flujos; el segundo tiene dos consultas, una atada a WORK."""
    state = tmp_path / "state"
    (state / "nodes").mkdir(parents=True)
    (state / "migration_state.json").write_text(
        json.dumps({"project_name": "demo", "egp_file": "demo.egp",
                    "output_strategy": "notebook-flow"}),
        encoding="utf-8",
    )
    (state / "flow_summary.json").write_text(
        json.dumps({"flows": [
            {"pfd_id": "PFD-1", "pfd_label": "Uno", "migratable_candidate": True,
             "node_ids": ["A"], "notebook_slug": "uno"},
            {"pfd_id": "PFD-2", "pfd_label": "Dos", "migratable_candidate": True,
             "node_ids": ["B", "Query-lib", "Query-work"], "notebook_slug": "dos"},
        ]}),
        encoding="utf-8",
    )
    nodes = [
        {"id": "A", "pfd_id": "PFD-1", "pfd_label": "Uno", "topo_order": 0},
        {"id": "B", "pfd_id": "PFD-2", "pfd_label": "Dos", "topo_order": 1},
        {"id": "Query-lib", "pfd_id": "PFD-2", "pfd_label": "Dos", "topo_order": 2,
         "query_preview": True},
        {"id": "Query-work", "pfd_id": "PFD-2", "pfd_label": "Dos", "topo_order": 3,
         "query_preview": True},
    ]
    (state / "nodes_index.json").write_text(
        json.dumps({"nodes": nodes}), encoding="utf-8"
    )
    (state / "nodes" / "Query-lib.json").write_text(
        json.dumps({"id": "Query-lib", "inputs": ["GG.CLIENTES"]}), encoding="utf-8"
    )
    (state / "nodes" / "Query-work.json").write_text(
        json.dumps({"id": "Query-work", "inputs": ["WORK.PREVIA"]}), encoding="utf-8"
    )
    return state


def test_consultas_portables_van_a_su_propio_notebook(tmp_path: Path) -> None:
    """Y las atadas a WORK se quedan: WORK muere con el notebook que lo creó."""
    state = _state_con_consultas(tmp_path)

    plan = planning.build(state)
    by_id = {t["node_id"]: t["notebook_path"] for t in plan["targets"]}

    assert by_id["Query-lib"] == "output/NB-03_consultas_inspeccion.ipynb"
    assert by_id["Query-work"] == "output/NB-02_dos.ipynb"
    # La numeración de los flujos no se corre: el notebook nuevo va al final.
    assert by_id["A"] == "output/NB-01_uno.ipynb"
    assert by_id["B"] == "output/NB-02_dos.ipynb"
    # El target conserva su flujo de origen para el encabezado del notebook.
    origen = next(t for t in plan["targets"] if t["node_id"] == "Query-lib")
    assert (origen["pfd_id"], origen["pfd_label"]) == ("PFD-2", "Dos")


def test_consulta_excluida_no_genera_notebook_de_consultas(tmp_path: Path) -> None:
    state = _state_con_consultas(tmp_path)
    (state / "ignored_nodes.yaml").write_text(
        yaml.safe_dump({"ignored_nodes": ["Query-lib"]}), encoding="utf-8"
    )

    plan = planning.build(state)
    paths = {t["notebook_path"] for t in plan["targets"]}

    assert "output/NB-03_consultas_inspeccion.ipynb" not in paths
    assert not any(t["node_id"] == "Query-lib" for t in plan["targets"])


def test_output_strategy_single_no_separa_las_consultas(tmp_path: Path) -> None:
    """Con un solo notebook no hay a dónde separar."""
    state = _state_con_consultas(tmp_path)
    (state / "migration_state.json").write_text(
        json.dumps({"project_name": "demo", "egp_file": "demo.egp",
                    "output_strategy": "single"}),
        encoding="utf-8",
    )

    plan = planning.build(state)

    assert {t["notebook_path"] for t in plan["targets"]} == {"output/flow.ipynb"}


def test_las_tablas_que_el_flujo_crea_viajan_en_el_plan(tmp_path: Path) -> None:
    """`created_tables`: la tabla que el propio flujo arma no es una base que
    exista, y el notebook tiene que CREARLA (replace) en vez de asumirla y
    hacerle DELETE + append — que la primera corrida revienta.

    El veredicto depende del ORDEN (nadie la leyó antes) y de distinguir un
    `DELETE FROM t` de una lectura: `CREATE TABLE TABLAS.SIFMI AS …; DELETE
    FROM TABLAS.SIFMI WHERE …` se leía a sí mismo y la tabla parecía insumo.
    """
    state = _state(tmp_path, placements={"A": "pandas", "B": "pandas"})
    (state / "nodes").mkdir()
    (state / "nodes" / "A.json").write_text(
        json.dumps({"id": "A", "code": (
            "proc sql;\n"
            "create table TABLAS.SIFMI as select * from WORK.SIFMI;\n"
            "quit;\n"
            "proc sql; delete from TABLAS.SIFMI where AÑO=.; quit;\n"
            "data TABLAS.AJ_VARIOS; set TABLAS.AJ_VARIOS WORK.NUEVOS; run;\n"
        )}),
        encoding="utf-8",
    )
    # B corre DESPUÉS y lee TABLAS.SIFMI: eso no la vuelve preexistente — el
    # flujo la recrea en cada corrida, igual que el SAS.
    (state / "nodes" / "B.json").write_text(
        json.dumps({"id": "B", "code": (
            "proc sql; insert into TABLAS.BD select * from TABLAS.SIFMI; quit;\n"
        )}),
        encoding="utf-8",
    )

    plan = planning.build(state)
    by_id = {t["node_id"]: t for t in plan["targets"]}

    assert by_id["A"]["created_tables"] == ["TABLAS.SIFMI"]
    # AJ_VARIOS se lee a sí misma (SET): existe, no la crea el flujo.
    assert "TABLAS.AJ_VARIOS" not in by_id["A"]["created_tables"]
    # Campo condicional, como file_imports: ausente donde no aplica.
    assert "created_tables" not in by_id["B"]
