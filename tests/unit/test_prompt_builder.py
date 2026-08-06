"""prompt_builder: el traductor recibe TODO el contexto que el proyecto sabe.

La corrida real mostró al modelo quejándose en sus propios warnings de no
conocer conexiones, mejoras ni datasets. Estos tests fijan el contrato: qué
viaja en el system (estable, cacheable) y qué en el user (por nodo).
"""

from __future__ import annotations

import json

from sas_migrator.llm import prompt_builder


def _target() -> dict:
    return {
        "node_id": "CodeTask-1",
        "node_label": "Carga",
        "strategy": "pandas",
        "placement": "pandas",
        "dependencies": ["CodeTask-0"],
        "approved_improvements": ["M-001"],
        "input_datasets": ["GG.CLIENTES", "WORK.BASE"],
        "output_datasets": ["WORK.RESULT"],
        "output_tables": ["GG.SALIDA"],
        "macro_params": ["ANIO"],
    }


# ── bloque de contexto del proyecto ─────────────────────────────────────────

def test_project_context_none_si_no_hay_nada() -> None:
    assert prompt_builder.build_project_context(
        connections=[], improvements=[], macro_param_values={}
    ) is None


def test_project_context_es_determinista_y_completo() -> None:
    kwargs = dict(
        connections=[{"alias": "GG", "database": "Gestion", "role": "source",
                      "tables": ["CLIENTES", "SALIDA"]}],
        improvements=[{"id": "M-001", "title": "Idempotencia",
                       "description": "borrar el período antes de insertar",
                       "affected_nodes": ["CodeTask-1"]}],
        macro_param_values={"ANIO": 2026, "TRIM": 1},
    )
    block = prompt_builder.build_project_context(**kwargs)
    assert block == prompt_builder.build_project_context(**kwargs), "cacheable"
    assert "`GG` → database `Gestion`" in block
    assert "M-001" in block and "CodeTask-1" in block
    assert "&ANIO = 2026" in block and "&TRIM = 1" in block


def test_translation_system_agrega_el_bloque_de_proyecto() -> None:
    base = prompt_builder.build_translation_system()
    con_contexto = prompt_builder.build_translation_system("# Contexto del proyecto")
    assert len(base) == len(con_contexto) - 1
    assert con_contexto[-1] == "# Contexto del proyecto"
    # el bloque 1 (contrato + patrones) es idéntico entre proyectos
    assert base[0] == con_contexto[0]


def test_translation_system_son_tres_bloques_con_fewshot() -> None:
    blocks = prompt_builder.build_translation_system("# ctx")
    assert len(blocks) == 3
    contrato, fewshot, ctx = blocks
    assert "patrones" in contrato.lower() or "NodeTranslation" in contrato
    assert "Ejemplos de traducción" in fewshot
    # un ejemplo por strategy principal, con el anti-patrón clave a la vista
    assert "data-step-merge" in fewshot          # pandas
    assert "DELETE FROM" in fewshot              # pushdown idempotente, no DROP
    assert "macro-utility" in fewshot            # utility sin I/O
    assert fewshot == prompt_builder.build_translation_system()[1], "determinista"


# ── logging por celda (decisión B5b) ────────────────────────────────────────

def test_fewshot_off_no_contiene_log_y_conserva_la_forma_original() -> None:
    """Invariante del strip: la variante OFF es la de siempre — sin `_log`,
    sin el binding `res = ` del pushdown. Protege evals grabados y cache."""
    off = prompt_builder._read_fewshot(False)
    assert "_log" not in off
    assert "res = conn.execute" not in off
    assert "res = work_conn.execute" not in off
    assert "conn.execute" in off  # la llamada sigue, sin binding
    assert prompt_builder._read_fewshot() == off, "default = OFF"


def test_fewshot_on_modela_log_de_shape_y_rowcount() -> None:
    on = prompt_builder._read_fewshot(True)
    assert '_log(\\"cruce\\", cruce)' in on            # pandas: shape del DF
    assert "res.rowcount" in on                        # pushdown: filas del execute
    assert on.count("SELECT COUNT") == 0, "jamás query extra solo para loguear"


def test_project_context_con_cell_logging_agrega_la_seccion() -> None:
    base = dict(connections=[], improvements=[], macro_param_values={})
    off = prompt_builder.build_project_context(**base, cell_logging=False)
    on = prompt_builder.build_project_context(**base, cell_logging=True)
    assert off is None
    assert "_log(label, value=None)" in on
    assert "NO lo definas" in on
    assert "res.rowcount" in on


def test_translation_system_propaga_cell_logging_al_fewshot() -> None:
    off = prompt_builder.build_translation_system()
    on = prompt_builder.build_translation_system(cell_logging=True)
    assert "_log" not in off[1]
    assert "_log" in on[1]
    assert off[0] == on[0], "el bloque contrato no cambia con el feature"


# ── mensaje user por nodo ───────────────────────────────────────────────────

def test_user_header_declara_datasets_y_macro_params() -> None:
    user = prompt_builder.build_translation_user(_target(), "DATA x; RUN;", ["GG"])
    head = json.loads(user.splitlines()[0])
    assert head["input_datasets"] == ["GG.CLIENTES", "WORK.BASE"]
    assert head["output_datasets"] == ["WORK.RESULT"]
    assert head["output_tables"] == ["GG.SALIDA"]
    assert head["macro_params"] == ["ANIO"]
    assert head["db_aliases"] == ["GG"]


def test_user_incluye_review_note_y_contexto_de_dependencias() -> None:
    user = prompt_builder.build_translation_user(
        _target(), "DATA x; RUN;", [],
        review_note="ojo: depende del período cargado",
        dependencies_context={"CodeTask-0": {"deja_datasets": ["WORK.BASE"]}},
    )
    assert "ojo: depende del período cargado" in user
    assert "Qué deja cada dependencia" in user
    assert "WORK.BASE" in user
    # el header sigue siendo la primera línea (contrato de los fakes)
    json.loads(user.splitlines()[0])


def test_user_sin_extras_no_agrega_secciones_vacias() -> None:
    user = prompt_builder.build_translation_user(_target(), "DATA x; RUN;", [])
    assert "Qué deja cada dependencia" not in user
    assert "Nota del analista" not in user


def test_el_header_declara_las_opciones_del_proc_import() -> None:
    """La hoja de un Excel es un dato del SAS, no algo que el modelo deduzca."""
    target = _target() | {"file_imports": [
        {"path": "\\\\FS\\CHECK_TCONS.xlsb", "dbms": "EXCELCS", "out": "WORK.T",
         "sheet": "TCONS", "cell_range": "", "getnames": "", "datarow": ""},
    ]}
    head = json.loads(
        prompt_builder.build_translation_user(target, "PROC IMPORT; RUN;", []).splitlines()[0]
    )
    assert head["file_imports"][0]["sheet"] == "TCONS"
    assert head["file_imports"][0]["dbms"] == "EXCELCS"


def test_sin_proc_import_la_clave_no_aparece_en_el_header() -> None:
    """Un campo vacío en el header cambiaría el prompt de TODOS los nodos."""
    head = json.loads(
        prompt_builder.build_translation_user(_target(), "DATA x; RUN;", []).splitlines()[0]
    )
    assert "file_imports" not in head


def test_temp_table_strategy_viaja_en_el_header_solo_si_el_target_la_trae() -> None:
    """La decisión B4d:temp-tables llega al traductor Y al verificador con el
    mismo guard condicional que file_imports: presente en todos cambiaría el
    header de nodos que no tocan WORK (prompts grabados incluidos)."""
    target = _target() | {"temp_table_strategy": "session_sql"}
    head = json.loads(
        prompt_builder.build_translation_user(target, "PROC SQL; QUIT;", []).splitlines()[0]
    )
    assert head["temp_table_strategy"] == "session_sql"

    sin = json.loads(
        prompt_builder.build_translation_user(_target(), "PROC SQL; QUIT;", []).splitlines()[0]
    )
    assert "temp_table_strategy" not in sin

    verify = json.loads(
        prompt_builder.build_verify_user(target, "PROC SQL; QUIT;", "{}").splitlines()[0]
    )
    assert verify["temp_table_strategy"] == "session_sql"
    verify_sin = json.loads(
        prompt_builder.build_verify_user(_target(), "PROC SQL; QUIT;", "{}").splitlines()[0]
    )
    assert "temp_table_strategy" not in verify_sin


def test_fewshot_session_tmp_ensena_work_conn() -> None:
    """El ejemplo 5 modela la estrategia session_sql: server-side SELECT INTO
    por work_conn, drop idempotente, y jamás engine sobre una '#'."""
    fewshot = prompt_builder.build_translation_system()[1]
    assert "temp_table_strategy" in fewshot
    assert "DROP TABLE IF EXISTS #ejec_cgr" in fewshot
    assert "INTO #ejec_cgr" in fewshot
    assert "work_conn" in fewshot
    assert 'to_sql(\\"#' not in fewshot or "work_conn" in fewshot


def test_nodo_mixto_recibe_el_reparto_por_bloque() -> None:
    """El veredicto por bloque del parser llega al traductor, no muere en el
    índice: sin la sección, "hybrid" era una palabra y el modelo decidía solo
    qué parte del nodo empujar a la BD."""
    segs = [
        {"index": 0, "offset": 0, "kind": "proc sql", "placement": "sql_pushdown",
         "reasons": ["entradas y salidas en BD"]},
        {"index": 1, "offset": 120, "kind": "proc sort", "placement": "pandas",
         "reasons": ["PROC dependiente del orden de filas: sort"]},
    ]
    target = _target() | {"strategy": "hybrid", "placement_segments": segs}
    user = prompt_builder.build_translation_user(target, "PROC SQL; QUIT;", [])
    assert "## Reparto por bloque (parser v2)" in user
    linea = next(l for l in user.splitlines() if l.startswith('{"placement_segments"'))
    assert json.loads(linea)["placement_segments"] == segs


def test_nodo_homogeneo_no_lleva_reparto_por_bloque() -> None:
    user = prompt_builder.build_translation_user(_target(), "DATA x; RUN;", [])
    assert "Reparto por bloque" not in user
    head = json.loads(user.splitlines()[0])
    assert "placement_segments" not in head


# ── json_excerpt: recorte que sigue siendo JSON ─────────────────────────────

def test_json_excerpt_bajo_el_limite_no_toca_nada() -> None:
    data = {"a": [1, 2, 3], "b": "x"}
    assert json.loads(prompt_builder.json_excerpt(data, 1000)) == data


def test_json_excerpt_recorta_items_y_lo_anuncia() -> None:
    data = {"meta": "v1", "items": [{"id": i, "texto": "x" * 50} for i in range(200)]}
    out = prompt_builder.json_excerpt(data, 2000)
    assert len(out) <= 2000
    parsed = json.loads(out)  # ← el slicing crudo fallaba exactamente acá
    assert parsed["meta"] == "v1", "lo que no es lista sobrevive intacto"
    assert "items omitidos" in parsed["items"][-1], "el recorte se anuncia"
    kept = len(parsed["items"]) - 1
    omitted = int(parsed["items"][-1].split("(")[1].split(" ")[0])
    assert kept + omitted == 200, "la cuenta cierra"


def test_json_excerpt_sin_listas_declara_el_corte() -> None:
    data = {"texto": "y" * 5000}
    out = prompt_builder.json_excerpt(data, 1000)
    parsed = json.loads(out)
    assert "_recorte" in parsed and "NO es el documento completo" in parsed["_recorte"]


# ── helpers de fases: contexto de dependencias y review notes ───────────────

def test_deps_context_cap_declarado() -> None:
    from sas_migrator.llm.phases import MAX_DEPS_IN_CONTEXT, _deps_context

    n = MAX_DEPS_IN_CONTEXT + 5
    targets = {
        f"N{i}": {"node_label": f"n{i}", "output_datasets": [f"WORK.T{i}"],
                  "output_tables": []}
        for i in range(n)
    }
    target = {"node_id": "X", "dependencies": [f"N{i}" for i in range(n)]}
    ctx = _deps_context(target, targets)
    assert len([k for k in ctx if not k.startswith("_")]) == MAX_DEPS_IN_CONTEXT
    assert "5 dependencias más" in ctx["_omitidas"], "el recorte se anuncia"


def test_deps_context_prioriza_al_productor_real_sobre_el_orden_alfabetico() -> None:
    """El cap no puede tirar a la ÚNICA dependencia que deja lo que el nodo usa.

    Regresión de OPC 3b-Clasif Name Programa: sus 27 dependencias venían de un
    `sorted()` sobre ids aleatorios de EG, el productor de WORK.COMPARA_PROGRAMA
    caía en la posición 26 y el corte en 12 lo dejaba afuera. El modelo, sin
    saber el nombre, inventó `comparar_programa` y voló el ensamblado.
    """
    from sas_migrator.llm.phases import MAX_DEPS_IN_CONTEXT, _deps_context

    n = MAX_DEPS_IN_CONTEXT + 5
    targets = {
        # zz… ordena último, igual que el CodeTask-vtjU… de la corrida real.
        "zz-productor": {"node_label": "OPC 3a", "output_datasets": ["WORK.COMPARA"],
                         "output_tables": []},
        **{
            f"aa{i:02d}": {"node_label": f"n{i}", "output_datasets": [f"WORK.T{i}"],
                           "output_tables": []}
            for i in range(n)
        },
    }
    target = {
        "node_id": "X",
        "input_datasets": ["WORK.COMPARA"],
        "dependencies": sorted(targets),  # el orden del plan: alfabético
    }
    ctx = _deps_context(target, targets)

    assert "zz-productor" in ctx, "el productor del input entra aunque ordene último"
    assert list(ctx)[0] == "zz-productor", "y entra PRIMERO, no de relleno"
    assert ctx["zz-productor"]["produce_lo_que_este_nodo_consume"] == ["WORK.COMPARA"]
    assert len([k for k in ctx if not k.startswith("_")]) == MAX_DEPS_IN_CONTEXT


def test_deps_context_da_el_nombre_real_de_la_variable() -> None:
    """`en_memoria` es el nombre que quedó en el notebook, no el deducido."""
    from sas_migrator.llm.phases import _deps_context

    targets = {
        "D": {"node_label": "prev", "output_datasets": ["WORK.COMPARA", "WORK.OTRA"],
              "output_tables": []},
    }
    target = {"node_id": "X", "input_datasets": ["WORK.COMPARA"], "dependencies": ["D"]}
    ctx = _deps_context(
        target, targets, dep_variables=lambda _dep: {"compara", "aux_interna"}
    )
    # Solo los datasets que de verdad quedaron ligados; `aux_interna` no es un
    # dataset del plan y WORK.OTRA no quedó en memoria (se fue a la base).
    assert ctx["D"]["en_memoria"] == {"WORK.COMPARA": "compara"}


def test_dep_bound_names_lee_la_traduccion_persistida(tmp_path) -> None:
    from sas_migrator.core.models.translation import NodeTranslation
    from sas_migrator.llm.phases import _dep_bound_names

    trans = tmp_path / "translations"
    trans.mkdir()
    nt = NodeTranslation(
        node_id="D", node_label="prev", strategy="pandas",
        cells=["compara = pd.DataFrame()\n", "otra = compara.copy()\n"],
    )
    (trans / "D.json").write_text(nt.model_dump_json(), encoding="utf-8")

    assert {"compara", "otra"} <= _dep_bound_names(trans, "D")
    assert _dep_bound_names(trans, "NO-EXISTE") == set(), "sin traducción, sin nombres"
    (trans / "roto.json").write_text("{no es json", encoding="utf-8")
    assert _dep_bound_names(trans, "roto") == set(), "un .json roto no frena al consumidor"


def test_known_tables_une_catalogo_y_salidas_del_plan() -> None:
    """El catálogo solo sabe lo que ya existía; el plan, lo que el flujo crea."""
    from sas_migrator.llm.phases import _known_tables

    conns = [
        {"alias": "GOBGENER", "tables": ["ENTIDADES", "ejecucion"]},
        {"alias": "SIN_CATALOGO", "tables": []},
    ]
    plan = {"targets": [{"output_tables": ["GOBGENER.T_SCN_NUEVA"]}]}
    catalogo = _known_tables(conns, plan)

    assert catalogo["GOBGENER"] == {"ENTIDADES", "EJECUCION", "T_SCN_NUEVA"}
    assert "SIN_CATALOGO" not in catalogo, (
        "un alias sin tablas declaradas no sabe nada: el chequeo se calla"
    )


def test_review_notes_mapea_por_nodo_y_tolera_basura(tmp_path) -> None:
    from sas_migrator.llm.phases import _review_notes

    reviews = tmp_path / "analysis_reviews"
    reviews.mkdir()
    (reviews / "PFD-1.json").write_text(
        json.dumps({"reviews": [{"node_id": "A", "note": "cuidado con &ANIO"},
                                 {"node_id": "B", "note": ""}]}),
        encoding="utf-8",
    )
    (reviews / "roto.json").write_text("{truncado", encoding="utf-8")
    notes = _review_notes(tmp_path)
    assert notes == {"A": "cuidado con &ANIO"}
