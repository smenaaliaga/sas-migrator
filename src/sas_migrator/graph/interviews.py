"""Entrevistas reales sobre ``interrupt()`` de LangGraph (Etapa 3).

Reglas de re-ejecución (ADR-0002): un nodo con ``interrupt()`` se re-ejecuta
completo al reanudar, así que aquí NO se escribe ninguna decisión hasta el
último interrupt del nodo — las respuestas se acumulan en local y ``apply``
escribe todo al final. Los builders (core/interview) solo leen ``state/``:
el replay produce exactamente las mismas tarjetas.

Una respuesta inválida nunca es un crash: se re-presenta la MISMA tarjeta con
``validation_error`` poblado (nuevo interrupt); la revalidación del valor
inválido en el replay falla de forma determinista y el flujo converge.
"""

from __future__ import annotations

from pathlib import Path

from langgraph.types import interrupt
from pydantic import ValidationError

from sas_migrator.core import batches, macro_params
from sas_migrator.core.interview import apply, initial, plan_approval, post_analysis
from sas_migrator.core.interview.validate import AnswerError, validate_answers
from sas_migrator.core.models.interview import Answer, CardAnswers, InterviewCard

Collected = list[tuple[InterviewCard, CardAnswers]]


def _error_summary(exc: Exception) -> str:
    text = str(exc).strip().splitlines()[0]
    return text[:200]


def ask(card: InterviewCard) -> CardAnswers:
    """Presenta una tarjeta y devuelve respuestas VALIDADAS.

    Inválida ⇒ re-interrupt con la misma tarjeta y ``validation_error``. Si el
    error es de UNA pregunta, viaja también su id: el cliente re-pregunta solo
    esa y no obliga a retipear la tarjeta entera por un typo.
    """
    current = card
    while True:
        raw = interrupt(current.model_dump(mode="json"))
        try:
            ans = CardAnswers.model_validate(raw)
            validate_answers(current, ans)
            return ans
        except (ValidationError, AnswerError) as exc:
            current = card.model_copy(
                update={
                    "validation_error": _error_summary(exc),
                    # Un ValidationError de Pydantic es de forma, no de una
                    # pregunta: ahí no hay culpable que señalar.
                    "invalid_question_id": getattr(exc, "question_id", ""),
                }
            )


def _value_of(ans: CardAnswers, question_id: str) -> str:
    for a in ans.answers:
        if a.question_id == question_id:
            return str(a.value)
    return ""


# ── Fase 1 ──────────────────────────────────────────────────────────────────

def run_initial_interview(state_dir: Path) -> None:
    card = initial.build_initial_card(state_dir)
    ans = ask(card)
    apply.apply_initial(state_dir, [(card, ans)])


# ── Fase 4 ──────────────────────────────────────────────────────────────────

def _ask_scope_flows(state_dir: Path, collected: Collected) -> None:
    """Selección de flujos con confirmación de exclusión (loop hasta confirmar).

    Va PRIMERO en la fase 4: lo que elija el lote acota todas las tarjetas que
    siguen (no tiene sentido preguntar por los librefs de un flujo que no se va
    a traducir en esta corrida).
    """
    if batches.load(state_dir) is not None:
        # Ya se trabaja por lotes: el alcance está decidido, solo falta cuál sigue.
        card = post_analysis.build_next_batch_card(state_dir)
        if card is not None:
            collected.append((card, ask(card)))
        return

    card = post_analysis.build_scope_flows_card(state_dir)
    if card is None:
        return
    # Un interrupt y se acabó. Antes había una tarjeta de confirmación detrás,
    # porque elegir flujos podía excluirlos del proyecto para siempre; ahora lo
    # no elegido queda diferido y `resume` lo vuelve a ofrecer. No hay nada
    # irreversible que confirmar.
    collected.append((card, ask(card)))


def _ask_query_block(
    state_dir: Path, collected: Collected, scope: set[str] | None = None, lote: str = ""
) -> None:
    """Consultas de inspección: una política y, si la piden, la revisión.

    Misma mecánica que ``_ask_scope_flows``: la respuesta de la primera
    tarjeta decide si hay una segunda tanda. Con "Excluir todas" o "Migrar
    todas" el bloque termina en UN interrupt, contra los N que costaba antes.
    """
    card = post_analysis.build_query_policy_card(state_dir, scope)
    if card is None:
        return
    card = _con_lote(card, lote)
    ans = ask(card)
    collected.append((card, ans))
    if _value_of(ans, "Q-B2-4Q") != "Revisar una por una":
        return
    for review in post_analysis.build_query_review_cards(state_dir, scope):
        review = _con_lote(review, lote)
        collected.append((review, ask(review)))


def _ask_improvements(
    state_dir: Path, collected: Collected, scope: set[str] | None = None, lote: str = ""
) -> None:
    politica = post_analysis.build_improvement_policy_card(state_dir, scope)
    bajas_en_bloque: set[str] = set()
    if politica is not None:
        pol_ans = ask(_con_lote(politica, lote))
        collected.append((politica, pol_ans))
        if (
            _value_of(pol_ans, "Q-B5-POL")
            == post_analysis.IMPROVEMENT_POLICY_OPTIONS[0]
        ):
            bajas_en_bloque = {
                str(i.get("id"))
                for i in post_analysis.pending_improvements(state_dir, scope)
                if str(i.get("risk", "")).lower() == "low"
            }
    for card in post_analysis.build_improvement_cards(state_dir, scope):
        imp_id = card.card_id.split(":", 1)[1]
        if imp_id in bajas_en_bloque:
            collected.append((card, CardAnswers(
                card_id=card.card_id,
                answers=[Answer(question_id=card.questions[0].id, value="Aprobar")],
                free_text="aprobada en bloque (política: riesgo bajo)",
            )))
            continue
        card = _con_lote(card, lote)
        current = card
        while True:
            ans = ask(current)
            option = _value_of(ans, current.questions[0].id)
            if option == "Explicar más":
                collected.append((current, ans))
                current = post_analysis.build_improvement_detail_card(state_dir, imp_id)
                continue
            if not option and ans.free_text.strip() and not apply._POSTPONE.search(ans.free_text):
                # Contrapropuesta: se re-presenta la ficha modificada y se pide
                # Aprobar/Rechazar sobre esa versión (nunca se aplica en silencio).
                detail = post_analysis.build_improvement_detail_card(state_dir, imp_id)
                current = detail.model_copy(
                    update={
                        "card_id": f"B5:{imp_id}:contrapropuesta",
                        "title": f"Mejora {imp_id} (contrapropuesta del usuario)",
                        "transition": f"Registrado tu ajuste: {ans.free_text.strip()[:80]}",
                    }
                )
                continue
            collected.append((current, ans))
            break


def _libname_db_evidence(state_dir: Path) -> bool:
    """¿Hay librefs declarados como BD por un LIBNAME explícito?

    Esos no pasan por las tarjetas de prefijo — son evidencia dura, no duda —
    así que aunque todos los prefijos dudosos resulten archivos, sigue
    habiendo una base a la que conectarse.
    """
    from sas_migrator.core.interview._io import load_json

    ev = load_json(Path(state_dir) / "db_evidence.json") or {}
    return any(
        lr.get("source") == "libname_statement" for lr in ev.get("librefs", [])
    )


def _db_mapping_aviso(rans: CardAnswers, librefs: list[str]) -> str:
    """Por qué esta respuesta al mapeo no cambia ninguna base — "" si cambia.

    Los nombres nuevos salen del TEXTO LIBRE (`parse_renames`), no de la lista,
    así que toda respuesta que no traiga un rename parseable termina igual: la
    tarjeta se cierra, `db_connections.yaml` queda con los nombres de siempre y
    nadie avisa. Cada forma de llegar ahí vuelve nombrando el formato y las
    librerías reales — antes el aviso pedía «uno por línea» en un prompt de una
    sola línea, y quien elegía renombrar no tenía cómo obedecerlo.
    """
    eleccion = _value_of(rans, "Q-B4b-5")
    renames = apply.parse_renames(rans.free_text, librefs)
    formato = (
        f"Escribí {post_analysis.DB_MAPPING_RENAME_FORMAT}. "
        f"Librerías: {', '.join(librefs)}."
    )
    if eleccion == post_analysis.DB_MAPPING_OPTIONS[1] and not renames:
        return (
            "Elegiste «Renombrar alguna base» pero no encontré ningún rename en "
            f"el texto libre. {formato} También podés elegir «Mantener todos "
            "los nombres»."
        )
    if not eleccion and not renames:
        # Sin elección, el texto libre ES la respuesta (`free_text_answers`):
        # si no trae un rename, no dice nada que se pueda aplicar.
        return f"No encontré una opción elegida ni un rename en lo que escribiste. {formato}"
    if eleccion == post_analysis.DB_MAPPING_OPTIONS[0] and renames:
        return (
            "Elegiste «Mantener todos los nombres» pero también escribiste un "
            f"rename ({', '.join(sorted(renames))}): no puedo hacer las dos "
            "cosas. Elegí «Renombrar alguna base» o borrá el rename."
        )
    desconocidas = sorted(set(renames) - {lib.upper() for lib in librefs})
    if desconocidas:
        return (
            f"No conozco la librería {', '.join(desconocidas)}: renombrar algo "
            f"que no existe deja todas las bases como están. {formato}"
        )
    return ""


def _ask_db_block(
    state_dir: Path, collected: Collected, scope: set[str] | None = None, lote: str = ""
) -> None:
    # Solo las tarjetas de resolución de prefijos se acotan por lote; step1,
    # la conexión y el mapeo deciden por el proyecto entero y no llevan línea.
    step1 = post_analysis.build_db_step1_card(state_dir)
    if step1 is None:
        return  # sin evidencia de BD: B4b auto-completado, no se pregunta

    # Los prefijos van PRIMERO: qué es una base y qué es un archivo determina
    # si hay algo a lo que conectarse. Preguntar «¿conectamos?» antes de saber
    # qué es cada cosa creaba el estado contra-intuitivo "no conectar" con
    # prefijos confirmados como BD, que el apply compensa desde entonces.
    confirmed: list[str] = []
    noise: list[str] = []
    excel: list[str] = []
    resolves = list(post_analysis.build_placement_resolution_cards(state_dir, scope))
    politica = post_analysis.build_prefix_policy_card(resolves)
    en_bloque: str | None = None
    if politica is not None:
        pol_ans = ask(_con_lote(politica, lote))
        collected.append((politica, pol_ans))
        eleccion = _value_of(pol_ans, "Q-B4b-RP")
        if eleccion != post_analysis.PREFIX_POLICY_OPTIONS[0]:
            # "Todos son X" → la respuesta de cada tarjeta, sin interrupt.
            indice = post_analysis.PREFIX_POLICY_OPTIONS.index(eleccion) - 1
            en_bloque = post_analysis.PREFIX_OPTIONS[indice]
    for card in resolves:
        if en_bloque is not None:
            rans = CardAnswers(
                card_id=card.card_id,
                answers=[Answer(question_id=card.questions[0].id, value=en_bloque)],
                free_text="",
            )
        else:
            card = _con_lote(card, lote)
            rans = ask(card)
        collected.append((card, rans))
        eleccion = _value_of(rans, card.questions[0].id)
        prefijo = card.card_id.split("B4b:resolve:", 1)[1]
        if eleccion == post_analysis.PREFIX_OPTIONS[0]:
            confirmed.append(prefijo)
        elif eleccion == post_analysis.PREFIX_OPTIONS[1]:
            excel.append(prefijo)
        elif eleccion == post_analysis.PREFIX_OPTIONS[2]:
            noise.append(prefijo)

    no_bd = len(noise) + len(excel)
    if resolves and no_bd == len(resolves) and not _libname_db_evidence(state_dir):
        # TODO lo dudoso resultó archivo y no hay LIBNAME de BD explícito:
        # no queda nada a lo que conectarse — preguntar sería ruido.
        return

    # B4e: los `.sas7bdat` citados por ruta, ¿archivo o tabla? Va antes de B4d
    # porque cambia el universo que B4d cuenta: los nodos que hoy son hybrid
    # SOLO por la ingesta del archivo pasan a poder correr enteros en la base
    # si el usuario dice que esas tablas ya existen. La respuesta viaja en
    # memoria (ADR-0002: el yaml se escribe recién al aplicar).
    ds_tables: dict[str, str] = {}
    b4e = post_analysis.build_dataset_files_card(state_dir, confirmed, scope)
    if b4e is not None:
        b4e = _con_lote(b4e, lote)
        eans = ask(b4e)
        collected.append((b4e, eans))
        _, entradas = apply.dataset_file_resolution(state_dir, collected, confirmed, scope)
        ds_tables = {str(e["path"]): str(e["table"]) for e in entradas}

    # B4d: con el universo ya definido (qué es BD y qué no), ¿dónde corre lo
    # que trabaja enteramente sobre tablas? Va ANTES de la conexión: es una
    # decisión de traducción, no de infraestructura — «no conectar» sigue
    # generando SQL, solo que sin verificarlo contra la base.
    b4d = post_analysis.build_execution_target_card(
        state_dir, confirmed, noise, excel, ds_tables
    )
    objetivo = ""
    if b4d is not None:
        bans = ask(b4d)
        collected.append((b4d, bans))
        eleccion = _value_of(bans, "Q-B4d-1")
        if eleccion == post_analysis.EXECUTION_TARGET_OPTIONS[0]:
            objetivo = "sql"
        elif eleccion == post_analysis.EXECUTION_TARGET_OPTIONS[1]:
            objetivo = "pandas"
    # B4d:temp-tables — refinación de la anterior: cómo se materializan los
    # WORK que nacen de la base. La respuesta B4d de ESTA corrida viaja en
    # memoria (ADR-0002: el yaml aún no existe). Con «Decidir nodo por nodo»
    # se abren las tarjetas por nodo; una estrategia global NO las rellena en
    # bloque — el yaml guarda el global y solo los overrides que difieren.
    politica_tmp = post_analysis.build_temp_table_policy_card(
        state_dir, confirmed, noise, excel, execution_target=objetivo
    )
    if politica_tmp is not None:
        pans = ask(politica_tmp)
        collected.append((politica_tmp, pans))
        if (
            _value_of(pans, "Q-B4d-2")
            == post_analysis.TEMP_TABLE_POLICY_OPTIONS[2]
        ):
            for card in post_analysis.build_temp_table_node_cards(
                state_dir, confirmed, noise, excel, scope
            ):
                card = _con_lote(card, lote)
                collected.append((card, ask(card)))
    ans1 = ask(step1)
    collected.append((step1, ans1))
    if _value_of(ans1, "Q-B4b-1") != "Sí, conectar a la base de datos":
        return  # sin conexión: se registra el supuesto y no se piden detalles
    step2 = post_analysis.build_db_connection_card(state_dir)
    # ¿Existe un default al que caer? Lo dice la propia tarjeta: con
    # default_server configurado, la recomendada es usarlo.
    hay_default = (
        step2.questions[0].recommended_default == post_analysis.DB_CONNECTION_OPTIONS[0]
    )
    current2 = step2
    while True:
        a2 = ask(current2)
        quiere_otra = (
            _value_of(a2, "Q-B4b-2") == post_analysis.DB_CONNECTION_OPTIONS[1]
        )
        claves = {str(k).lower() for k in apply.parse_macro_values(a2.free_text)}
        if quiere_otra and "server" not in claves and hay_default:
            # «Especificar otra conexión» sin `server=` no especifica nada:
            # antes se aceptaba y la conexión seguía siendo la default. Sin
            # default configurado NO se re-pregunta (Enter siempre avanza):
            # ahí la conexión queda sin server y conectar falla explícito,
            # como siempre — doctor ya lo avisa.
            current2 = step2.model_copy(update={
                "validation_error": (
                    "Elegiste «Especificar otra conexión» pero no encontré "
                    "`server=...` en el texto libre. Escribí `server=HOST` "
                    "(opcional `port=1433`), o elegí la conexión por defecto."
                ),
                "invalid_question_id": "Q-B4b-2",
            })
            continue
        collected.append((step2, a2))
        break
    step3 = post_analysis.build_db_mapping_card(state_dir, confirmed)
    if step3 is not None:
        librefs = post_analysis.db_mapping_librefs(state_dir, confirmed)
        current = step3
        while True:
            rans = ask(current)
            aviso = _db_mapping_aviso(rans, librefs)
            if aviso:
                current = step3.model_copy(update={
                    "validation_error": aviso,
                    "invalid_question_id": "Q-B4b-5",
                })
                continue
            renames = apply.parse_renames(rans.free_text, librefs)
            confirmacion = None
            if renames:
                # El nombre de base se propaga al plan y a cada query: lo que
                # se entendió se muestra ANTES de escribirlo. Enter confirma.
                card = post_analysis.build_db_rename_confirm_card(renames)
                cans = ask(card)
                if (
                    _value_of(cans, "Q-B4b-6")
                    == post_analysis.DB_RENAME_CONFIRM_OPTIONS[1]
                ):
                    current = step3.model_copy(update={
                        "transition": "Descartado: "
                        + "; ".join(post_analysis.rename_summary(renames)),
                    })
                    continue
                confirmacion = (card, cans)
            collected.append((step3, rans))
            if confirmacion is not None:
                collected.append(confirmacion)
            break


def _ask_macro_params(
    state_dir: Path, collected: Collected, scope: set[str] | None = None, lote: str = ""
) -> None:
    """B4: valores de las macro vars. Un nombre que el .egp no usa vuelve.

    Guardar ``Yaer=2024`` sería declarar un valor que ningún notebook va a
    leer: el usuario cree haber contestado y el parámetro sigue en ``None``
    tres fases después. Se re-presenta la MISMA tarjeta con el nombre que no
    existe (converge en replay, igual que el paquete del SDK en B4c).
    """
    card = post_analysis.build_macro_params_card(state_dir, scope)
    if card is None:
        return
    card = _con_lote(card, lote)
    pendientes = macro_params.pending_macro_vars(state_dir, scope)
    # Se valida contra TODAS las del .egp, no solo las pendientes: pisar acá un
    # valor que venía de `run.macro_params` es legítimo —es lo último que dijo
    # el usuario— y rechazarlo con "no es una macro var de este .egp" sería
    # mentirle sobre una variable que sí existe.
    conocidas = {var.lower() for var in macro_params.usage_counts(state_dir, scope)}
    current = card
    while True:
        ans = ask(current)
        qid = card.questions[0].id
        dictados = apply.parse_macro_values(_value_of(ans, qid))
        dictados.update(apply.parse_macro_values(ans.free_text))
        desconocidas = [k for k in dictados if k.lower() not in conocidas]
        if desconocidas:
            current = card.model_copy(
                update={
                    "validation_error": (
                        f"'{desconocidas[0]}' no es una macro var de este .egp — "
                        f"las pendientes son: "
                        f"{', '.join(v for v, _ in pendientes[:8])}"
                    ),
                    "invalid_question_id": qid,
                }
            )
            continue
        collected.append((card, ans))
        break


def _ask_api_block(
    state_dir: Path, collected: Collected, scope: set[str] | None = None, lote: str = ""
) -> None:
    """B4c: una tarjeta por host HTTP. Elegir SDK sin nombrar el paquete
    re-presenta la MISMA tarjeta con validation_error (converge en replay)."""
    sdk_option = "Usar una librería/SDK oficial (indico el paquete en texto libre)"
    for card in post_analysis.build_api_connection_cards(state_dir, scope):
        card = _con_lote(card, lote)
        current = card
        pending_sdk = False
        while True:
            ans = ask(current)
            qid = card.questions[0].id
            choice = _value_of(ans, qid)
            if pending_sdk and not choice and apply.parse_sdk_package(ans.free_text):
                # El aviso pidió el paquete; responder solo el paquete no debe
                # degradar a mode=http la elección SDK que ya estaba hecha.
                ans = ans.model_copy(
                    update={"answers": [Answer(question_id=qid, value=sdk_option)]}
                )
                choice = sdk_option
            if choice == sdk_option and not apply.parse_sdk_package(ans.free_text):
                pending_sdk = True
                current = card.model_copy(
                    update={
                        "validation_error": (
                            "elegiste SDK: indica el nombre de import del paquete "
                            "(ej: «2 bcchapi» en una línea, o solo «bcchapi»)"
                        )
                    }
                )
                continue
            collected.append((card, ans))
            break


def _scope_nodes(state_dir: Path, collected: Collected) -> set[str] | None:
    """Nodos del lote elegido recién, en memoria.

    ``translation_batches.yaml`` se escribe al final de la fase (ADR-0002: nada
    de escrituras de decisión a mitad de entrevista), así que el scope viaja
    como parámetro y no por disco. ``None`` = sin lotes, se pregunta todo.
    """
    lote = apply._batch_flows(state_dir, collected)
    if lote is None:
        return None
    return {str(n) for f in lote for n in f.get("node_ids", [])}


def _con_lote(card: InterviewCard, linea: str) -> InterviewCard:
    """Nombra el lote en el ``transition`` de una tarjeta que el lote acota.

    El acotamiento pasaba en silencio: elegir un flujo de dieciséis recortaba
    seis builders y ninguna tarjeta lo decía, así que "las 12 consultas de
    inspección" o un ``[3/7]`` —números ya filtrados— se leían como totales del
    proyecto.

    Entre corchetes y en su propia línea: pegada a la prosa de la tarjeta se
    leía como parte de la pregunta, cuando es contexto — "estas decisiones son
    del lote, no del proyecto".

    Solo la llevan las tarjetas acotadas. Que la conexión a la base de datos o
    el cell logging NO la lleven es la señal de que esas sí preguntan por todo
    el proyecto; ponerla en todas la volvería decorado.

    Se aplica ANTES de ``ask()``: el reintento por respuesta inválida
    re-presenta la misma tarjeta y tiene que conservarla.
    """
    if not linea:
        return card
    previo = card.transition.strip()
    etiqueta = f"[{linea}]"
    return card.model_copy(
        update={"transition": f"{etiqueta}\n{previo}" if previo else etiqueta}
    )


def run_post_analysis_interview(state_dir: Path) -> dict:
    state_dir = Path(state_dir)
    collected: Collected = []

    # El alcance va PRIMERO: define el lote, y el lote acota todo lo que sigue.
    _ask_scope_flows(state_dir, collected)
    scope = _scope_nodes(state_dir, collected)
    # La misma decisión, dicha: el scope recorta las tarjetas y la línea las
    # hace decir de qué lote hablan. Vacía si no hay lotes.
    lote = "" if scope is None else batches.scope_line(
        state_dir, flows=apply._batch_flows(state_dir, collected)
    )

    mapping = post_analysis.build_mapping_card(state_dir, scope)
    if mapping is not None:
        mapping = _con_lote(mapping, lote)
        collected.append((mapping, ask(mapping)))

    _ask_query_block(state_dir, collected, scope, lote)
    codeless = post_analysis.build_codeless_node_cards(state_dir, scope)
    politica = post_analysis.build_codeless_policy_card(codeless)
    if politica is not None:
        pol_ans = ask(_con_lote(politica, lote))
        collected.append((politica, pol_ans))
        if _value_of(pol_ans, "Q-B2-4P") == post_analysis.CODELESS_POLICY_OPTIONS[0]:
            # En bloque: cada tarjeta recibe su recomendada, igual que Enter
            # de a una — sin free_text: no hay descripción que inventar.
            for card in codeless:
                q = card.questions[0]
                collected.append((card, CardAnswers(
                    card_id=card.card_id,
                    answers=[Answer(question_id=q.id, value=q.recommended_default)],
                    free_text="",
                )))
            codeless = []
    for card in codeless:
        card = _con_lote(card, lote)
        collected.append((card, ask(card)))

    prep = post_analysis.build_preprocessing_card(state_dir)
    if prep is not None:
        collected.append((prep, ask(prep)))

    _ask_macro_params(state_dir, collected, scope, lote)

    _ask_db_block(state_dir, collected, scope, lote)
    _ask_api_block(state_dir, collected, scope, lote)
    _ask_improvements(state_dir, collected, scope, lote)

    logcard = post_analysis.build_cell_logging_card(state_dir)
    collected.append((logcard, ask(logcard)))

    counts = apply.summarize_counts(state_dir, collected)
    closure = _con_lote(post_analysis.build_closure_card(state_dir, counts), lote)
    closure_ans = ask(closure)
    collected.append((closure, closure_ans))

    resultado = apply.apply_post_analysis(state_dir, collected)
    # "No, detener aquí" ahora detiene DE VERDAD: las decisiones quedan
    # persistidas (arriba) y el marcador bloquea el gate 4 con un mensaje
    # claro. `resume` lo honra una vez: lo limpia y continúa — sin marcador
    # no hay bucle de stop.
    if _value_of(closure_ans, "Q-B6-1") == post_analysis.CLOSURE_OPTIONS[1]:
        from sas_migrator.core.interview._io import atomic_write_yaml

        atomic_write_yaml(
            Path(state_dir) / "stop_requested.yaml",
            {"stop_requested": True, "where": "cierre de la entrevista (Q-B6-1)"},
        )
    return resultado


# ── Fase 5 ──────────────────────────────────────────────────────────────────

def run_plan_approval(state_dir: Path) -> bool:
    card = plan_approval.build_plan_card(state_dir)
    ans = ask(card)
    return apply.apply_plan_approval(state_dir, ans)
