"""Lógica condicional de los builders de entrevista (core/interview)."""

from __future__ import annotations

import json
from pathlib import Path

import yaml

from sas_migrator.core.interview import post_analysis


def _state(tmp_path: Path, **artifacts) -> Path:
    state = tmp_path / "state"
    state.mkdir(parents=True, exist_ok=True)
    for name, data in artifacts.items():
        (state / f"{name}.json").write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8"
        )
    return state


def test_cell_logging_card_recommendation_follows_config(tmp_path: Path) -> None:
    """B5b siempre se presenta; el config solo mueve la recomendación."""
    state = _state(tmp_path)

    card = post_analysis.build_cell_logging_card(state)  # sin config → False
    assert card.questions[0].recommended_default == "No, notebooks sin logging"
    assert card.questions[0].options == post_analysis.CELL_LOGGING_OPTIONS

    (tmp_path / "project_config.yaml").write_text(
        "translation:\n  cell_logging: true\n", encoding="utf-8"
    )
    card = post_analysis.build_cell_logging_card(state)
    assert card.questions[0].recommended_default == "Sí, agregar logging de resultados"
    assert card.questions[0].evidence == [
        "project_config.yaml: translation.cell_logging = true"
    ]


def test_confirmed_prefix_does_not_generate_resolution_card(tmp_path: Path) -> None:
    """Un libref confirmado por LIBNAME está resuelto — no se pregunta."""
    state = _state(
        tmp_path,
        db_evidence={
            "librefs": [
                {
                    "libref": "GG",
                    "source": "libname_statement",
                    "engine_hint": "ODBC",
                    "table_count": 2,
                    "node_count": 2,
                    "tables": [
                        {"table": "IN", "access": "read", "node_ids": ["CodeTask-1"]},
                        {"table": "OUT", "access": "write", "node_ids": ["CodeTask-1"]},
                    ],
                }
            ],
            "unverified_prefixes": [],
            "connect_to_statements": [],
        },
        nodes_index={"nodes": []},
    )
    assert post_analysis.build_placement_resolution_cards(state) == []
    # pero el bloque B4b sí abre (hay BD involucrada)
    assert post_analysis.build_db_step1_card(state) is not None


def test_unverified_prefix_generates_one_card_per_cause(tmp_path: Path) -> None:
    state = _state(
        tmp_path,
        db_evidence={
            "librefs": [],
            "unverified_prefixes": [
                {"prefix": "SRC", "node_ids": ["CodeTask-1", "Query-1"], "tables": ["V"]},
                {"prefix": "XX", "node_ids": ["CodeTask-2"], "tables": ["T"]},
            ],
            "connect_to_statements": [],
        },
        nodes_index={
            "nodes": [
                {
                    "id": "CodeTask-1",
                    "placement": "ambiguous",
                    "placement_reasons": ["librefs sin confirmar como BD o ruta: ['SRC']"],
                }
            ]
        },
    )
    cards = post_analysis.build_placement_resolution_cards(state)
    assert [c.card_id for c in cards] == ["B4b:resolve:SRC", "B4b:resolve:XX"]
    src = cards[0]
    assert any("CodeTask-1" in line for q in src.questions for line in q.evidence), (
        "la tarjeta debe nombrar los nodos afectados como evidencia"
    )


def _node(state: Path, nid: str, code: str) -> None:
    (state / "nodes").mkdir(exist_ok=True)
    (state / "nodes" / f"{nid}.json").write_text(
        json.dumps({"id": nid, "label": nid, "code": code}), encoding="utf-8"
    )


def test_b4d_pregunta_solo_si_hay_nodos_enteramente_en_bd(tmp_path: Path) -> None:
    """La tarjeta B4d convierte translation.default_target en decisión del
    usuario — pero solo cuando la respuesta cambia algo: sin nodos elegibles
    (o sin BD) preguntar sería decorativo."""
    state = _state(tmp_path, db_evidence={"librefs": []})
    _node(state, "CodeTask-SQL",
          "proc sql; create table gg.out as select * from gg.ventas; quit;")
    _node(state, "CodeTask-XLS",
          "proc import datafile='c:/x.xlsx' out=work.t dbms=xlsx; run;")
    _node(state, "CodeTask-SORT",
          "proc sort data=gg.ventas out=gg.ordenado; by total; run;")

    # Sin ningún prefijo BD: no hay dónde correr SQL → sin tarjeta.
    assert post_analysis.build_execution_target_card(state, []) is None

    card = post_analysis.build_execution_target_card(state, ["GG"])
    assert card is not None
    q = card.questions[0]
    assert q.id == "Q-B4d-1"
    assert q.options == post_analysis.EXECUTION_TARGET_OPTIONS
    # default_target sql (default del config) → la recomendada es SQL.
    assert q.recommended_default == post_analysis.EXECUTION_TARGET_OPTIONS[0]
    # Honestidad: dice cuántos son elegibles y cuántos NO cambian.
    assert "1 nodo(s)" in q.text
    assert any("no cambia" in line for line in q.evidence), q.evidence

    # Si el único nodo con BD es el PROC SORT (orden de filas), no hay
    # elegibles enteros → tampoco se pregunta.
    (state / "nodes" / "CodeTask-SQL.json").unlink()
    assert post_analysis.build_execution_target_card(state, ["GG"]) is None


def _node_io(state: Path, nid: str, inputs: list[str], outputs: list[str]) -> None:
    (state / "nodes").mkdir(exist_ok=True)
    (state / "nodes" / f"{nid}.json").write_text(
        json.dumps({
            "id": nid, "label": nid, "code": "",
            "inputs": inputs, "outputs": outputs,
        }),
        encoding="utf-8",
    )


def _temp_table_state(tmp_path: Path) -> Path:
    """Dos nodos con un WORK BD-born: uno lo crea y consume (caso EJEC_CGR),
    otro solo lo consume (caso EJEC_CGR_I, cruza nodos)."""
    state = _state(
        tmp_path,
        db_evidence={
            "librefs": [{"libref": "GG", "source": "libname_statement"}],
            "unverified_prefixes": [],
            "connect_to_statements": [],
        },
        nodes_index={
            "nodes": [
                {"id": "CodeTask-4a", "placement": "sql_pushdown"},
                {"id": "CodeTask-2b", "placement": "sql_pushdown"},
            ]
        },
    )
    _node_io(state, "CodeTask-4a",
             inputs=["GG.EJECUCION", "WORK.EJEC"], outputs=["WORK.EJEC"])
    _node_io(state, "CodeTask-2b",
             inputs=["WORK.EJEC", "GG.CR18"], outputs=["GG.SALIDA"])
    return state


def test_temp_table_policy_card_solo_con_target_sql_y_candidatos(tmp_path: Path) -> None:
    state = _temp_table_state(tmp_path)

    # Con target pandas la pregunta sería decorativa: WORK ya es memoria.
    assert post_analysis.build_temp_table_policy_card(
        state, [], execution_target="pandas"
    ) is None

    card = post_analysis.build_temp_table_policy_card(
        state, [], execution_target="sql"
    )
    assert card is not None
    q = card.questions[0]
    assert q.id == "Q-B4d-2"
    assert q.options == post_analysis.TEMP_TABLE_POLICY_OPTIONS
    # temp_table_strategy session_sql (default del config) → sesión recomendada.
    assert q.recommended_default == post_analysis.TEMP_TABLE_POLICY_OPTIONS[0]
    assert any("WORK.EJEC" in line for line in q.evidence), q.evidence
    # El caso que cruza nodos se nombra: es donde la coherencia importa más.
    assert any("CodeTask-4a → CodeTask-2b" in line for line in q.evidence), q.evidence

    # Sin candidatos (el WORK no nace de la base) no se pregunta.
    _node_io(state, "CodeTask-4a",
             inputs=["WORK.OTRA", "WORK.EJEC"], outputs=["WORK.EJEC"])
    assert post_analysis.build_temp_table_policy_card(
        state, [], execution_target="sql"
    ) is None


def test_temp_table_node_cards_evidencia_y_scope(tmp_path: Path) -> None:
    state = _temp_table_state(tmp_path)

    cards = post_analysis.build_temp_table_node_cards(state, [])
    assert [c.card_id for c in cards] == ["B4d:tmp:CodeTask-2b", "B4d:tmp:CodeTask-4a"]
    por_id = {c.card_id: c for c in cards}
    q4a = por_id["B4d:tmp:CodeTask-4a"].questions[0]
    assert q4a.id == "Q-B4d-T-CodeTask-4a"
    assert q4a.options == post_analysis.TEMP_TABLE_OPTIONS
    assert any("crea WORK.EJEC desde GG.EJECUCION" in line for line in q4a.evidence)
    q2b = por_id["B4d:tmp:CodeTask-2b"].questions[0]
    assert any("creado en otro nodo" in line for line in q2b.evidence), q2b.evidence

    # El lote acota: fuera de scope no se pregunta.
    solo_4a = post_analysis.build_temp_table_node_cards(
        state, [], scope={"CodeTask-4a"}
    )
    assert [c.card_id for c in solo_4a] == ["B4d:tmp:CodeTask-4a"]


def _dataset_files_state(tmp_path: Path) -> Path:
    """Un nodo que lee un `.sas7bdat` por ruta y otro que escribe otro."""
    state = _state(
        tmp_path,
        db_evidence={
            "librefs": [
                {"libref": "TABLAS", "source": "libname_statement",
                 "tables": [{"table": "A"}, {"table": "B"}]},
                {"libref": "GOB", "source": "libname_statement", "tables": [{"table": "C"}]},
            ],
            "unverified_prefixes": [],
            "connect_to_statements": [],
        },
        nodes_index={"nodes": [{"id": "CodeTask-1", "placement": "hybrid"}]},
    )
    _node(state, "CodeTask-1",
          "proc sql; create table tablas.t as select * from "
          "'/sasdata/02_PRE/BD_CTSI_CIERRE.sas7bdat'; quit;")
    _node(state, "CodeTask-2",
          "data '/sasdata/03_RES/SALIDA.sas7bdat'; set tablas.t; run;")
    return state


def test_b4e_pregunta_solo_si_el_flujo_cita_un_sas7bdat(tmp_path: Path) -> None:
    """El SAS leía esas rutas de disco porque él era el motor; en la migración
    o hay que ingestarlas o ya son tablas, y el código no lo dice. Sin evidencia
    la tarjeta no se abre (ADR-0004)."""
    vacio = _state(
        tmp_path,
        db_evidence={"librefs": [{"libref": "TABLAS", "source": "libname_statement"}]},
    )
    _node(vacio, "CodeTask-1", "proc sql; create table tablas.t as select 1; quit;")
    assert post_analysis.build_dataset_files_card(vacio) is None

    state = _dataset_files_state(tmp_path / "con")
    card = post_analysis.build_dataset_files_card(state)
    assert card is not None and card.card_id == "B4e:dataset-files"

    q1, q2 = card.questions
    assert q1.id == "Q-B4e-1" and q1.options == post_analysis.DATASET_FILE_OPTIONS
    # dataset_file_strategy db_table (default del config) → la recomendada.
    assert q1.recommended_default == post_analysis.DATASET_FILE_OPTIONS[0]
    assert any("BD_CTSI_CIERRE" in e for e in q1.evidence)
    # El nombre que tendría la tabla se muestra ANTES de contestar.
    assert any("TABLAS.BD_CTSI_CIERRE" in e for e in q1.evidence)
    # Las dos consecuencias que la respuesta decide, dichas de frente.
    assert any("NO corren en la base" in e for e in q1.evidence), q1.evidence
    assert any("SALIDA" in e and "ESCRIBEN" in e for e in q1.evidence), q1.evidence

    # La base default es la que más tablas aporta, no la primera alfabética.
    assert q2.id == "Q-B4e-2" and q2.recommended_default == "TABLAS"
    assert not q2.required, "Enter deja el default que la tarjeta ya mostró"

    # El lote acota: el nodo fuera de scope no aporta evidencia.
    solo_1 = post_analysis.build_dataset_files_card(state, scope={"CodeTask-1"})
    assert not any("SALIDA" in e for e in solo_1.questions[0].evidence)


def test_b4e_avisa_cuando_dos_archivos_caerian_en_la_misma_tabla(tmp_path: Path) -> None:
    """El nombre sale del archivo: dos homónimos en carpetas distintas se
    fusionan sin ruido. Si son datos distintos, enterarse con la tabla ya
    mezclada es tarde — y el aviso trae la forma exacta de separarlos."""
    state = _dataset_files_state(tmp_path)
    _node(state, "CodeTask-3",
          "proc sql; create table tablas.z as select * from "
          "'/sas/SINTESIS/PreSintesis/holding_c.sas7bdat'; quit;")
    _node(state, "CodeTask-4",
          "proc sql; create table tablas.w as select * from "
          "'/sas/02_CNSI/02_PRE_SINTESIS/holding_c.sas7bdat'; quit;")

    q = post_analysis.build_dataset_files_card(state).questions[0]
    aviso = next((e for e in q.evidence if e.startswith("OJO:")), "")
    # La cola que se muestra distingue de verdad Y es una clave de override
    # válida: el usuario copia lo que ve. Nombrar la carpeta contenedora sola
    # no sirve cuando las dos se llaman igual.
    assert "PreSintesis/holding_c" in aviso and "02_PRE_SINTESIS/holding_c" in aviso
    assert "separalos calificando" in aviso, "el remedio, no solo el diagnóstico"

    # Sin homónimos no hay aviso: la tarjeta no inventa problemas.
    (state / "nodes" / "CodeTask-4.json").unlink()
    q = post_analysis.build_dataset_files_card(state).questions[0]
    assert not any(e.startswith("OJO:") for e in q.evidence)


def test_b4e_no_promete_separar_lo_que_solo_difiere_en_mayusculas(tmp_path: Path) -> None:
    """`t_aj_..._AF32` y `t_aj_..._af32` en la misma carpeta: para la base es UN
    nombre, así que ninguna clave de override los separa. Mandar a escribir una
    excepción que no hace nada sería peor que no avisar."""
    state = _dataset_files_state(tmp_path)
    for nid, grafia in (("CodeTask-3", "t_aj_AF32"), ("CodeTask-4", "t_aj_af32")):
        _node(state, nid, "proc sql; create table tablas.z as select * from "
                          f"'/sas/DCVRES/{grafia}.sas7bdat'; quit;")

    q = post_analysis.build_dataset_files_card(state).questions[0]
    aviso = next(e for e in q.evidence if "grafías" in e)
    assert "t_aj_AF32" in aviso and "t_aj_af32" in aviso
    assert "otro nombre a uno en la base" in aviso
    assert not any("separalos calificando" in e for e in q.evidence)


def test_b4e_no_pregunta_sin_una_base_a_la_que_mandarlos(tmp_path: Path) -> None:
    """«Ya son tablas» contra un proyecto sin librefs de BD sería un nombre
    calificado contra una conexión que no existe."""
    state = _dataset_files_state(tmp_path)
    (state / "db_evidence.json").write_text(
        json.dumps({"librefs": [], "unverified_prefixes": [], "connect_to_statements": []}),
        encoding="utf-8",
    )
    assert post_analysis.build_dataset_files_card(state) is None
    # Un prefijo confirmado como BD en ESTA entrevista alcanza.
    card = post_analysis.build_dataset_files_card(state, confirmed=["TABLAS"])
    assert card is not None


def test_b4e_recomienda_lo_que_dice_el_config(tmp_path: Path) -> None:
    state = _dataset_files_state(tmp_path)
    (tmp_path / "project_config.yaml").write_text(
        "translation:\n  dataset_file_strategy: file\n", encoding="utf-8"
    )
    card = post_analysis.build_dataset_files_card(state)
    assert card.questions[0].recommended_default == post_analysis.DATASET_FILE_OPTIONS[1]


def test_no_db_evidence_no_b4b_block(tmp_path: Path) -> None:
    state = _state(
        tmp_path,
        db_evidence={"librefs": [], "unverified_prefixes": [], "connect_to_statements": []},
    )
    assert post_analysis.build_db_step1_card(state) is None
    assert post_analysis.build_placement_resolution_cards(state) == []


def test_no_migratable_flows_no_scope_card(tmp_path: Path) -> None:
    state = _state(tmp_path, flow_summary={"flows": []})
    assert post_analysis.build_scope_flows_card(state) is None


def test_elegir_flujos_nunca_excluye(tmp_path: Path) -> None:
    """Una sola pregunta de flujos, y es la del lote: lo que no entra queda
    pendiente. Convivían dos listas idénticas —una descartaba para siempre, la
    otra solo postergaba— y en pantalla eran indistinguibles."""
    state = _state(
        tmp_path,
        flow_summary={
            "flows": [
                {"pfd_id": "PFD-1", "pfd_label": "Uno", "node_count": 3,
                 "node_ids": ["A"], "migratable_candidate": True},
                {"pfd_id": "PFD-2", "pfd_label": "Dos", "node_count": 4,
                 "node_ids": ["B"], "migratable_candidate": True},
            ]
        },
        flow_graph={"edges": []},
        nodes_index={"nodes": []},
    )
    card = post_analysis.build_scope_flows_card(state)
    assert card is not None
    ids = [q.id for q in card.questions]
    # Q-B2-1 (exclusión definitiva) y Q-B2-3 (nodo sin uso, sin consumidor)
    # ya no existen: la única pregunta de flujos es la del lote.
    assert ids == ["Q-B2-1L"]
    lote = card.questions[0]
    assert "quedan pendientes" in lote.text
    assert lote.options == ["Uno (3 nodos) · PFD-1", "Dos (4 nodos) · PFD-2"]


def test_un_solo_flujo_no_pregunta_por_lote(tmp_path: Path) -> None:
    """Sin nada que repartir, la pregunta del lote es ruido."""
    state = _state(
        tmp_path,
        flow_summary={
            "flows": [
                {"pfd_id": "PFD-1", "pfd_label": "Uno", "node_count": 3,
                 "node_ids": ["A"], "migratable_candidate": True}
            ]
        },
        flow_graph={"edges": []},
        nodes_index={"nodes": []},
    )
    # Con un solo flujo y sin huérfanos no queda pregunta alguna: la tarjeta
    # entera desaparece (Q-B2-3 se eliminó por no tener consumidor).
    assert post_analysis.build_scope_flows_card(state) is None


def test_pocas_tarjetas_no_ameritan_politica() -> None:
    """La tarjeta de política existe para colapsar N interrupts; con 1 o 2 es
    puro overhead — no aparece."""
    from sas_migrator.core.models.interview import InterviewCard, Question

    def _c(i: int) -> InterviewCard:
        return InterviewCard(
            card_id=f"B2-scope:native:N{i}", interview_type="post_analysis",
            phase=4, block_id="B2-scope", title=f"Nodo {i}",
            questions=[Question(id=f"Q-B2-4-N{i}", text="¿?",
                                options=["Traducir a mano", "Excluir de la migración"],
                                recommended_default="Excluir de la migración")],
        )

    assert post_analysis.build_codeless_policy_card([_c(1), _c(2)]) is None
    politica = post_analysis.build_codeless_policy_card([_c(1), _c(2), _c(3)])
    assert politica is not None
    assert politica.questions[0].recommended_default == \
        post_analysis.CODELESS_POLICY_OPTIONS[1], "aprobar en bloque es opt-in, no Enter"
    assert "3 nodo(s)" in politica.questions[0].text


def test_politica_de_mejoras_solo_con_riesgo_bajo_suficiente(tmp_path: Path) -> None:
    """~20 interrupts idénticos en una migración real; el bloque solo cubre
    las de riesgo bajo y revisar sigue siendo el default."""
    state = tmp_path / "state"
    state.mkdir()
    fichas = [
        {"id": f"M-{i:03d}", "category": "quality", "title": f"Mejora {i}",
         "description": "d", "justification": "j", "impact": "low",
         "effort": "low", "risk": "low" if i < 4 else "medium",
         "recommendation": "r", "affected_nodes": [], "status": "proposed"}
        for i in range(1, 6)
    ]
    (state / "improvements_proposed.yaml").write_text(
        yaml.safe_dump({"improvements": fichas}), encoding="utf-8"
    )
    card = post_analysis.build_improvement_policy_card(state)
    assert card is not None
    assert "3 son de riesgo bajo" in card.questions[0].text.replace("; 3", "3") or \
        "3" in card.questions[0].text
    assert card.questions[0].recommended_default == \
        post_analysis.IMPROVEMENT_POLICY_OPTIONS[1]
    # solo las bajas van en la evidencia
    assert all("riesgo low" in e for e in card.questions[0].evidence)

    # sin suficientes bajas, no hay política que ofrecer
    for f in fichas:
        f["risk"] = "medium"
    (state / "improvements_proposed.yaml").write_text(
        yaml.safe_dump({"improvements": fichas}), encoding="utf-8"
    )
    assert post_analysis.build_improvement_policy_card(state) is None


def test_los_huerfanos_se_presentan_con_su_nombre(tmp_path: Path) -> None:
    """Q-B2-2 pide aprobar EXCLUIR nodos de la migración: con el id pelado el
    usuario no puede saber qué está descartando."""
    state = _state(
        tmp_path,
        flow_summary={
            "flows": [
                {"pfd_id": "PFD-1", "pfd_label": "Uno", "node_count": 2,
                 "node_ids": ["A", "B"], "migratable_candidate": True},
            ]
        },
        flow_graph={"edges": [{"source": "A", "target": "B"}]},
        nodes_index={"nodes": [
            {"id": "A"}, {"id": "B"},
            {"id": "CodeTask-9", "label": "Respaldo mensual viejo"},
            {"id": "CodeTask-8"},  # sin label en EG: queda el id, no un vacío
        ]},
    )
    card = post_analysis.build_scope_flows_card(state)
    huerfanos = next(q for q in card.questions if q.id == "Q-B2-2")
    assert (
        "flow_graph.json: Respaldo mensual viejo (CodeTask-9) sin aristas"
        in huerfanos.evidence
    )
    assert "flow_graph.json: CodeTask-8 sin aristas" in huerfanos.evidence


def _state_con_plan(tmp_path: Path) -> Path:
    """Dos flujos, un plan que los cubre a los dos (el gate 5 lo exige así)."""
    state = _state(
        tmp_path,
        flow_summary={
            "flows": [
                {"pfd_id": "PFD-1", "pfd_label": "Uno", "node_count": 2,
                 "node_ids": ["A", "B"], "migratable_candidate": True},
                {"pfd_id": "PFD-2", "pfd_label": "Dos", "node_count": 1,
                 "node_ids": ["C"], "migratable_candidate": True},
            ]
        },
        nodes_index={
            "nodes": [
                {"id": "A", "pfd_id": "PFD-1"},
                {"id": "B", "pfd_id": "PFD-1"},
                {"id": "C", "pfd_id": "PFD-2"},
            ]
        },
        translation_plan={
            "targets": [
                {"node_id": "A", "pfd_id": "PFD-1", "notebook_path": "output/NB-01_uno.ipynb"},
                {"node_id": "B", "pfd_id": "PFD-1", "notebook_path": "output/NB-01_uno.ipynb"},
                {"node_id": "C", "pfd_id": "PFD-2", "notebook_path": "output/NB-02_dos.ipynb"},
            ],
            "ignored_nodes": [],
            "global_improvements": [],
            "assumptions": [],
        },
    )
    return state


def test_aprobacion_sin_lotes_habla_del_plan_entero(tmp_path: Path) -> None:
    from sas_migrator.core.interview import plan_approval

    card = plan_approval.build_plan_card(_state_con_plan(tmp_path))
    assert card.transition == "El plan está listo. Una sola decisión:"
    ev = card.questions[0].evidence
    assert ev[0] == "translation_plan.json: 3 nodo(s) en 2 notebook(s)"
    assert "quedan pendientes" not in " ".join(ev)


def test_aprobacion_con_lote_habla_del_lote(tmp_path: Path) -> None:
    """Anunciar el plan entero tres tarjetas después de elegir un flujo se lee
    como que la elección se perdió."""
    from sas_migrator.core import batches
    from sas_migrator.core.interview import plan_approval

    state = _state_con_plan(tmp_path)
    batches.open_next(state, ["PFD-1"], ["Uno"])

    card = plan_approval.build_plan_card(state)
    # Sin la cola de pendientes: la evidencia ya los lista con sus nodos, y la
    # tarjeta no puede decir dos veces lo mismo en cinco líneas.
    assert card.transition == "Lote 1 · Uno (2 nodos)"
    ev = card.questions[0].evidence
    assert ev[0] == "este lote traduce: 2 nodo(s) en 1 notebook(s)"
    assert "notebook: output/NB-01_uno.ipynb" in ev
    # El notebook del flujo diferido no se anuncia: no se va a generar ahora.
    assert "notebook: output/NB-02_dos.ipynb" not in ev
    assert "quedan pendientes: 1 flujo(s) (1 nodos)" in ev
    # Y la numeración del plan no se toca: NB-02 sigue reservado para Dos.
    plan = json.loads((state / "translation_plan.json").read_text(encoding="utf-8"))
    assert {t["node_id"] for t in plan["targets"]} == {"A", "B", "C"}


def test_low_confidence_mapping_becomes_pending_question(tmp_path: Path) -> None:
    state = _state(
        tmp_path,
        file_mapping={
            "mappings": [
                {"file_path": "a.xlsx", "node_id": None, "confidence": 0.0},
                {"file_path": "b.csv", "node_id": "CodeTask-1", "confidence": 0.9},
            ]
        },
    )
    card = post_analysis.build_mapping_card(state)
    assert card is not None
    ids = [q.id for q in card.questions]
    assert "Q-B1M-1" in ids and "Q-B1M-2" in ids
    low_q = next(q for q in card.questions if q.id == "Q-B1M-2")
    assert low_q.required is False, "los matches de baja confianza no bloquean"


def test_match_ya_resuelto_por_el_matcher_no_se_pregunta(tmp_path: Path) -> None:
    """`needs_confirmation: false` es el matcher diciendo que ya lo resolvió.

    Confianza baja no es lo mismo que duda: un archivo que el matcher descartó
    con su razón no genera Q-B1M-2. Pero tampoco se omite en silencio — queda
    como evidencia del cierre del bloque, la pregunta que sirve para desmentirlo.
    """
    state = _state(
        tmp_path,
        file_mapping={
            "mappings": [
                {
                    "file_path": "input/data/salidas_2023.csv",
                    "node_id": None,
                    "confidence": 0.0,
                    "needs_confirmation": False,
                    "reasons": ["es una salida del propio SAS, no una entrada"],
                }
            ]
        },
    )
    card = post_analysis.build_mapping_card(state)
    assert card is not None
    assert [q.id for q in card.questions] == ["Q-B1M-3"], (
        "sin matches que confirmar, solo queda la pregunta de cierre"
    )
    cierre = card.questions[0]
    assert any("salidas_2023.csv" in e and "descartado" in e for e in cierre.evidence)


def _state_con_consultas(
    tmp_path: Path, n_queries: int = 2, atadas_a_work: tuple[int, ...] = ()
) -> Path:
    state = _state(
        tmp_path,
        nodes_index={
            "nodes": [
                *(
                    {
                        "id": f"Query-{i}",
                        "label": f"Query Builder {i}",
                        "node_type": "QUERY",
                        "pfd_label": "Salidas",
                        "requires_manual_review": True,
                        "query_preview": True,
                    }
                    for i in range(1, n_queries + 1)
                ),
                {
                    "id": "ImportTask-1",
                    "label": "Importar Excel",
                    "node_type": "IMPORT",
                    "native_task": True,
                },
            ]
        },
    )
    (state / "nodes").mkdir()
    for i in range(1, n_queries + 1):
        (state / "nodes" / f"Query-{i}.json").write_text(
            json.dumps(
                {
                    "code": "PROC SQL;\n  CREATE TABLE WORK.QUERY_FOR_X AS\n"
                    f"  SELECT DISTINCT t1.REGION FROM SRC.C{i} t1;\nQUIT;",
                    "inputs": ["WORK.PREVIA"] if i in atadas_a_work else [f"SRC.C{i}"],
                    "metadata": {"code_from_last_run": True},
                }
            ),
            encoding="utf-8",
        )
    return state


def test_las_consultas_se_deciden_con_una_pregunta_no_con_N(tmp_path: Path) -> None:
    """28 consultas son 28 repeticiones de la misma decisión: se pregunta una vez."""
    state = _state_con_consultas(tmp_path, n_queries=4)

    card = post_analysis.build_query_policy_card(state)
    assert card is not None
    assert [q.id for q in card.questions] == ["Q-B2-4Q"], "una pregunta, no una por nodo"
    question = card.questions[0]
    assert question.options == post_analysis.QUERY_POLICY_OPTIONS
    assert question.recommended_default == "Excluir todas"
    assert "(4)" in card.title
    assert any("no corta la cadena" in e for e in question.evidence), (
        "el default de excluir se sostiene en que no cortan la cadena"
    )

    # Las consultas ya no viajan con las tareas nativas: esa tarjeta pide una
    # descripción a mano, y una consulta con SQL no tiene nada que describir.
    nativas = post_analysis.build_codeless_node_cards(state)
    assert [c.card_id for c in nativas] == ["B2-scope:native:ImportTask-1"]
    assert nativas[0].questions[0].recommended_default == "Traducir a mano"


def test_nodo_sin_payload_recomienda_excluir_no_traducir(tmp_path: Path) -> None:
    """Nativa y nodo vacío son dos casos, no uno: el default es el opuesto.

    Una nativa esconde su lógica en la configuración del asistente, así que
    describirla recupera un paso real. Un CodeTask declarado en project.xml
    sin ``code.sas`` en el .egp está vacío en el origen: recomendar «traducir
    a mano» le pide al usuario que describa de memoria un nodo que no corre.
    """
    state = _state(
        tmp_path,
        nodes_index={
            "nodes": [
                {
                    "id": "CodeTask-vacio",
                    "label": "Salida_Actual",
                    "node_type": "OTHER",
                    "pfd_label": "Proceso Sit_Patri_MUN",
                    "requires_manual_review": True,
                    "native_task": False,
                    "loc": 0,
                    "n_inputs": 0,
                    "n_outputs": 0,
                },
                {
                    "id": "ImportTask-1",
                    "label": "Importar Excel",
                    "node_type": "IMPORT",
                    "native_task": True,
                },
            ]
        },
    )

    cards = post_analysis.build_codeless_node_cards(state)
    assert [c.card_id for c in cards] == [
        "B2-scope:native:ImportTask-1",
        "B2-scope:codeless:CodeTask-vacio",
    ], "las nativas primero: son las únicas que piden trabajo del usuario"

    nativa, vacio = cards
    assert nativa.questions[0].recommended_default == "Traducir a mano"
    assert vacio.questions[0].recommended_default == "Excluir de la migración"
    assert "Nodo sin código en el .egp" in vacio.title, (
        "llamarlo 'tarea nativa de EG' es la confusión que justifica el default"
    )
    # Mismas opciones y mismo id de pregunta: apply.py aplica las dos igual.
    assert vacio.questions[0].options == post_analysis.CODELESS_OPTIONS
    assert vacio.questions[0].id == "Q-B2-4-CodeTask-vacio"
    assert any("no trae su code.sas" in e for e in vacio.questions[0].evidence)
    assert [(c.progress.index, c.progress.total) for c in cards] == [(1, 2), (2, 2)]


def test_consulta_sin_payload_dice_que_el_log_tampoco_la_trae(tmp_path: Path) -> None:
    """La evidencia nombra la fuente que faltó, no una genérica."""
    state = _state(
        tmp_path,
        nodes_index={
            "nodes": [
                {
                    "id": "Query-9",
                    "label": "Consulta sin payload",
                    "node_type": "QUERY",
                    "pfd_label": "Salidas",
                    "requires_manual_review": True,
                    "query_preview": False,
                }
            ]
        },
    )

    (card,) = post_analysis.build_codeless_node_cards(state)
    assert card.card_id == "B2-scope:codeless:Query-9"
    assert any(
        "log de la última corrida" in e for e in card.questions[0].evidence
    ), "el rescate desde el log de EG existe; si falló, hay que decirlo"


def test_sin_consultas_no_hay_tarjeta_de_politica(tmp_path: Path) -> None:
    """Sin evidencia no hay tarjeta (ADR-0004)."""
    state = _state(tmp_path, nodes_index={"nodes": [{"id": "CodeTask-1"}]})
    assert post_analysis.build_query_policy_card(state) is None
    assert post_analysis.build_query_review_cards(state) == []


def test_revisar_abre_una_tarjeta_por_consulta_con_su_sql(tmp_path: Path) -> None:
    """Revisar es de a una: cada respuesta queda en el checkpoint al contestarla."""
    state = _state_con_consultas(tmp_path, n_queries=4)

    cards = post_analysis.build_query_review_cards(state)
    assert [c.card_id for c in cards] == [f"B2-scope:query:Query-{i}" for i in range(1, 5)]
    assert [(c.progress.index, c.progress.total) for c in cards] == [
        (1, 4), (2, 4), (3, 4), (4, 4)
    ]
    # Cada tarjeta trae SU propio SQL: separar no es perder el contexto.
    assert [c.questions[0].context.count("SRC.C") for c in cards] == [1, 1, 1, 1]
    question = cards[0].questions[0]
    assert question.id == "Q-B2-4-Query-1", "el node_id viaja en el id de la pregunta"
    assert question.options == post_analysis.QUERY_REVIEW_OPTIONS
    assert question.recommended_default == "Descartar"
    assert any("ÚLTIMA ejecución" in e for e in question.evidence)


def test_la_consulta_atada_a_work_lo_dice_en_su_evidencia(tmp_path: Path) -> None:
    """Aceptarla no la manda al notebook aparte, y el usuario tiene que saberlo."""
    state = _state_con_consultas(tmp_path, n_queries=2, atadas_a_work=(2,))

    cards = post_analysis.build_query_review_cards(state)
    portable, atada = cards[0].questions[0], cards[1].questions[0]
    assert not any("WORK.PREVIA" in e for e in portable.evidence)
    assert any("WORK.PREVIA" in e and "atada a su flujo" in e for e in atada.evidence)
