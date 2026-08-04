"""Snapshots de cada payload de entrevista (DoD Etapa 3).

Dos guiones sobre el .egp sintético: el camino default y un camino con ramas
(exclusión de flujo, detalle de mejora). El UX lean queda protegido por
regresión: cualquier cambio de texto/opciones/default rompe el snapshot.
"""

from __future__ import annotations

import json

import pytest

from sas_migrator.core.interview import initial, plan_approval, post_analysis


def _dump(card) -> dict:
    return card.model_dump(mode="json")


@pytest.fixture(scope="module")
def queries_state(tmp_path_factory):
    """State con consultas de inspección: el .egp sintético no tiene.

    Dos consultas y una atada a WORK, que es el caso que cambia la evidencia
    (no viaja al notebook aparte).
    """
    state = tmp_path_factory.mktemp("queries") / "state"
    (state / "nodes").mkdir(parents=True)
    (state / "nodes_index.json").write_text(
        json.dumps({"nodes": [
            {"id": "Query-1", "label": "Constructor de queries", "node_type": "QUERY",
             "pfd_label": "Salidas", "requires_manual_review": True, "query_preview": True},
            {"id": "Query-2", "label": "Query Builder 2", "node_type": "QUERY",
             "pfd_label": "Traspasos", "requires_manual_review": True, "query_preview": True},
        ]}),
        encoding="utf-8",
    )
    for nid, entrada in (("Query-1", "GG.CLIENTES"), ("Query-2", "WORK.PREVIA")):
        (state / "nodes" / f"{nid}.json").write_text(
            json.dumps({
                "id": nid,
                "code": f"PROC SQL;\n  CREATE TABLE WORK.QUERY_FOR_X AS\n"
                        f"  SELECT DISTINCT t1.REGION FROM {entrada} t1;\nQUIT;",
                "inputs": [entrada],
                "metadata": {"code_from_last_run": True},
            }),
            encoding="utf-8",
        )
    return state


@pytest.fixture(scope="module")
def codeless_state(tmp_path_factory):
    """State con un CodeTask vacío: el .egp sintético solo tiene la nativa.

    Es el caso real: la tarea existe en ``project.xml`` y el ZIP no trae su
    ``code.sas``, así que no hay lógica en ningún formato.
    """
    state = tmp_path_factory.mktemp("codeless") / "state"
    state.mkdir(parents=True)
    (state / "nodes_index.json").write_text(
        json.dumps({"nodes": [
            {"id": "CodeTask-vacio", "label": "Salida_Actual", "node_type": "OTHER",
             "pfd_label": "Proceso Sit_Patri_MUN", "requires_manual_review": True,
             "native_task": False, "loc": 0, "n_inputs": 0, "n_outputs": 0},
        ]}),
        encoding="utf-8",
    )
    return state


# ── Guion default ───────────────────────────────────────────────────────────

def test_snapshot_phase1_initial(synthetic_state, snapshot) -> None:
    snapshot("phase1_initial", _dump(initial.build_initial_card(synthetic_state)))


def test_snapshot_phase4_scope_flows(synthetic_state) -> None:
    # El sintético tiene UN flujo y ningún huérfano: sin lote que elegir y con
    # Q-B2-3 eliminada (no tenía consumidor), no queda nada que preguntar y la
    # tarjeta de alcance desaparece entera. El caso con varios flujos queda
    # cubierto por el guion con ramas y por test_batches_pipeline.
    assert post_analysis.build_scope_flows_card(synthetic_state) is None


def test_snapshot_phase4_native_nodes(synthetic_state, snapshot) -> None:
    cards = post_analysis.build_codeless_node_cards(synthetic_state)
    assert len(cards) == 1, "el sintético tiene exactamente un nodo nativo (ImportTask-1)"
    snapshot("phase4_native_nodes", [_dump(c) for c in cards])


def test_snapshot_phase4_codeless_nodes(codeless_state, snapshot) -> None:
    """El otro caso de la misma pantalla, con el default opuesto."""
    cards = post_analysis.build_codeless_node_cards(codeless_state)
    assert [c.card_id for c in cards] == ["B2-scope:codeless:CodeTask-vacio"]
    snapshot("phase4_codeless_nodes", [_dump(c) for c in cards])


def test_snapshot_phase4_scope_queries(queries_state, snapshot) -> None:
    card = post_analysis.build_query_policy_card(queries_state)
    assert len(card.questions) == 1, "N consultas, UNA decisión (como B4b con los prefijos)"
    snapshot("phase4_scope_queries", _dump(card))


def test_blocks_without_evidence_do_not_ask(synthetic_state) -> None:
    """UX lean: sin evidencia no hay tarjeta (mapping/preprocessing/parámetros
    no aplican al sintético sin archivos de datos ni macro vars)."""
    assert post_analysis.build_mapping_card(synthetic_state) is None
    assert post_analysis.build_preprocessing_card(synthetic_state) is None
    assert post_analysis.build_macro_params_card(synthetic_state) is None
    assert post_analysis.build_db_mapping_card(synthetic_state) is None


def test_snapshot_phase4_db_step1(synthetic_state, snapshot) -> None:
    snapshot("phase4_db_step1", _dump(post_analysis.build_db_step1_card(synthetic_state)))


def test_snapshot_phase4_placement_resolution(synthetic_state, snapshot) -> None:
    cards = post_analysis.build_placement_resolution_cards(synthetic_state)
    assert [c.card_id for c in cards] == ["B4b:resolve:SRC"], (
        "una tarjeta por causa raíz; SRC es el único prefijo sin confirmar"
    )
    snapshot("phase4_placement_resolution", [_dump(c) for c in cards])


def test_snapshot_phase4_improvements(synthetic_state, snapshot) -> None:
    cards = post_analysis.build_improvement_cards(synthetic_state)
    assert len(cards) >= 1
    for card in cards:
        assert len(card.questions) == 1, "una ficha M-xxx a la vez, una decisión por tarjeta"
        q = card.questions[0]
        assert q.options == post_analysis.IMPROVEMENT_OPTIONS
        assert "postergar" not in [o.lower() for o in q.options], (
            "postponed solo existe vía texto libre"
        )
    snapshot("phase4_improvements", [_dump(c) for c in cards])


def test_snapshot_phase4_cell_logging(synthetic_state, snapshot) -> None:
    snapshot(
        "phase4_cell_logging",
        _dump(post_analysis.build_cell_logging_card(synthetic_state)),
    )


def test_snapshot_phase4_closure(synthetic_state, snapshot) -> None:
    counts = {"migrate": 4, "excluded": 0, "improvements": 0, "assumptions": 1}
    snapshot("phase4_closure", _dump(post_analysis.build_closure_card(synthetic_state, counts)))


def test_snapshot_phase5_plan_approval(synthetic_state, snapshot) -> None:
    snapshot("phase5_plan_approval", _dump(plan_approval.build_plan_card(synthetic_state)))


# ── Guion con ramas ─────────────────────────────────────────────────────────

def test_snapshot_phase4_query_review(queries_state, snapshot) -> None:
    """La rama de "Revisar una por una": una tarjeta por consulta, con su SQL."""
    cards = post_analysis.build_query_review_cards(queries_state)
    assert [c.card_id for c in cards] == ["B2-scope:query:Query-1", "B2-scope:query:Query-2"]
    snapshot("phase4_query_review", [_dump(c) for c in cards])


def test_snapshot_phase4_improvement_detail(synthetic_state, snapshot) -> None:
    cards = post_analysis.build_improvement_cards(synthetic_state)
    imp_id = cards[0].card_id.split(":", 1)[1]
    detail = post_analysis.build_improvement_detail_card(synthetic_state, imp_id)
    assert detail is not None
    assert detail.questions[0].options == post_analysis.IMPROVEMENT_DETAIL_OPTIONS
    snapshot("phase4_improvement_detail", _dump(detail))


def test_snapshot_phase4_db_connection(synthetic_state, snapshot) -> None:
    card = post_analysis.build_db_connection_card(synthetic_state)
    snapshot("phase4_db_connection", _dump(card))


@pytest.fixture(scope="module")
def temp_table_state(tmp_path_factory):
    """State con un WORK BD-born consumido en SQL: un nodo lo crea y consume
    (caso EJEC_CGR) y otro solo lo consume (caso EJEC_CGR_I, cruza nodos)."""
    state = tmp_path_factory.mktemp("temp_tables") / "state"
    (state / "nodes").mkdir(parents=True)
    (state / "db_evidence.json").write_text(
        json.dumps({
            "librefs": [{"libref": "GG", "source": "libname_statement"}],
            "unverified_prefixes": [],
            "connect_to_statements": [],
        }),
        encoding="utf-8",
    )
    (state / "nodes_index.json").write_text(
        json.dumps({"nodes": [
            {"id": "CodeTask-4a", "placement": "sql_pushdown"},
            {"id": "CodeTask-2b", "placement": "sql_pushdown"},
        ]}),
        encoding="utf-8",
    )
    for nid, label, inputs, outputs in (
        ("CodeTask-4a", "4a-Check Analiticos",
         ["GG.EJECUCION", "WORK.EJEC_CGR"], ["WORK.EJEC_CGR"]),
        ("CodeTask-2b", "2b-Salida EJEC",
         ["WORK.EJEC_CGR", "GG.CR18"], ["GG.SALIDA"]),
    ):
        (state / "nodes" / f"{nid}.json").write_text(
            json.dumps({
                "id": nid, "label": label, "code": "",
                "inputs": inputs, "outputs": outputs,
            }),
            encoding="utf-8",
        )
    return state


def test_snapshot_phase4_temp_tables(temp_table_state, snapshot) -> None:
    """B4d:temp-tables (política) + la rama «Decidir nodo por nodo»."""
    card = post_analysis.build_temp_table_policy_card(
        temp_table_state, [], execution_target="sql"
    )
    assert card is not None
    assert card.questions[0].options == post_analysis.TEMP_TABLE_POLICY_OPTIONS
    per_node = post_analysis.build_temp_table_node_cards(temp_table_state, [])
    assert [c.card_id for c in per_node] == [
        "B4d:tmp:CodeTask-2b", "B4d:tmp:CodeTask-4a"
    ]
    snapshot("phase4_temp_tables", [_dump(card), *(_dump(c) for c in per_node)])


def test_temp_tables_sin_target_sql_no_pregunta(temp_table_state) -> None:
    """UX lean: con target pandas WORK ya es memoria — preguntar sería
    decorativo."""
    assert post_analysis.build_temp_table_policy_card(
        temp_table_state, [], execution_target="pandas"
    ) is None


def test_api_block_without_evidence_does_not_ask(synthetic_state) -> None:
    """UX lean: el .egp sintético no tiene PROC HTTP → B4c no aparece."""
    assert post_analysis.build_api_connection_cards(synthetic_state) == []


def test_snapshot_phase4_api_connection(tmp_path, snapshot) -> None:
    """B4c con fixture propio: el builder lee SOLO http_evidence.json."""
    state = tmp_path / "state"
    state.mkdir()
    (state / "http_evidence.json").write_text(
        json.dumps({
            "generated_at": "2026-01-01T00:00:00+00:00",
            "hosts": [{
                "host": "si3.bcentral.cl",
                "node_ids": ["CodeTask-uf"],
                "methods": ["GET"],
                "sample_urls": ["https://si3.bcentral.cl/SieteRestWS/SieteRestWS.ashx"],
                "sources": ["proc_http"],
            }],
            "nodes_with_dynamic_url": [],
            "detection_notes": [],
        }),
        encoding="utf-8",
    )
    cards = post_analysis.build_api_connection_cards(state)
    assert [c.card_id for c in cards] == ["B4c:api:si3.bcentral.cl"]
    snapshot("phase4_api_connection", [_dump(c) for c in cards])


# ── Invariantes del UX lean sobre TODOS los payloads ────────────────────────

def _all_cards(state_dir):
    cards = [
        initial.build_initial_card(state_dir),
        post_analysis.build_scope_flows_card(state_dir),
        *post_analysis.build_codeless_node_cards(state_dir),
        post_analysis.build_db_step1_card(state_dir),
        *post_analysis.build_placement_resolution_cards(state_dir),
        *post_analysis.build_api_connection_cards(state_dir),
        *post_analysis.build_improvement_cards(state_dir),
        post_analysis.build_cell_logging_card(state_dir),
        post_analysis.build_closure_card(state_dir, {}),
        post_analysis.build_db_connection_card(state_dir),
        plan_approval.build_plan_card(state_dir),
    ]
    return [c for c in cards if c is not None]


def _query_cards(state_dir):
    """Las tarjetas de consultas viven en su propio fixture (el sintético no
    tiene query_preview), pero las invariantes del UX lean valen igual."""
    return [
        post_analysis.build_query_policy_card(state_dir),
        *post_analysis.build_query_review_cards(state_dir),
    ]


def test_every_choice_question_has_valid_recommended_default(
    synthetic_state, queries_state
) -> None:
    """El default recomendado siempre existe y es una opción real — el camino
    fácil ('no sé' / recomendado) nunca requiere escribir."""
    for card in [*_all_cards(synthetic_state), *_query_cards(queries_state)]:
        for q in card.questions:
            if q.options:
                assert q.recommended_default, f"{card.card_id}/{q.id} sin default recomendado"
                assert q.recommended_default in q.options or q.recommended_default == "todos", (
                    f"{card.card_id}/{q.id}: default '{q.recommended_default}' no es una opción"
                )


def test_transitions_are_micro_lines_not_recaps(synthetic_state, queries_state) -> None:
    for card in [*_all_cards(synthetic_state), *_query_cards(queries_state)]:
        assert card.transition.count("\n") == 0, f"{card.card_id}: transición multilínea"
        assert len(card.transition) <= 90, f"{card.card_id}: transición demasiado larga (recap)"
