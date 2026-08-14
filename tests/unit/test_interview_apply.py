"""apply/validate de entrevistas: los artefactos escritos pasan los gates
REALES (1 y 4), y las respuestas inválidas nunca se aplican en silencio."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from sas_migrator.core.interview import apply, initial, plan_approval, post_analysis
from sas_migrator.core.interview.validate import AnswerError, validate_answers
from sas_migrator.core.models.interview import Answer, CardAnswers, InterviewCard, Question
from sas_migrator.core.utils.schema_validation import check_gate
from sas_migrator.graph.builder import build_graph, initial_state
from sas_migrator.testing.egp_builder import build_egp


@pytest.fixture(scope="module")
def ws(tmp_path_factory) -> Path:
    ws = tmp_path_factory.mktemp("apply_ws")
    (ws / "input" / "egp").mkdir(parents=True)
    (ws / "input" / "data").mkdir()
    (ws / "input" / "docs").mkdir()
    egp = build_egp(ws / "input" / "egp" / "demo.egp")
    result = build_graph().invoke(initial_state(ws, egp))
    assert result["done"] is True
    return ws


def _answer(card, values: dict[str, str], free_text: str = "") -> CardAnswers:
    return CardAnswers(
        card_id=card.card_id,
        answers=[Answer(question_id=k, value=v) for k, v in values.items()],
        free_text=free_text,
    )


# ── Fase 1 ──────────────────────────────────────────────────────────────────

def test_apply_initial_passes_real_gate1(ws: Path) -> None:
    state = ws / "state"
    card = initial.build_initial_card(state)
    ans = _answer(
        card,
        {"Q-001": "Flujo de ventas regionales.", "Q-002": "no", "Q-003": "no sé"},
    )
    validate_answers(card, ans)
    apply.apply_initial(state, [(card, ans)])

    passed, errors = check_gate(1, state)
    assert passed, errors


# ── Fase 4 completa ─────────────────────────────────────────────────────────

def _collect_phase4(state: Path) -> list[tuple[InterviewCard, CardAnswers]]:
    collected: list[tuple[InterviewCard, CardAnswers]] = []

    # Con un solo flujo y sin huérfanos la tarjeta de alcance ya no existe
    # (Q-B2-3 se eliminó por no tener consumidor).
    flows = post_analysis.build_scope_flows_card(state)
    if flows is not None:
        collected.append((flows, _answer(flows, {flows.questions[0].id: "todos"})))

    for card in post_analysis.build_codeless_node_cards(state):
        collected.append(
            (card, _answer(card, {card.questions[0].id: "Traducir a mano"},
                           free_text="Importa el Excel de clientes a WORK."))
        )

    step1 = post_analysis.build_db_step1_card(state)
    collected.append(
        (step1, _answer(step1, {"Q-B4b-1": "Sí, conectar a la base de datos"}))
    )
    for card in post_analysis.build_placement_resolution_cards(state):
        collected.append(
            (card, _answer(card, {card.questions[0].id: "Es una base de datos"}))
        )
    step2 = post_analysis.build_db_connection_card(state)
    collected.append(
        (step2, _answer(step2, {
            "Q-B4b-2": "Especificar otra conexión",
            "Q-B4b-4": "Solo lectura (fuente)",
        }, free_text="server=sqldemo, base=DEMO"))
    )

    for card in post_analysis.build_improvement_cards(state):
        collected.append((card, _answer(card, {card.questions[0].id: "Rechazar"})))

    logcard = post_analysis.build_cell_logging_card(state)
    collected.append(
        (logcard, _answer(logcard, {"Q-B5b-1": "Sí, agregar logging de resultados"}))
    )

    counts = apply.summarize_counts(state, collected)
    closure = post_analysis.build_closure_card(state, counts)
    collected.append(
        (closure, _answer(closure, {"Q-B6-1": "Sí, proceder al plan de traducción"}))
    )
    for card, ans in collected:
        validate_answers(card, ans)
    return collected


def test_apply_post_analysis_passes_real_gate4(ws: Path) -> None:
    state = ws / "state"
    counts = apply.apply_post_analysis(state, _collect_phase4(state))

    passed, errors = check_gate(4, state)
    assert passed, errors
    assert counts["excluded"] == 0

    # B4b produjo sus dos artefactos: conexiones y resolución de placement.
    conns = yaml.safe_load((state / "db_connections.yaml").read_text(encoding="utf-8"))
    aliases = [c["alias"] for c in conns["connections"]]
    assert aliases == ["SRC"], "el prefijo confirmado como BD genera su conexión"
    assert "CLIENTES" in conns["connections"][0]["tables"]

    decisions = yaml.safe_load(
        (state / "placement_decisions.yaml").read_text(encoding="utf-8")
    )
    assert decisions["confirmed_prefixes"] == ["SRC"]
    resolved = {d["node_id"]: d["placement"] for d in decisions["decisions"]}
    # SRC confirmado como BD y default_target=sql: WORK es tabla temporal del
    # server y la lógica es expresable en SQL → pushdown (antes caían a hybrid
    # porque el apply no propagaba sql_first y sql_pushdown era inalcanzable).
    assert resolved.get("CodeTask-1") == "sql_pushdown"
    assert resolved.get("Query-1") == "sql_pushdown"

    # El índice se recalculó con los prefijos confirmados: los nodos dejan de
    # ser ambiguous también ahí, y sus placement_segments ya no dicen
    # "librefs sin confirmar".
    index = json.loads((state / "nodes_index.json").read_text(encoding="utf-8"))
    by_id = {n["id"]: n for n in index["nodes"]}
    assert by_id["CodeTask-1"]["placement"] == "sql_pushdown"
    assert all(
        s["placement"] != "ambiguous"
        for s in by_id["CodeTask-1"].get("placement_segments", [])
    )

    # La tarea nativa a traducir conserva su descripción como translation_notes.
    node = json.loads((state / "nodes" / "ImportTask-1.json").read_text(encoding="utf-8"))
    assert "Excel" in node["translation_notes"]

    # B5b: la decisión de logging quedó persistida.
    logdoc = yaml.safe_load((state / "cell_logging.yaml").read_text(encoding="utf-8"))
    assert logdoc == {"cell_logging": {"enabled": True}}


def test_b4b_por_texto_libre_no_llega_a_apply(ws: Path) -> None:
    """Contestar B4b escribiendo en vez de elegir ya no pasa la validación.

    Es el otro camino al mismo desastre que el test de abajo: si «es una bd» se
    acepta como respuesta, ``_db_decisions`` no ve ninguna opción, el prefijo no
    entra en ``confirmed`` y ``db_connections.yaml`` queda vacío — pero nadie se
    entera hasta la fase 6. La tarjeta tiene que volver ahora.
    """
    state = ws / "state"
    cards = post_analysis.build_placement_resolution_cards(state)
    assert cards, "el fixture tiene un prefijo sin confirmar"
    for card in cards:
        assert card.free_text_answers is False
        with pytest.raises(AnswerError, match="no cuenta como respuesta"):
            validate_answers(card, CardAnswers(card_id=card.card_id, free_text="es una bd"))


def test_las_mejoras_siguen_aceptando_texto_libre(ws: Path) -> None:
    """La contraparte: en B5 el texto libre ES la respuesta (postergar,
    contrapropuesta). Endurecer la validación no puede cerrar ese camino."""
    state = ws / "state"
    cards = post_analysis.build_improvement_cards(state)
    assert cards, "el fixture tiene mejoras pendientes"
    for card in cards:
        validate_answers(
            card, CardAnswers(card_id=card.card_id, free_text="mejor postergar esta mejora")
        )


def test_librefs_confirmadas_sin_conectar_igual_dejan_conexion(ws: Path, tmp_path: Path) -> None:
    """El estado contradictorio que costó 55 nodos en producción.

    Las tarjetas ``B4b:resolve:*`` se preguntan ANTES de cortar por Q-B4b-1, así
    que "no conectar" + "estos librefs SON base de datos" es alcanzable. Si esa
    contradicción tira ``db_connections.yaml``, el ensamblador no define
    ``engine`` y todo nodo que lo use cae por ``undefined_name``. Ahora se
    escribe igual, marcado ``assumed`` para que el supuesto se vea.
    """
    import shutil

    state = tmp_path / "state"
    shutil.copytree(ws / "state", state)

    collected: list[tuple[InterviewCard, CardAnswers]] = []
    # Con un solo flujo y sin huérfanos la tarjeta de alcance ya no existe
    # (Q-B2-3 se eliminó por no tener consumidor).
    flows = post_analysis.build_scope_flows_card(state)
    if flows is not None:
        collected.append((flows, _answer(flows, {flows.questions[0].id: "todos"})))
    for card in post_analysis.build_codeless_node_cards(state):
        collected.append(
            (card, _answer(card, {card.questions[0].id: "Traducir a mano"},
                           free_text="Importa el Excel de clientes a WORK."))
        )
    step1 = post_analysis.build_db_step1_card(state)
    collected.append(
        (step1, _answer(step1, {"Q-B4b-1": post_analysis.DB_CONNECT_OPTIONS[1]}))
    )
    for card in post_analysis.build_placement_resolution_cards(state):
        collected.append(
            (card, _answer(card, {card.questions[0].id: "Es una base de datos"}))
        )
    for card in post_analysis.build_improvement_cards(state):
        collected.append((card, _answer(card, {card.questions[0].id: "Rechazar"})))
    logcard = post_analysis.build_cell_logging_card(state)
    collected.append(
        (logcard, _answer(logcard, {"Q-B5b-1": post_analysis.CELL_LOGGING_OPTIONS[1]}))
    )
    counts = apply.summarize_counts(state, collected)
    closure = post_analysis.build_closure_card(state, counts)
    collected.append(
        (closure, _answer(closure, {"Q-B6-1": "Sí, proceder al plan de traducción"}))
    )
    for card, ans in collected:
        validate_answers(card, ans)

    apply.apply_post_analysis(state, collected)

    conns = yaml.safe_load((state / "db_connections.yaml").read_text(encoding="utf-8"))
    assert [c["alias"] for c in conns["connections"]] == ["SRC"]
    assert conns["connections"][0]["assumed"] is True


def test_excluir_un_nodo_sin_payload_lo_saca_del_plan(tmp_path: Path) -> None:
    """La tarjeta `codeless` se aplica igual que la nativa: mismo significado.

    El prefijo del card_id cambió al separar los dos casos; si apply.py mira
    solo `B2-scope:native:`, la respuesta se pierde y el nodo vacío entra al
    plan como si nadie hubiera decidido nada.
    """
    state = tmp_path / "state"
    state.mkdir(parents=True)
    (state / "nodes_index.json").write_text(
        '{"nodes": [{"id": "CodeTask-vacio", "label": "Salida_Actual", '
        '"node_type": "OTHER", "requires_manual_review": true, "loc": 0}]}',
        encoding="utf-8",
    )

    (card,) = post_analysis.build_codeless_node_cards(state)
    ans = _answer(card, {card.questions[0].id: "Excluir de la migración"})
    validate_answers(card, ans)

    ignored, notes = apply._scope_decisions(state, [(card, ans)])
    assert ignored == {"CodeTask-vacio"}
    assert notes == {}, "excluido no lleva translation_notes"


def test_cell_logging_defaults_off_without_card(ws: Path) -> None:
    """Entrevistas legadas (sin tarjeta B5b) jamás activan el feature solas."""
    state = ws / "state"
    collected = []
    for card in post_analysis.build_improvement_cards(state):
        collected.append((card, _answer(card, {card.questions[0].id: "Rechazar"})))
    apply.apply_post_analysis(state, collected)
    doc = yaml.safe_load((state / "cell_logging.yaml").read_text(encoding="utf-8"))
    assert doc == {"cell_logging": {"enabled": False}}


def test_noise_prefix_resolves_to_local_placement(ws: Path) -> None:
    state = ws / "state"
    collected = []
    for card in post_analysis.build_placement_resolution_cards(state):
        collected.append(
            (card, _answer(card, {card.questions[0].id: "Es una ruta de archivos (no BD)"}))
        )
    for card in post_analysis.build_improvement_cards(state):
        collected.append((card, _answer(card, {card.questions[0].id: "Rechazar"})))

    apply.apply_post_analysis(state, collected)
    decisions = yaml.safe_load(
        (state / "placement_decisions.yaml").read_text(encoding="utf-8")
    )
    assert decisions["noise_prefixes"] == ["SRC"]
    assert decisions["excel_prefixes"] == []
    resolved = {d["node_id"]: d["placement"] for d in decisions["decisions"]}
    # SRC como ruta: los nodos trabajan con archivos/WORK → pandas
    assert resolved.get("CodeTask-1") == "pandas"
    assert resolved.get("Query-1") == "pandas"


def test_excel_prefix_resolves_like_a_path_but_says_so(ws: Path) -> None:
    """Un libro Excel no es una BD: el placement es el mismo que el de una ruta.

    Lo que cambia es la trazabilidad —la razón dice qué contestó el usuario— y
    que el traductor recibe la lista para leer esas tablas con pd.read_excel.
    """
    state = ws / "state"
    collected = []
    for card in post_analysis.build_placement_resolution_cards(state):
        collected.append(
            (card, _answer(card, {card.questions[0].id: "Es un archivo Excel"}))
        )
    for card in post_analysis.build_improvement_cards(state):
        collected.append((card, _answer(card, {card.questions[0].id: "Rechazar"})))

    apply.apply_post_analysis(state, collected)
    decisions = yaml.safe_load(
        (state / "placement_decisions.yaml").read_text(encoding="utf-8")
    )
    assert decisions["excel_prefixes"] == ["SRC"]
    assert decisions["noise_prefixes"] == []
    assert decisions["confirmed_prefixes"] == []
    resolved = {d["node_id"]: d["placement"] for d in decisions["decisions"]}
    assert resolved.get("CodeTask-1") == "pandas"
    assert resolved.get("Query-1") == "pandas"
    razon = next(d["reason"] for d in decisions["decisions"] if d["node_id"] == "CodeTask-1")
    assert "Excel" in razon and "SRC" in razon


# ── Fase 5 ──────────────────────────────────────────────────────────────────

def test_b4d_pandas_gana_sobre_el_config_y_recomputa_todo(ws: Path) -> None:
    """La respuesta B4d es la preferencia del usuario hecha decisión: con
    default_target sql en el config, elegir pandas debe ganar en el yaml, en
    el índice (via re-enrich) y en el placement de los nodos resueltos."""
    state = ws / "state"
    collected = []
    for card in post_analysis.build_placement_resolution_cards(state):
        collected.append(
            (card, _answer(card, {card.questions[0].id: "Es una base de datos"}))
        )
    b4d = post_analysis.build_execution_target_card(state, ["SRC"])
    assert b4d is not None, "con SRC confirmado hay nodos elegibles"
    collected.append(
        (b4d, _answer(b4d, {"Q-B4d-1": post_analysis.EXECUTION_TARGET_OPTIONS[1]}))
    )
    for card in post_analysis.build_improvement_cards(state):
        collected.append((card, _answer(card, {card.questions[0].id: "Rechazar"})))

    apply.apply_post_analysis(state, collected)

    decisions = yaml.safe_load(
        (state / "placement_decisions.yaml").read_text(encoding="utf-8")
    )
    assert decisions["execution_target"] == "pandas"
    resolved = {d["node_id"]: d["placement"] for d in decisions["decisions"]}
    # Comportamiento histórico (WORK = memoria): BD + WORK = hybrid.
    assert resolved.get("CodeTask-1") == "hybrid"
    index = json.loads((state / "nodes_index.json").read_text(encoding="utf-8"))
    by_id = {n["id"]: n for n in index["nodes"]}
    assert by_id["CodeTask-1"]["placement"] == "hybrid"

    from sas_migrator.core.config import effective_default_target

    assert effective_default_target(ws) == "pandas"

    # El usuario se corrige en un lote posterior: SQL vuelve a ganar.
    b4d2 = post_analysis.build_execution_target_card(state, ["SRC"])
    collected2 = [
        (b4d2, _answer(b4d2, {"Q-B4d-1": post_analysis.EXECUTION_TARGET_OPTIONS[0]}))
    ]
    for card in post_analysis.build_improvement_cards(state):
        collected2.append((card, _answer(card, {card.questions[0].id: "Rechazar"})))
    apply.apply_post_analysis(state, collected2)
    decisions = yaml.safe_load(
        (state / "placement_decisions.yaml").read_text(encoding="utf-8")
    )
    assert decisions["execution_target"] == "sql"
    # Los prefijos del lote anterior se arrastraron (merge) y el índice volvió.
    assert decisions["confirmed_prefixes"] == ["SRC"]
    index = json.loads((state / "nodes_index.json").read_text(encoding="utf-8"))
    by_id = {n["id"]: n for n in index["nodes"]}
    assert by_id["CodeTask-1"]["placement"] == "sql_pushdown"


def _tmp_policy_card() -> InterviewCard:
    return InterviewCard(
        card_id="B4d:temp-tables", interview_type="post_analysis", phase=4,
        block_id="B4d-execution-target", title="Tablas temporales",
        questions=[Question(
            id="Q-B4d-2", text="¿?", question_type="single_choice",
            options=list(post_analysis.TEMP_TABLE_POLICY_OPTIONS),
            recommended_default=post_analysis.TEMP_TABLE_POLICY_OPTIONS[0],
        )],
    )


def _tmp_node_card(nid: str) -> InterviewCard:
    return InterviewCard(
        card_id=f"B4d:tmp:{nid}", interview_type="post_analysis", phase=4,
        block_id="B4d-execution-target", title=f"Temporales de: {nid}",
        questions=[Question(
            id=f"Q-B4d-T-{nid}", text="¿?", question_type="single_choice",
            options=list(post_analysis.TEMP_TABLE_OPTIONS),
            recommended_default=post_analysis.TEMP_TABLE_OPTIONS[0],
        )],
    )


def test_temp_table_decision_global_overrides_y_arrastre(ws: Path) -> None:
    """B4d:temp-tables → placement_decisions.yaml: el global se persiste, los
    overrides por nodo solo si difieren, y un lote sin la tarjeta conserva lo
    decidido (mismo contrato que execution_target)."""
    from sas_migrator.core.config import effective_temp_table_strategy

    state = ws / "state"

    def _mejoras() -> list[tuple[InterviewCard, CardAnswers]]:
        return [
            (card, _answer(card, {card.questions[0].id: "Rechazar"}))
            for card in post_analysis.build_improvement_cards(state)
        ]

    # Revisión nodo por nodo: el global queda en la recomendada (session_sql)
    # y solo el nodo que difiere sobrevive como override.
    politica = _tmp_policy_card()
    n1, n2 = _tmp_node_card("CodeTask-1"), _tmp_node_card("CodeTask-2")
    collected = [
        (politica, _answer(politica, {"Q-B4d-2": post_analysis.TEMP_TABLE_POLICY_OPTIONS[2]})),
        (n1, _answer(n1, {"Q-B4d-T-CodeTask-1": post_analysis.TEMP_TABLE_OPTIONS[0]})),
        (n2, _answer(n2, {"Q-B4d-T-CodeTask-2": post_analysis.TEMP_TABLE_OPTIONS[1]})),
        *_mejoras(),
    ]
    apply.apply_post_analysis(state, collected)
    decisions = yaml.safe_load(
        (state / "placement_decisions.yaml").read_text(encoding="utf-8")
    )
    assert decisions["temp_table_strategy"] == "session_sql"
    assert decisions["temp_table_overrides"] == [
        {"node_id": "CodeTask-2", "strategy": "dataframe", "reason": ""}
    ]
    assert effective_temp_table_strategy(ws) == "session_sql"

    # Lote posterior SIN tarjetas de temporales: la decisión se arrastra.
    apply.apply_post_analysis(state, _mejoras())
    decisions = yaml.safe_load(
        (state / "placement_decisions.yaml").read_text(encoding="utf-8")
    )
    assert decisions["temp_table_strategy"] == "session_sql"
    assert [o["node_id"] for o in decisions["temp_table_overrides"]] == ["CodeTask-2"]

    # El usuario se corrige: el global dataframe gana. Solo sobreviven como
    # excepción los overrides VIGENTES que difieren del nuevo global — una
    # respuesta por nodo que coincidía con el global anterior no era excepción
    # (no está en el yaml) y cambiar el global la re-interpreta, igual que a
    # todo nodo no exceptuado. CodeTask-2 re-respondido = dataframe coincide
    # con el nuevo global → tampoco es override.
    politica2 = _tmp_policy_card()
    n2b = _tmp_node_card("CodeTask-2")
    collected2 = [
        (politica2, _answer(politica2, {"Q-B4d-2": post_analysis.TEMP_TABLE_POLICY_OPTIONS[1]})),
        (n2b, _answer(n2b, {"Q-B4d-T-CodeTask-2": post_analysis.TEMP_TABLE_OPTIONS[1]})),
        *_mejoras(),
    ]
    apply.apply_post_analysis(state, collected2)
    decisions = yaml.safe_load(
        (state / "placement_decisions.yaml").read_text(encoding="utf-8")
    )
    assert decisions["temp_table_strategy"] == "dataframe"
    assert effective_temp_table_strategy(ws) == "dataframe"
    assert decisions["temp_table_overrides"] == []

    # Volver al default para no ensuciar los tests siguientes del módulo.
    politica3 = _tmp_policy_card()
    n1b, n2c = _tmp_node_card("CodeTask-1"), _tmp_node_card("CodeTask-2")
    apply.apply_post_analysis(state, [
        (politica3, _answer(politica3, {"Q-B4d-2": post_analysis.TEMP_TABLE_POLICY_OPTIONS[0]})),
        (n1b, _answer(n1b, {"Q-B4d-T-CodeTask-1": post_analysis.TEMP_TABLE_OPTIONS[0]})),
        (n2c, _answer(n2c, {"Q-B4d-T-CodeTask-2": post_analysis.TEMP_TABLE_OPTIONS[0]})),
        *_mejoras(),
    ])
    assert effective_temp_table_strategy(ws) == "session_sql"


def test_b4e_texto_libre_base_global_y_excepciones() -> None:
    """Q-B4e-2 responde dos cosas con una frase: la base de todos y la
    excepción por archivo. Enter (vacío) deja el default que la tarjeta mostró."""
    parse = apply.parse_dataset_file_target
    aliases = ["TABLAS", "GOBGENER"]

    assert parse("", aliases, "TABLAS") == ("TABLAS", {})
    assert parse("GOBGENER", aliases, "TABLAS") == ("GOBGENER", {})
    # La excepción no cambia la base global.
    assert parse("bd_mdt_511 -> GOBGENER", aliases, "TABLAS") == (
        "TABLAS", {"BD_MDT_511": "GOBGENER"}
    )
    # …y las dos cosas en la misma frase.
    base, overrides = parse("GOBGENER, bd_mdt_511 -> TABLAS.BD_MDT", aliases, "TABLAS")
    assert base == "GOBGENER" and overrides == {"BD_MDT_511": "TABLAS.BD_MDT"}
    # Una base que el .egp nunca nombró vale igual: los datos pudieron migrar
    # a otra. Dos nombres sueltos sí son ambiguos → el default.
    assert parse("PYDCNIGOB", aliases, "TABLAS") == ("PYDCNIGOB", {})
    assert parse("PYDCNIGOB OTRA", aliases, "TABLAS") == ("TABLAS", {})

    # El archivo se puede nombrar con su carpeta (única forma de separar dos
    # homónimos) y con la extensión, que es como se lee en el código SAS.
    assert parse("PreSintesis/holding_c -> TABLAS.HOLDING_C_PRE", aliases, "TABLAS") == (
        "TABLAS", {"PRESINTESIS/HOLDING_C": "TABLAS.HOLDING_C_PRE"}
    )
    assert parse(r"data\holding_c.sas7bdat -> GOBGENER", aliases, "TABLAS") == (
        "TABLAS", {"DATA/HOLDING_C": "GOBGENER"}
    )


def _b4e_state(ws: Path, tmp_path: Path) -> Path:
    """Copia del workspace con un nodo que cita un `.sas7bdat` por ruta."""
    import shutil

    state = tmp_path / "state"
    shutil.copytree(ws / "state", state)
    (state / "nodes" / "CodeTask-DS.json").write_text(
        json.dumps({
            "id": "CodeTask-DS", "label": "Lee el cierre",
            "code_lines": [
                "proc sql;",
                "create table src.cierre as select * from "
                "'/sasdata/02_PRE/BD_CTSI_CIERRE.sas7bdat';",
                "quit;",
            ],
        }),
        encoding="utf-8",
    )
    return state


def test_b4e_resuelve_tablas_las_cataloga_y_las_arrastra(ws: Path, tmp_path: Path) -> None:
    """B4e → placement_decisions.yaml + catálogo. Sin la entrada en el catálogo
    del alias, el chequeo estático rechazaría por `unknown_table` la tabla que
    el propio usuario declaró, y el nodo saldría degradado."""
    state = _b4e_state(ws, tmp_path)

    def _mejoras() -> list[tuple[InterviewCard, CardAnswers]]:
        return [
            (card, _answer(card, {card.questions[0].id: "Rechazar"}))
            for card in post_analysis.build_improvement_cards(state)
        ]

    prefijos = [
        (card, _answer(card, {card.questions[0].id: "Es una base de datos"}))
        for card in post_analysis.build_placement_resolution_cards(state)
    ]
    b4e = post_analysis.build_dataset_files_card(state, confirmed=["SRC"])
    assert b4e is not None, "el nodo cita un .sas7bdat por ruta"
    collected = [
        *prefijos,
        (b4e, _answer(b4e, {"Q-B4e-1": post_analysis.DATASET_FILE_OPTIONS[0]},
                      free_text="SRC")),
        *_mejoras(),
    ]
    for card, ans in collected:
        validate_answers(card, ans)
    apply.apply_post_analysis(state, collected)

    decisions = yaml.safe_load(
        (state / "placement_decisions.yaml").read_text(encoding="utf-8")
    )
    assert decisions["dataset_file_strategy"] == "db_table"
    assert decisions["dataset_file_tables"] == [{
        "path": "/sasdata/02_PRE/BD_CTSI_CIERRE.sas7bdat",
        "table": "SRC.BD_CTSI_CIERRE",
        "access": "read",
        "node_ids": ["CodeTask-DS"],
    }]
    # La tabla entró al catálogo de su alias.
    conns = yaml.safe_load((state / "db_connections.yaml").read_text(encoding="utf-8"))
    src = next(c for c in conns["connections"] if c["alias"] == "SRC")
    assert "BD_CTSI_CIERRE" in src["tables"]

    # Un lote posterior sin la tarjeta conserva lo resuelto: reescribir de cero
    # dejaría los notebooks del lote 1 leyendo de disco un archivo que no está.
    apply.apply_post_analysis(state, _mejoras())
    decisions = yaml.safe_load(
        (state / "placement_decisions.yaml").read_text(encoding="utf-8")
    )
    assert [e["table"] for e in decisions["dataset_file_tables"]] == ["SRC.BD_CTSI_CIERRE"]

    # El usuario se corrige: son archivos. La resolución previa deja de valer,
    # y el yaml lo dice (no queda una lista que nadie lee).
    b4e2 = post_analysis.build_dataset_files_card(state, confirmed=["SRC"])
    apply.apply_post_analysis(state, [
        (b4e2, _answer(b4e2, {"Q-B4e-1": post_analysis.DATASET_FILE_OPTIONS[1]})),
        *_mejoras(),
    ])
    decisions = yaml.safe_load(
        (state / "placement_decisions.yaml").read_text(encoding="utf-8")
    )
    assert decisions["dataset_file_strategy"] == "file"
    assert decisions["dataset_file_tables"] == []


def test_b4e_renombrar_el_destino_por_archivo(ws: Path, tmp_path: Path) -> None:
    """El archivo que en la base quedó con otro nombre se dice en la misma
    frase (`archivo -> BASE.TABLA`) y el yaml guarda el nombre real."""
    state = _b4e_state(ws, tmp_path)
    b4e = post_analysis.build_dataset_files_card(state, confirmed=["SRC"])
    ans = _answer(
        b4e, {"Q-B4e-1": post_analysis.DATASET_FILE_OPTIONS[0]},
        free_text="bd_ctsi_cierre -> SRC.CIERRE_2024",
    )
    validate_answers(b4e, ans)

    strategy, entries = apply.dataset_file_resolution(state, [(b4e, ans)], ["SRC"])
    assert strategy == "db_table"
    assert [e["table"] for e in entries] == ["SRC.CIERRE_2024"]


def test_plan_rejection_blocks_gate5(ws: Path) -> None:
    state = ws / "state"
    card = plan_approval.build_plan_card(state)
    ans = _answer(card, {"Q-PLAN-1": "Rechazar el plan"}, free_text="faltan nodos")
    validate_answers(card, ans)
    assert apply.apply_plan_approval(state, ans) is False

    passed, errors = check_gate(5, state)
    assert not passed and any("user_approved" in e for e in errors)

    # y aprobar lo desbloquea
    ans_ok = _answer(card, {"Q-PLAN-1": "Aprobar el plan"})
    assert apply.apply_plan_approval(state, ans_ok) is True
    passed, _ = check_gate(5, state)
    assert passed


# ── Negativos ───────────────────────────────────────────────────────────────

def _mini_card(**kwargs) -> InterviewCard:
    defaults = dict(
        card_id="T-1",
        interview_type="post_analysis",
        phase=4,
        block_id="B-test",
        title="t",
        questions=[
            Question(id="Q-1", text="¿?", question_type="single_choice",
                     options=["a", "b"], recommended_default="a")
        ],
    )
    defaults.update(kwargs)
    return InterviewCard(**defaults)


def test_invalid_option_is_rejected() -> None:
    card = _mini_card()
    with pytest.raises(AnswerError, match="no es una opción"):
        validate_answers(card, _answer(card, {"Q-1": "zzz"}))


def test_missing_required_is_rejected() -> None:
    card = _mini_card()
    with pytest.raises(AnswerError, match="requeridas"):
        validate_answers(card, CardAnswers(card_id="T-1"))


def test_free_text_no_reemplaza_la_eleccion_por_default() -> None:
    """El caso real: B4b contestado «es una bd» en vez de elegir la opción.

    El texto libre se guardaba, nadie lo leía, y la migración siguió tres fases
    con `db_connections.yaml` vacío hasta reventar en el ensamblado con 14
    nodos usando un `engine` que ninguna celda define. Ahora la tarjeta vuelve
    en el acto, que es cuando el usuario todavía sabe qué quiso decir.
    """
    card = _mini_card()
    with pytest.raises(AnswerError, match="no cuenta como respuesta") as exc:
        validate_answers(card, CardAnswers(card_id="T-1", free_text="es una bd"))
    # Una sola requerida faltante tiene culpable: se re-pregunta solo esa.
    assert exc.value.question_id == "Q-1"


def test_free_text_si_responde_donde_la_tarjeta_lo_declara() -> None:
    """Las mejoras (postergar) y B4c (el paquete del SDK) deciden por texto
    libre: ahí no hay opción que elegir y exigirla sería un callejón."""
    card = _mini_card(free_text_answers=True)
    validate_answers(card, CardAnswers(card_id="T-1", free_text="mejor postergar"))
    # Sin texto libre sigue faltando la requerida.
    with pytest.raises(AnswerError, match="requeridas"):
        validate_answers(card, CardAnswers(card_id="T-1"))


def test_unknown_question_and_wrong_card_are_rejected() -> None:
    card = _mini_card()
    with pytest.raises(AnswerError, match="desconocida"):
        validate_answers(card, _answer(card, {"Q-999": "a"}))
    with pytest.raises(AnswerError, match="tarjeta activa"):
        validate_answers(card, CardAnswers(card_id="OTRA"))


def test_free_text_rejected_when_not_allowed() -> None:
    card = _mini_card(allow_free_text=False)
    with pytest.raises(AnswerError, match="texto libre"):
        validate_answers(card, _answer(card, {"Q-1": "a"}, free_text="hola"))


def test_postponed_only_via_free_text() -> None:
    assert apply.decide_improvement("", "mejor postergar esta mejora") == (
        "postponed", "mejor postergar esta mejora",
    )
    with pytest.raises(ValueError, match="contrapropuesta"):
        apply.decide_improvement("", "hagamos otra cosa distinta")


def test_apply_raises_when_improvement_has_no_decision(ws: Path) -> None:
    with pytest.raises(ValueError, match="sin decisión"):
        apply.apply_post_analysis(ws / "state", [])


def test_gate4_blocks_when_improvement_left_proposed(ws: Path, tmp_path: Path) -> None:
    """Test negativo del gate: una M-xxx sin decidir bloquea aunque el archivo
    exista (el contrato duro que la entrevista real debe seguir cumpliendo)."""
    state = ws / "state"
    original = (state / "approved_improvements.yaml").read_text(encoding="utf-8")
    try:
        doc = yaml.safe_load(original)
        for item in doc.get("improvements", []):
            item["status"] = "proposed"
        (state / "approved_improvements.yaml").write_text(
            yaml.safe_dump(doc, allow_unicode=True, sort_keys=False), encoding="utf-8"
        )
        passed, errors = check_gate(4, state)
        assert not passed
        assert any("M-" in e or "status" in e.lower() for e in errors), errors
    finally:
        (state / "approved_improvements.yaml").write_text(original, encoding="utf-8")


# ── B2: consultas de inspección ─────────────────────────────────────────────

def _state_consultas(tmp_path: Path, n: int = 3) -> Path:
    """State mínimo con N consultas de inspección y un nodo normal."""
    state = tmp_path / "state"
    (state / "nodes").mkdir(parents=True)
    (state / "flow_summary.json").write_text(
        json.dumps({"flows": []}), encoding="utf-8"
    )
    (state / "nodes_index.json").write_text(
        json.dumps({"nodes": [
            *({"id": f"Query-{i}", "query_preview": True} for i in range(1, n + 1)),
            {"id": "CodeTask-1"},
        ]}),
        encoding="utf-8",
    )
    return state


def _politica(state: Path, valor: str) -> tuple[InterviewCard, CardAnswers]:
    card = post_analysis.build_query_policy_card(state)
    ans = _answer(card, {"Q-B2-4Q": valor})
    validate_answers(card, ans)
    return card, ans


def test_excluir_todas_ignora_las_consultas_de_una(tmp_path: Path) -> None:
    """Una respuesta decide por las N: eso es lo que compra la tarjeta única."""
    state = _state_consultas(tmp_path, n=3)

    ignored, notes = apply._scope_decisions(state, [_politica(state, "Excluir todas")])

    assert ignored == {"Query-1", "Query-2", "Query-3"}
    assert notes == {}, "una consulta tiene código: no lleva translation_notes"


def test_migrar_todas_no_ignora_ninguna(tmp_path: Path) -> None:
    state = _state_consultas(tmp_path, n=3)

    ignored, _ = apply._scope_decisions(
        state, [_politica(state, "Migrar todas a un notebook aparte")]
    )

    assert ignored == set()


def test_revisar_deja_decidir_a_las_tarjetas_de_detalle(tmp_path: Path) -> None:
    """La política de revisar no excluye nada por sí misma; deciden las N."""
    state = _state_consultas(tmp_path, n=3)
    collected = [_politica(state, "Revisar una por una")]

    solo_politica, _ = apply._scope_decisions(state, collected)
    assert solo_politica == set(), "revisar no es excluir"

    elecciones = {"Query-1": "Descartar", "Query-2": "Agregar al notebook de consultas",
                  "Query-3": "Descartar"}
    for card in post_analysis.build_query_review_cards(state):
        nid = card.card_id.removeprefix("B2-scope:query:")
        ans = _answer(card, {f"Q-B2-4-{nid}": elecciones[nid]})
        validate_answers(card, ans)
        collected.append((card, ans))

    ignored, notes = apply._scope_decisions(state, collected)
    assert ignored == {"Query-1", "Query-3"}
    assert notes == {}
