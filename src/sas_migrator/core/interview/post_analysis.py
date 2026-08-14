"""Builders de la entrevista post-análisis (Fase 4) — bloques B1..B6.

Cada builder es una función determinista de ``state/`` (y, para las tarjetas
condicionales, de respuestas previas). Devuelven ``InterviewCard`` o ``None``
cuando la evidencia no amerita preguntar — el UX lean jamás pregunta sin
evidencia. Reglas heredadas del protocolo v1:

- B2 paso 3: los nodos sin código extraíble nunca se omiten en silencio (una
  tarjeta por nodo, con recomendación; nativa de EG y nodo sin payload
  recomiendan lo opuesto). Las consultas de inspección son la excepción
  deliberada: se deciden por política en UNA pregunta, y solo se abren de a
  una si el usuario lo pide.
- B4: los valores de las macro vars que el .egp no define. Resolverlas no es
  tarea del usuario —el default es dejarlas como supuestos visibles—, pero lo
  que escriba SÍ decide: es el valor que va a la celda ``parameters``.
- B4b: solo se pregunta lo que la evidencia no resolvió. Una tarjeta por causa
  raíz (prefijo sin confirmar), no por nodo. Los nodos ``hybrid`` no generan
  tarjeta (su placement está resuelto por evidencia) ni los ``utility``.
- B4c: una tarjeta por host HTTP detectado (URL= literal del SAS); el default
  replica la llamada con requests; elegir SDK exige nombrar el paquete.
- B5: una ficha M-xxx a la vez; `Explicar más` re-presenta con detalle;
  `postponed` solo existe vía texto libre.
"""

from __future__ import annotations

from pathlib import Path

from sas_migrator.core import batches, macro_params
from sas_migrator.core.interview._io import load_json, load_yaml
from sas_migrator.core.models.interview import (
    CardProgress,
    InterviewCard,
    Question,
    QuestionType,
)
from sas_migrator.core.utils.node_io import load_node, work_inputs

INTERVIEW = "post_analysis"
PHASE = 4

# Opciones canónicas (los tests de snapshot las protegen por regresión).
MAPPING_CONFIRM_OPTIONS = ["Confirmar todos", "Revisar en texto libre"]
ORPHAN_OPTIONS = ["Excluirlos", "Mantenerlos"]
CODELESS_OPTIONS = ["Traducir a mano", "Excluir de la migración"]
QUERY_POLICY_OPTIONS = [
    "Excluir todas",
    "Migrar todas a un notebook aparte",
    "Revisar una por una",
]
QUERY_REVIEW_OPTIONS = ["Descartar", "Agregar al notebook de consultas"]
PREPROCESS_OPTIONS = ["Sí, automatizar en Python", "No, lo preparo a mano"]
# B4 no tiene lista de opciones: la respuesta es el valor de cada variable, y
# una lista con "no declarar nada" como única alternativa real sería la opción
# decorativa que esta tarjeta tenía antes. Enter responde esto.
MACRO_PARAMS_SKIP = "dejarlas sin valor (supuestos visibles en el plan)"
DB_CONNECT_OPTIONS = ["Sí, conectar a la base de datos", "No, usar otra fuente (solo archivos)"]
PREFIX_OPTIONS = ["Es una base de datos", "Es un archivo Excel",
                  "Es una ruta de archivos (no BD)", "No sé"]
DB_CONNECTION_OPTIONS = ["Usar la conexión por defecto del proyecto", "Especificar otra conexión"]
EXECUTION_TARGET_OPTIONS = [
    "En la base de datos (SQL)",
    "En pandas (extraer con el filtro en el WHERE y procesar en Python)",
]
# B4d:temp-tables — cómo se materializan los WORK que nacen de la base. El
# orden importa: apply mapea [0]→session_sql, [1]→dataframe.
TEMP_TABLE_OPTIONS = [
    "Temporales de sesión en la base (#tmp, misma conexión todo el notebook)",
    "DataFrames en pandas (bajar con pd.read_sql y operar en memoria)",
]
TEMP_TABLE_POLICY_OPTIONS = [*TEMP_TABLE_OPTIONS, "Decidir nodo por nodo"]
# B4e:dataset-files — qué es un `.sas7bdat` citado por ruta. El orden importa:
# apply mapea [0]→db_table, [1]→file.
DATASET_FILE_OPTIONS = [
    "Ya existen como tabla en la base (usar la tabla, no el archivo)",
    "Son archivos de disco: leerlos con pandas (ingesta)",
]
DB_ROLE_OPTIONS = ["Solo lectura (fuente)", "Solo escritura (destino)", "Lectura y escritura"]
DB_MAPPING_OPTIONS = ["Mantener todos los nombres", "Renombrar alguna base"]
# El rename NO es una opción de la lista: se escribe. El formato se muestra en
# la tarjeta y se repite en el aviso al rechazar (graph/interviews.py) desde
# esta única fuente — decir «uno por línea» donde el prompt es de una sola
# línea mandaba a escribir algo que la terminal no acepta.
DB_MAPPING_RENAME_FORMAT = (
    "`LIB -> NUEVA` (varios separados por coma) o `todas -> NUEVA` para "
    "mandarlas todas a la misma base"
)
DB_RENAME_CONFIRM_OPTIONS = ["Sí, renombrar así", "No, corregir"]
API_MODE_OPTIONS = [
    "Replicar la llamada HTTP con requests",
    "Usar una librería/SDK oficial (indico el paquete en texto libre)",
]
CELL_LOGGING_OPTIONS = ["Sí, agregar logging de resultados", "No, notebooks sin logging"]
IMPROVEMENT_OPTIONS = ["Aprobar", "Rechazar", "Explicar más"]
IMPROVEMENT_DETAIL_OPTIONS = ["Aprobar", "Rechazar"]
CLOSURE_OPTIONS = ["Sí, proceder al plan de traducción", "No, detener aquí"]
# Tarjetas de POLÍTICA: colapsan N interrupts idénticos en 1 decisión, con
# "revisar de a uno" siempre disponible — el mismo criterio que ya bajó las
# consultas de inspección de 28 preguntas a 1.
CODELESS_POLICY_OPTIONS = ["Aplicar a todos su opción recomendada", "Revisar de a uno"]
PREFIX_POLICY_OPTIONS = [
    "Revisar de a uno",
    "Todos son bases de datos",
    "Todos son archivos Excel",
    "Todos son rutas de archivos (no BD)",
]
IMPROVEMENT_POLICY_OPTIONS = [
    "Aprobar en bloque las de riesgo bajo y revisar el resto",
    "Revisar todas de a una",
]


def _en_scope(node_id: object, scope: set[str] | None) -> bool:
    """¿Este nodo entra en el lote actual?

    ``scope=None`` es "sin lotes: todo entra" — el caso de siempre. Preguntar
    por los librefs o las consultas de un flujo que no se va a traducir en esta
    corrida es cobrarle al usuario tiempo por trabajo que no va a pasar.
    """
    return scope is None or str(node_id or "") in scope


def _card(card_id: str, block_id: str, title: str, **kwargs) -> InterviewCard:
    return InterviewCard(
        card_id=card_id,
        interview_type=INTERVIEW,
        phase=PHASE,
        block_id=block_id,
        title=title,
        **kwargs,
    )


# ── B1: confirmación de mapping ─────────────────────────────────────────────

def build_mapping_card(
    state_dir: Path, scope: set[str] | None = None
) -> InterviewCard | None:
    doc = load_json(Path(state_dir) / "file_mapping.json") or {}
    mappings = [
        m
        for m in doc.get("mappings", [])
        if isinstance(m, dict) and (not m.get("node_id") or _en_scope(m.get("node_id"), scope))
    ]
    if not mappings:
        return None

    def _weak(m: dict) -> bool:
        return float(m.get("confidence") or 0) < 0.5

    high = [m for m in mappings if not _weak(m)]
    # Confianza baja no es lo mismo que duda: el matcher marca
    # ``needs_confirmation: false`` cuando ya resolvió el caso (una salida del
    # propio SAS no es una entrada). Eso no se pregunta — pero tampoco
    # desaparece: va como evidencia de Q-B1M-3, que es justo la pregunta que
    # puede desmentirlo.
    low = [m for m in mappings if _weak(m) and m.get("needs_confirmation", True)]
    discarded = [m for m in mappings if _weak(m) and not m.get("needs_confirmation", True)]

    def _line(m: dict) -> str:
        name = Path(str(m.get("file_path", ""))).name
        node = m.get("node_id") or "sin nodo"
        return f"file_mapping.json: {name} → {node} (confianza {m.get('confidence', 0)})"

    def _discard_line(m: dict) -> str:
        name = Path(str(m.get("file_path", ""))).name
        reason = next((str(r) for r in m.get("reasons", []) if r), "sin coincidencia con la DAG")
        return f"file_mapping.json: {name} — descartado ({reason})"

    questions: list[Question] = []
    if high:
        questions.append(
            Question(
                id="Q-B1M-1",
                text=(
                    f"Detecté {len(high)} match(es) de datos con confianza alta/media. "
                    "¿Confirmamos?"
                ),
                question_type=QuestionType.APPROVAL,
                options=list(MAPPING_CONFIRM_OPTIONS),
                recommended_default="Confirmar todos",
                evidence=[_line(m) for m in high],
            )
        )
    if low:
        questions.append(
            Question(
                id="Q-B1M-2",
                text=(
                    f"{len(low)} match(es) quedaron con baja confianza. ¿Puedes confirmar "
                    "alguno o los dejamos pendientes?"
                ),
                required=False,
                recommended_default="dejarlos pendientes",
                evidence=[_line(m) for m in low],
            )
        )
    questions.append(
        Question(
            id="Q-B1M-3",
            text="¿Hay archivos de entrada importantes que no aparezcan en la lista?",
            required=False,
            recommended_default="no",
            evidence=[_discard_line(m) for m in discarded],
        )
    )
    return _card(
        "B1-mapping",
        "B1-mapping-confirm",
        "Confirmación de mapping de datos",
        transition="Terminé el análisis, vamos con las decisiones:",
        questions=questions,
    )


# ── B2: alcance ─────────────────────────────────────────────────────────────

def flow_option(flow: dict) -> str:
    """Formato canónico de opción de flujo — apply la compara por igualdad.

    Primero lo que el usuario reconoce (nombre y tamaño) y al final el id
    técnico del .egp: ``ProcessFlowContainer-8iloVuuXSe8CJiAb`` es ruido para
    elegir, pero es el único identificador estable, así que no se oculta.
    """
    label = flow.get("pfd_label") or "(sin etiqueta)"
    return f"{label} ({flow.get('node_count', 0)} nodos) · {flow.get('pfd_id')}"


def _flow_dependencies(state_dir: Path) -> dict[str, set[str]]:
    """pfd_id → flujos de los que depende (aristas del DAG que cruzan flujos).

    Traducir un flujo cuyas entradas las produce un flujo diferido es legítimo
    —el SAS ya dejó esas tablas en la BD—, pero la fase 7 lo va a reportar como
    fuente faltante. Que se vea AL ELEGIR, no tres fases después.
    """
    index = load_json(Path(state_dir) / "nodes_index.json") or {}
    pfd_by_node = {
        str(n["id"]): str(n.get("pfd_id") or "") for n in index.get("nodes", []) if n.get("id")
    }
    deps: dict[str, set[str]] = {}
    fg = load_json(Path(state_dir) / "flow_graph.json") or {}
    for edge in fg.get("edges", []):
        origen = pfd_by_node.get(str(edge.get("source")), "")
        destino = pfd_by_node.get(str(edge.get("target")), "")
        if origen and destino and origen != destino:
            deps.setdefault(destino, set()).add(origen)
    return deps


def _batch_question(
    flows: list[dict], state_dir: Path, *, question_id: str, text: str
) -> Question:
    """La ÚNICA pregunta de flujos: qué se traduce AHORA.

    Lo que no entra queda **diferido**, nunca descartado, y vuelve a ofrecerse
    en el lote siguiente. No hay una pregunta gemela de exclusión definitiva:
    convivían dos listas idénticas de N flujos donde una descartaba para
    siempre y la otra solo postergaba, y en pantalla no se distinguían.
    Postergar indefinidamente cuesta una línea en `status`; excluir de más
    cuesta un flujo que nadie vuelve a mirar.
    """
    labels = {str(f.get("pfd_id")): f.get("pfd_label") or str(f.get("pfd_id")) for f in flows}
    deps = _flow_dependencies(state_dir)
    evidence: list[str] = [
        "flow_summary.json: resumen por flujo (tipos de nodo, entradas y salidas)"
    ]
    for flow in flows:
        pfd = str(flow.get("pfd_id"))
        previos = sorted(labels[d] for d in deps.get(pfd, set()) if d in labels)
        if previos:
            evidence.append(f"{labels[pfd]} recibe datos de: {', '.join(previos)}")
    if len(evidence) == 1:
        evidence.append("flow_graph.json: ningún flujo depende de otro")
    return Question(
        id=question_id,
        text=text,
        question_type=QuestionType.MULTI_CHOICE,
        # No requerida a propósito: sin respuesta son todos, que es el
        # comportamiento de siempre. Un guion de respuestas viejo no puede
        # empezar a fallar por una pregunta que no existía.
        required=False,
        options=[flow_option(f) for f in flows],
        recommended_default="todos",
        evidence=evidence,
    )


def _node_labels(state_dir: Path) -> dict[str, str]:
    """node_id → nombre que el nodo tiene en EG (vacío si no tiene)."""
    index = load_json(Path(state_dir) / "nodes_index.json") or {}
    return {
        str(n["id"]): str(n.get("label") or "")
        for n in index.get("nodes", [])
        if n.get("id")
    }


def _orphan_nodes(state_dir: Path) -> list[str]:
    """Nodos sin ninguna arista en el DAG (candidatos a obsoletos)."""
    fg = load_json(Path(state_dir) / "flow_graph.json") or {}
    connected: set[str] = set()
    for e in fg.get("edges", []):
        connected.add(str(e.get("source")))
        connected.add(str(e.get("target")))
    index = load_json(Path(state_dir) / "nodes_index.json") or {}
    return sorted(
        n["id"]
        for n in index.get("nodes", [])
        if n["id"] not in connected and not n.get("native_task")
    )


def build_next_batch_card(state_dir: Path) -> InterviewCard | None:
    """Lote siguiente: el alcance ya está decidido, solo falta qué sigue ahora.

    Aparece cuando ``translation_batches.yaml`` existe — es decir, cuando el
    usuario ya eligió trabajar por lotes y cerró al menos uno.
    """
    doc_ignored = load_yaml(Path(state_dir) / "ignored_nodes.yaml") or {}
    ignored = {str(n) for n in (doc_ignored.get("ignored_nodes") or [])}
    pendientes = batches.pending_flows(state_dir, ignored=ignored)
    if not pendientes:
        return None

    doc = batches.load(state_dir)
    hechos = [b for b in (doc.batches if doc else []) if b.status == "closed"]
    total_nodes = sum(int(f.get("node_count", 0)) for f in pendientes)
    return _card(
        "B2-scope:batch",
        "B2-scope",
        "Lote siguiente",
        transition="; ".join(
            f"lote {b.number} cerrado: {', '.join(b.labels) or len(b.pfd_ids)}" for b in hechos
        ),
        questions=[
            _batch_question(
                pendientes,
                state_dir,
                question_id="Q-B2-1L",
                text=(
                    f"Quedan {len(pendientes)} Process Flow(s) sin traducir "
                    f"({total_nodes} nodos). ¿Cuáles entran en este lote?"
                ),
            )
        ],
    )


def build_scope_flows_card(state_dir: Path) -> InterviewCard | None:
    summary = load_json(Path(state_dir) / "flow_summary.json") or {}
    flows = [f for f in summary.get("flows", []) if f.get("migratable_candidate")]
    if not flows:
        return None

    total_nodes = sum(int(f.get("node_count", 0)) for f in flows)
    questions: list[Question] = []
    # Con un solo flujo no hay lote que elegir: preguntarlo sería ruido.
    if len(flows) > 1:
        questions.append(
            _batch_question(
                flows,
                state_dir,
                question_id="Q-B2-1L",
                text=(
                    f"El .egp contiene {len(flows)} Process Flow(s) migrable(s) "
                    f"({total_nodes} nodos en total). Cada flujo es un notebook "
                    "independiente. ¿Cuáles traducimos en este primer lote? Los "
                    "demás quedan pendientes: `sas-migrator resume` los vuelve a "
                    "ofrecer y no se descarta ninguno."
                ),
            )
        )
    orphans = _orphan_nodes(state_dir)
    if orphans:
        etiquetas = _node_labels(state_dir)
        questions.append(
            Question(
                id="Q-B2-2",
                text=(
                    f"Estos {len(orphans)} nodo(s) no tienen aristas en el DAG (posibles "
                    "obsoletos). ¿Los excluimos de la migración inicial?"
                ),
                question_type=QuestionType.APPROVAL,
                options=list(ORPHAN_OPTIONS),
                recommended_default="Excluirlos",
                # Con el id pelado se le pedía al usuario aprobar la exclusión
                # de nodos que no podía identificar. El nombre de EG es lo
                # único que le permite decidir.
                evidence=[
                    f"flow_graph.json: {etiquetas.get(nid) or nid}"
                    f"{f' ({nid})' if etiquetas.get(nid) else ''} sin aristas"
                    for nid in orphans
                ],
            )
        )
    # Q-B2-3 ("¿algún nodo que no se usa?") se eliminó: ningún consumidor leía
    # la respuesta — la exclusión por nodo ya existe donde se decide de a uno
    # y con su motivo (huérfanos, nodos sin código). Una pregunta sin efecto
    # es exactamente el anti-patrón que esta entrevista ya corrigió en B4.
    if not questions:
        # Un solo flujo y sin huérfanos: no queda nada que preguntar.
        return None
    return _card(
        "B2-scope:flows",
        "B2-scope",
        "Alcance de la migración",
        questions=questions,
    )


def build_codeless_policy_card(cards: list[InterviewCard]) -> InterviewCard | None:
    """Política sobre los nodos sin código: N interrupts idénticos → 1.

    Con 3+ tarjetas, primero se ofrece aplicar a todas su opción recomendada
    (la misma que Enter elegiría de a una); «Revisar de a uno» sigue siendo
    el default recomendado — aprobar en bloque es opt-in, no el camino de
    Enter.
    """
    if len(cards) < 3:
        return None
    resumen = [
        f"{c.title} → {c.questions[0].recommended_default}" for c in cards
    ]
    return _card(
        "B2-codeless:policy",
        "B2-scope",
        "Nodos sin código — política",
        questions=[
            Question(
                id="Q-B2-4P",
                text=(
                    f"Hay {len(cards)} nodo(s) sin código SAS en el .egp. "
                    "¿Aplicamos a todos su opción recomendada, o los revisamos "
                    "de a uno?"
                ),
                question_type=QuestionType.SINGLE_CHOICE,
                options=list(CODELESS_POLICY_OPTIONS),
                recommended_default=CODELESS_POLICY_OPTIONS[1],
                evidence=resumen[:12],
            )
        ],
    )


def build_codeless_node_cards(
    state_dir: Path, scope: set[str] | None = None
) -> list[InterviewCard]:
    """Nodos sin código SAS extraíble — nunca se omiten en silencio.

    Bajo la misma pantalla conviven dos causas con recomendación OPUESTA, y
    por eso son dos tarjetas y no una:

    - Tarea nativa de EG (``native_task``): un asistente point-and-click. La
      lógica existe, pero EG la guarda como configuración y genera el SAS al
      ejecutar; excluirla pierde un paso real. Default: traducir a mano, y el
      texto libre del usuario es la especificación que usa el traductor.
    - Nodo sin payload: una tarea declarada en ``project.xml`` cuyo código no
      viene en el .egp (``tasks_without_code`` / ``queries_without_payload``
      del residuo). No hay lógica que describir — pedir una descripción es
      pedir que se invente. Default: excluir.

    Las consultas de inspección salieron de acá (``build_query_policy_card``):
    sí traen código, así que no hay nada que describir y la decisión es de
    alcance, no de traducción.
    """
    index = load_json(Path(state_dir) / "nodes_index.json") or {}
    others = sorted(
        (
            n
            for n in index.get("nodes", [])
            if (n.get("native_task") or n.get("requires_manual_review"))
            and not n.get("query_preview")
            and _en_scope(n.get("id"), scope)
        ),
        # Las nativas primero: son las que sí piden trabajo del usuario.
        key=lambda x: (not x.get("native_task"), x["id"]),
    )

    cards: list[InterviewCard] = []
    for i, n in enumerate(others, start=1):
        card = (
            _native_node_card(n) if n.get("native_task") else _codeless_node_card(n)
        )
        cards.append(
            card.model_copy(
                update={"progress": CardProgress(index=i, total=len(others))}
            )
        )
    return cards


def _native_node_card(n: dict) -> InterviewCard:
    label = n.get("label") or n["id"]
    flujo = n.get("pfd_label") or n.get("pfd_id") or "?"
    return _card(
        f"B2-scope:native:{n['id']}",
        "B2-scope",
        f"Tarea nativa de EG: {label}",
        questions=[
            Question(
                id=f"Q-B2-4-{n['id']}",
                text=(
                    f"El nodo '{label}' ({n['id']}) es una tarea de "
                    "Enterprise Guide sin código SAS extraíble. ¿Lo "
                    "excluimos, o lo traducimos a mano con tu "
                    "descripción de lo que hace?"
                ),
                question_type=QuestionType.SINGLE_CHOICE,
                options=list(CODELESS_OPTIONS),
                recommended_default="Traducir a mano",
                evidence=[
                    f"nodes_index.json: {n['id']} — tipo "
                    f"{n.get('node_type', '?')}, flujo {flujo}",
                    "el asistente no guarda SAS (lo genera al ejecutar); "
                    "excluirlo pierde el paso",
                ],
            )
        ],
    )


def _codeless_node_card(n: dict) -> InterviewCard:
    """Tarea con código declarado pero ausente del .egp: nada que describir."""
    label = n.get("label") or n["id"]
    flujo = n.get("pfd_label") or n.get("pfd_id") or "?"
    es_consulta = str(n.get("node_type", "")).upper() == "QUERY"
    faltante = (
        "el .egp no trae el SQL de la consulta ni se pudo recuperar del log "
        "de la última corrida"
        if es_consulta
        else "el .egp declara el nodo pero no trae su code.sas: está vacío"
    )
    return _card(
        f"B2-scope:codeless:{n['id']}",
        "B2-scope",
        f"Nodo sin código en el .egp: {label}",
        questions=[
            Question(
                id=f"Q-B2-4-{n['id']}",
                text=(
                    f"El nodo '{label}' ({n['id']}) está declarado en el flujo "
                    "pero el .egp no trae su código. ¿Lo excluimos, o lo "
                    "traducimos a mano con tu descripción de lo que hace?"
                ),
                question_type=QuestionType.SINGLE_CHOICE,
                options=list(CODELESS_OPTIONS),
                # Al revés que la nativa: acá no hay lógica guardada en otro
                # formato, no hay nada. Recomendar «traducir a mano» sería
                # pedirle al usuario que describa un nodo vacío de memoria.
                recommended_default="Excluir de la migración",
                evidence=[
                    f"nodes_index.json: {n['id']} — tipo "
                    f"{n.get('node_type', '?')}, {n.get('loc', 0)} líneas, "
                    f"flujo {flujo}",
                    faltante,
                    *(
                        ["sin datasets de entrada ni salida: ningún nodo "
                         "depende de sus datos"]
                        if not n.get("n_inputs") and not n.get("n_outputs")
                        else []
                    ),
                ],
            )
        ],
    )


def preview_queries(state_dir: Path, scope: set[str] | None = None) -> list[dict]:
    """Consultas de inspección de EG, en orden estable.

    El selector es el flag ``query_preview`` que ya dejó el extractor (salidas
    ``WORK.QUERY_FOR_*`` que nadie consume). Es el MISMO conjunto que rutea la
    fase 5 al notebook de consultas: si acá y allá divergieran, un nodo podría
    quedar sin notebook o duplicado en dos.
    """
    index = load_json(Path(state_dir) / "nodes_index.json") or {}
    return sorted(
        (
            n
            for n in index.get("nodes", [])
            if n.get("query_preview") and _en_scope(n.get("id"), scope)
        ),
        key=lambda n: n["id"],
    )


def build_query_policy_card(
    state_dir: Path, scope: set[str] | None = None
) -> InterviewCard | None:
    """UNA pregunta para las N consultas de inspección.

    Son N repeticiones de la misma decisión, sobre nodos que el extractor ya
    probó que no alimentan a nadie. Preguntar por nodo cobra N veces algo que
    se decide una: la misma razón por la que B4b pregunta por causa raíz
    (prefijo sin confirmar) y no por cada nodo afectado. Quien igual quiera
    verlas de a una tiene la tercera opción, y ahí sí cada consulta trae su SQL.
    """
    queries = preview_queries(state_dir, scope)
    if not queries:
        return None
    por_flujo: dict[str, int] = {}
    for n in queries:
        flujo = n.get("pfd_label") or n.get("pfd_id") or "?"
        por_flujo[flujo] = por_flujo.get(flujo, 0) + 1
    reparto = " · ".join(
        f"{flujo} {n}" for flujo, n in sorted(por_flujo.items(), key=lambda kv: (-kv[1], kv[0]))
    )
    return _card(
        "B2-scope:queries",
        "B2-scope",
        f"Consultas de inspección de Enterprise Guide ({len(queries)})",
        transition="Se armaron en la GUI de EG; ninguna alimenta a otro nodo.",
        questions=[
            Question(
                id="Q-B2-4Q",
                text=f"¿Qué hacemos con las {len(queries)} consultas de inspección?",
                question_type=QuestionType.SINGLE_CHOICE,
                options=list(QUERY_POLICY_OPTIONS),
                recommended_default="Excluir todas",
                evidence=[
                    f"nodes_index.json: {len(queries)} nodos marcados query_preview",
                    f"reparto por flujo: {reparto}",
                    "ninguna de sus salidas la lee otro nodo: excluirlas no corta la cadena",
                    "el SQL de cada una está en state/nodes/<id>.json",
                ],
            )
        ],
        progress=CardProgress(index=1, total=1),
    )


def build_query_review_cards(
    state_dir: Path, scope: set[str] | None = None
) -> list[InterviewCard]:
    """Una tarjeta por consulta, con su SQL — solo si el usuario pidió revisar.

    De a una y no las N juntas: la CLI manda las respuestas de una tarjeta
    recién cuando terminó de preguntarlas todas, así que una tarjeta con N
    preguntas convierte un Ctrl-C en la número 20 en 19 respuestas perdidas.
    """
    queries = preview_queries(state_dir, scope)
    total = len(queries)
    cards: list[InterviewCard] = []
    for i, n in enumerate(queries, start=1):
        label = n.get("label") or n["id"]
        flujo = n.get("pfd_label") or n.get("pfd_id") or "?"
        evidence = [f"nodes_index.json: {n['id']} — flujo {flujo}"]
        if _from_last_run(state_dir, n["id"]):
            evidence.append("SQL recuperado del log de la ÚLTIMA ejecución en EG")
        atada = work_inputs(_query_node(state_dir, n["id"]))
        if atada:
            evidence.append(
                f"lee {', '.join(atada)}: atada a su flujo, no va al notebook aparte"
            )
        cards.append(
            _card(
                f"B2-scope:query:{n['id']}",
                "B2-scope",
                f"Consulta {i} de {total}: {label}",
                questions=[
                    Question(
                        id=f"Q-B2-4-{n['id']}",
                        text=f"{label} ({n['id']})",
                        question_type=QuestionType.SINGLE_CHOICE,
                        options=list(QUERY_REVIEW_OPTIONS),
                        recommended_default="Descartar",
                        context=_query_sql(state_dir, n["id"]),
                        evidence=evidence,
                    )
                ],
                progress=CardProgress(index=i, total=total),
            )
        )
    return cards


def _query_node(state_dir: Path, node_id: str) -> dict:
    return load_node(Path(state_dir) / "nodes" / f"{node_id}.json") or {}


def _from_last_run(state_dir: Path, node_id: str) -> bool:
    return bool(_query_node(state_dir, node_id).get("metadata", {}).get("code_from_last_run"))


def _query_sql(state_dir: Path, node_id: str, max_lines: int = 14) -> str:
    """El SQL del nodo como bloque — decidir a ciegas no es decidir.

    Va en ``context`` y no en ``evidence`` porque es código: la evidencia son
    líneas sueltas con referencia a artefacto, y un SELECT troceado en viñetas
    pierde justo lo que hay que leer (la indentación que EG generó).
    """
    code = (_query_node(state_dir, node_id).get("code") or "").strip()
    if not code:
        return ""
    lines = code.splitlines()
    if len(lines) > max_lines:
        lines = [*lines[:max_lines], f"… (+{len(code.splitlines()) - max_lines} líneas)"]
    return "\n".join(lines)


# ── B3: pre-procesamiento ───────────────────────────────────────────────────

def build_preprocessing_card(state_dir: Path) -> InterviewCard | None:
    doc = load_json(Path(state_dir) / "profile_report.json")
    profiles = doc if isinstance(doc, list) else (doc or {}).get("profiles", [])
    problematic = [p for p in profiles if isinstance(p, dict) and p.get("error")]
    if not problematic:
        return None
    return _card(
        "B3-preprocessing",
        "B3-preprocessing",
        "Pre-procesamiento manual",
        questions=[
            Question(
                id="Q-B3-1",
                text=(
                    f"Detecté problemas de formato en {len(problematic)} archivo(s) de "
                    "entrada. ¿Automatizamos su preparación en Python?"
                ),
                question_type=QuestionType.APPROVAL,
                options=list(PREPROCESS_OPTIONS),
                recommended_default="Sí, automatizar en Python",
                evidence=[
                    f"profile_report.json: {Path(str(p.get('file_path', ''))).name} — "
                    f"{p.get('error')}"
                    for p in problematic
                ],
            ),
            Question(
                id="Q-B3-3",
                text="¿Hay algún ajuste manual previo al SAS que no esté en los archivos?",
                required=False,
                recommended_default="no",
            ),
        ],
    )


# ── B4: parámetros del SAS sin valor ────────────────────────────────────────

# Cuántas variables se nombran con su conteo antes de pasar a la línea resumen.
# El resto NO se oculta: se nombran todas, sin conteo, en una sola línea.
MACRO_EVIDENCE_LIMIT = 10


def build_macro_params_card(
    state_dir: Path, scope: set[str] | None = None
) -> InterviewCard | None:
    """Los valores de las macro vars que el .egp hereda del entorno.

    Antes esta tarjeta preguntaba si el usuario quería "aclarar" alguna
    ambigüedad, y las dos opciones hacían exactamente lo mismo: ningún ``apply``
    leía la respuesta y no existía la tanda de tarjetas que prometía la segunda.
    Lo único que resuelve un ``&Year`` es su VALOR, y ese es el que se pide acá
    — el mismo que el ``doctor`` reclama en ``run.macro_params`` y el que el
    ensamblador escribe en la celda ``parameters``.

    La lista sale del código de cada nodo (``macro_params.pending_macro_vars``),
    no del recorte de ``analysis_evidence.json``: ese trae las 20 más frecuentes
    y en un proyecto real dejaba afuera justo las raras —``&Analista`` entre
    ellas—, que son las que nadie puede adivinar. Y respeta el lote: preguntar
    por los parámetros de un flujo que esta corrida no traduce es cobrarle al
    usuario tiempo por trabajo que no va a pasar.
    """
    pendientes = macro_params.pending_macro_vars(state_dir, scope)
    if not pendientes:
        return None

    nombradas = pendientes[:MACRO_EVIDENCE_LIMIT]
    evidence = [
        f"&{var} — sin valor, en {n} nodo(s)" for var, n in nombradas
    ]
    resto = [var for var, _ in pendientes[MACRO_EVIDENCE_LIMIT:]]
    if resto:
        # Un "y 24 más" sin nombres deja al usuario aprobando a ciegas justo lo
        # que no se ve; los nombres entran igual, solo sin el conteo.
        evidence.append(f"y {len(resto)} más: {', '.join(resto)}")
    evidence.append(
        "sin valor, el notebook las deja en None y aborta al ejecutar diciendo "
        "cuál falta (celda 'parameters')"
    )
    return _card(
        "B4-macro-params",
        "B4-macro-params",
        f"Parámetros del SAS sin valor ({len(pendientes)})",
        transition=(
            "El .egp usa estas variables pero no las define: en SAS venían del "
            "entorno (autoexec, prompt de EG, la sesión)."
        ),
        questions=[
            Question(
                id="Q-B4-1P",
                text=(
                    "Si conoces el valor de alguna, escríbelo como "
                    "«Year=2024, Trim=4» (solo las que sepas). Las que queden sin "
                    "valor se registran como supuestos visibles en el plan y se "
                    "pueden declarar después en project_config.yaml → "
                    "run.macro_params."
                ),
                question_type=QuestionType.FREE_TEXT,
                required=False,
                recommended_default=MACRO_PARAMS_SKIP,
                evidence=evidence,
            )
        ],
    )


# ── B4b: conexiones a BD + resolución de placement ──────────────────────────

def _db_evidence(state_dir: Path) -> dict:
    return load_json(Path(state_dir) / "db_evidence.json") or {}


def build_db_step1_card(state_dir: Path) -> InterviewCard | None:
    """¿El resultado se conectará a la BD? Solo si hay evidencia de BD."""
    ev = _db_evidence(state_dir)
    librefs = ev.get("librefs", [])
    unverified = ev.get("unverified_prefixes", [])
    connects = ev.get("connect_to_statements", [])
    if not librefs and not unverified and not connects:
        return None

    evidence = [
        f"db_evidence.json: {lr.get('libref')} — {lr.get('table_count', 0)} tabla(s) en "
        f"{lr.get('node_count', 0)} nodo(s) ({lr.get('source')})"
        for lr in librefs
    ]
    if unverified:
        evidence.append(
            f"db_evidence.json: {len(unverified)} prefijo(s) sin confirmar: "
            + ", ".join(u.get("prefix", "?") for u in unverified)
        )
    if connects:
        evidence.append(
            f"db_evidence.json: {len(connects)} CONNECT TO explícito(s) (passthrough)"
        )
    return _card(
        "B4b:step1",
        "B4b-db-connections",
        "Conexión a base de datos",
        questions=[
            Question(
                id="Q-B4b-1",
                text=(
                    "El flujo SAS lee y escribe tablas vía librerías (LIBNAME/LIBREF). "
                    "¿Los notebooks resultantes accederán a esas tablas en una base "
                    "SQL Server?"
                ),
                question_type=QuestionType.SINGLE_CHOICE,
                options=list(DB_CONNECT_OPTIONS),
                recommended_default="Sí, conectar a la base de datos",
                evidence=evidence,
            )
        ],
    )


def unconfirmed_prefixes(state_dir: Path, scope: set[str] | None = None) -> list[dict]:
    """Causas raíz de placement ambiguo: prefijos sin LIBNAME que los confirme.

    Un prefijo confirmado (source=libname_statement) NO genera tarjeta — solo
    se pregunta lo que la evidencia no resolvió.
    """
    ev = _db_evidence(state_dir)
    causes: list[dict] = []

    def _vigente(node_ids: list) -> bool:
        # Una causa raíz cuyos nodos están todos diferidos se resuelve en el
        # lote que los traduzca, no en este.
        return scope is None or any(_en_scope(n, scope) for n in node_ids)

    for lr in ev.get("librefs", []):
        if lr.get("source") != "libname_statement":
            causes.append(
                {
                    "prefix": lr.get("libref"),
                    "tables": [t.get("table") for t in lr.get("tables", [])],
                    "node_ids": sorted(
                        {n for t in lr.get("tables", []) for n in t.get("node_ids", [])}
                    ),
                    "writes": any(
                        t.get("access") in ("write", "both") for t in lr.get("tables", [])
                    ),
                    "source": lr.get("source"),
                }
            )
    for u in ev.get("unverified_prefixes", []):
        causes.append(
            {
                "prefix": u.get("prefix"),
                "tables": u.get("tables", []),
                "node_ids": u.get("node_ids", []),
                "writes": False,
                "source": "unverified",
            }
        )
    return sorted(
        (c for c in causes if _vigente(c["node_ids"])), key=lambda c: str(c["prefix"])
    )


def build_placement_resolution_cards(
    state_dir: Path, scope: set[str] | None = None
) -> list[InterviewCard]:
    """Una tarjeta por causa raíz (prefijo sin confirmar), no por nodo."""
    causes = unconfirmed_prefixes(state_dir, scope)
    index = load_json(Path(state_dir) / "nodes_index.json") or {}
    ambiguous = [n for n in index.get("nodes", []) if n.get("placement") == "ambiguous"]

    cards: list[InterviewCard] = []
    for i, cause in enumerate(causes, start=1):
        prefix = str(cause["prefix"])
        affected = sorted(
            n["id"]
            for n in ambiguous
            if any(prefix in str(r) for r in n.get("placement_reasons", []))
        ) or cause["node_ids"]
        recommended = PREFIX_OPTIONS[0] if (cause["writes"] or len(cause["tables"]) > 2) \
            else PREFIX_OPTIONS[-1]
        evidence = [
            f"db_evidence.json: prefijo {prefix} ({cause['source']}) — "
            f"tablas: {', '.join(map(str, cause['tables'][:6])) or '—'}",
            f"nodos afectados: {', '.join(affected[:8]) or '—'}",
        ]
        cards.append(
            _card(
                f"B4b:resolve:{prefix}",
                "B4b-db-connections",
                f"Prefijo sin confirmar: {prefix}",
                questions=[
                    Question(
                        id=f"Q-B4b-R-{prefix}",
                        text=(
                            f"'{prefix}' se usa como LIBREF.TABLA pero ningún LIBNAME lo "
                            "declara. ¿De dónde salen esos datos?"
                        ),
                        question_type=QuestionType.SINGLE_CHOICE,
                        options=list(PREFIX_OPTIONS),
                        recommended_default=recommended,
                        evidence=evidence,
                    )
                ],
                progress=CardProgress(index=i, total=len(causes)),
            )
        )
    return cards


def project_db_aliases(state_dir: Path, confirmed: list[str] | None = None) -> list[str]:
    """Librefs de BD del proyecto, la más grande primero.

    "La más grande" = la que más tablas aporta: es la librería de trabajo del
    flujo y el default sensato cuando hay que elegir UNA base (B4e). El orden
    alfabético dejaba de default a la que tenía dos tablas sueltas.
    """
    ev = _db_evidence(state_dir)
    tamaño: dict[str, int] = {}
    for lr in ev.get("librefs", []):
        nombre = str(lr.get("libref") or "").upper()
        if nombre:
            tamaño[nombre] = max(tamaño.get(nombre, 0), len(lr.get("tables", [])))
    for p in confirmed or []:
        tamaño.setdefault(str(p).upper(), 0)
    return sorted(tamaño, key=lambda a: (-tamaño[a], a))


def _distinguishing_tails(rutas: list[str]) -> list[str]:
    """La cola MÁS CORTA de cada ruta que ya las distingue entre sí.

    Mostrar la carpeta contenedora no alcanza cuando las dos se llaman igual
    (`Carga_CI/511_HOGARES` y `15_SI_HOG/511_HOGARES`): el aviso decía
    «511_HOGARES, 511_HOGARES» y no desambiguaba nada. Y la cola que se
    muestra es, exactamente, una clave válida de override — el usuario copia
    lo que ve.
    """
    partes = [
        [p for p in r.replace("\\", "/").split("/") if p][-6:] for r in rutas
    ]
    partes = [[*p[:-1], Path(p[-1]).stem] for p in partes]
    for n in range(1, max(len(p) for p in partes) + 1):
        colas = ["/".join(p[-n:]) for p in partes]
        if len(set(colas)) == len(colas):
            return colas
    return ["/".join(p) for p in partes]


def build_dataset_files_card(
    state_dir: Path, confirmed: list[str] | None = None, scope: set[str] | None = None
) -> InterviewCard | None:
    """B4e — ¿los ``.sas7bdat`` citados por ruta son archivos o ya son tablas?

    El SAS los leía de disco porque él mismo era el motor. En la migración eso
    tiene dos lecturas y ninguna se deduce del código: o hay que ingestarlos
    con pandas, o la migración de datos ya los subió y hoy son tablas. Hasta
    que esta tarjeta existió no se preguntaba nunca — se asumía archivo, el
    nodo caía a ``hybrid`` y el traductor escribía
    ``pyreadstat.read_sas7bdat(Path("data") / …)`` contra un archivo que nadie
    había copiado al workspace.

    ``None`` si el flujo no cita ninguno: la tarjeta sin evidencia no se abre.
    """
    from sas_migrator.core import dataset_files
    from sas_migrator.core.config import load_project_config

    state_dir = Path(state_dir)
    refs = dataset_files.scan(state_dir, scope)
    if not refs:
        return None

    aliases = project_db_aliases(state_dir, confirmed)
    # Sin ningún libref de BD no hay base a la que mandarlos: la opción "ya son
    # tablas" sería un nombre calificado contra una conexión que no existe.
    if not aliases:
        return None
    alias = aliases[0]

    nodos = sorted({n for r in refs for n in r.node_ids})
    index = load_json(state_dir / "nodes_index.json") or {}
    placements = {str(n.get("id")): str(n.get("placement") or "") for n in index.get("nodes", [])}
    afectados = [n for n in nodos if placements.get(n) in ("hybrid", "pandas", "ambiguous")]
    por_carpeta: dict[str, int] = {}
    for r in refs:
        por_carpeta[r.folder] = por_carpeta.get(r.folder, 0) + 1
    reparto = " · ".join(
        f"{carpeta} {n}"
        for carpeta, n in sorted(por_carpeta.items(), key=lambda kv: (-kv[1], kv[0]))[:8]
    )
    escritos = [r for r in refs if r.writes]
    ejemplo = refs[0]

    evidence = [
        f"{len(refs)} archivo(s) .sas7bdat citados por ruta en {len(nodos)} nodo(s): "
        + ", ".join(r.stem for r in refs[:6])
        + (f" y {len(refs) - 6} más" if len(refs) > 6 else ""),
        f"carpetas de origen: {reparto}",
        f"si son tablas, el nombre sale del archivo: {ejemplo.stem}.sas7bdat → "
        f"{alias}.{ejemplo.stem.upper()}",
    ]
    if afectados:
        evidence.append(
            f"{len(afectados)} de esos nodos hoy NO corren en la base por esta "
            "evidencia de archivo (la ingesta obliga a pandas)"
        )
    if escritos:
        evidence.append(
            f"{len(escritos)} se ESCRIBEN ({', '.join(r.stem for r in escritos[:4])}): "
            "como tabla, la escritura va a la base con la semántica del SAS"
        )
    # El nombre sale del archivo, así que dos archivos homónimos se fusionan en
    # una sola tabla sin avisar. Puede ser correcto (el mismo dato citado desde
    # dos carpetas) o dos datasets distintos volviéndose uno: lo sabe el
    # usuario, y sin decírselo acá se entera recién con los datos mezclados.
    separables, solo_grafia = [], []
    for tabla, rutas in sorted(dataset_files.collisions(refs).items()):
        colas = _distinguishing_tails(rutas)
        # Si las colas solo difieren en mayúsculas, ninguna clave de override
        # las separa (se comparan sin distinguir case, como los nombres en la
        # base): prometer el remedio ahí sería mandar a escribir algo que no
        # hace nada.
        destino = solo_grafia if len({c.upper() for c in colas}) == 1 else separables
        destino.append(f"{tabla} ← {' | '.join(colas)}")
    if separables:
        evidence.append(
            f"OJO: {len(separables)} nombre(s) que comparten archivos distintos "
            f"y caerían en la MISMA tabla — {' · '.join(separables[:4])}. Si es "
            "el mismo dato, no hay nada que hacer; si no, separalos calificando "
            "con esa cola de la ruta (`PreSintesis/holding_c -> "
            "TABLAS.HOLDING_C_PRE`)"
        )
    if solo_grafia:
        evidence.append(
            f"OJO: {len(solo_grafia)} nombre(s) escritos con dos grafías en el "
            f"mismo lugar — {' · '.join(solo_grafia[:4])}. Para la base es UN "
            "nombre, así que se fusionan; si en el SAS eran datasets distintos, "
            "hay que darle otro nombre a uno en la base antes de traducir"
        )
    evidence.append(
        "como archivo, la ruta absoluta se relativiza a data/<carpeta>/<archivo> "
        "y el archivo tiene que existir en el workspace"
    )

    default_cfg = load_project_config(state_dir.parent).translation.dataset_file_strategy
    recomendada = (
        DATASET_FILE_OPTIONS[0]
        if default_cfg == dataset_files.DB_TABLE
        else DATASET_FILE_OPTIONS[1]
    )
    return _card(
        "B4e:dataset-files",
        "B4e-dataset-files",
        f"Datasets SAS citados por ruta ({len(refs)} .sas7bdat)",
        transition=(
            "El SAS los leía de disco porque él mismo era el motor; en SQL Server "
            "eso solo se puede si el archivo existe."
        ),
        questions=[
            Question(
                id="Q-B4e-1",
                text=(
                    f"El flujo referencia {len(refs)} dataset(s) SAS por ruta "
                    "(.sas7bdat). ¿Ya existen como tabla en la base, o son "
                    "archivos que hay que leer de disco?"
                ),
                question_type=QuestionType.SINGLE_CHOICE,
                options=list(DATASET_FILE_OPTIONS),
                recommended_default=recomendada,
                evidence=evidence,
            ),
            Question(
                id="Q-B4e-2",
                text=(
                    f"¿En qué base viven esas tablas? Enter deja `{alias}`. "
                    "Excepciones: `bd_mdt_511 -> GOBGENER` (o "
                    "`bd_mdt_511 -> GOBGENER.BD_MDT` si además cambió de nombre), "
                    "varias separadas por coma. Para uno de dos homónimos, "
                    "nombrá la carpeta: `PreSintesis/holding_c -> ...`."
                ),
                question_type=QuestionType.FREE_TEXT,
                required=False,
                recommended_default=alias,
                evidence=[
                    "bases declaradas: " + ", ".join(aliases),
                    "las tablas se agregan al catálogo de su alias en "
                    "db_connections.yaml (si no, el chequeo estático las "
                    "rechazaría como tabla desconocida)",
                ],
            ),
        ],
    )


def build_execution_target_card(
    state_dir: Path,
    confirmed: list[str],
    noise: list[str] | None = None,
    excel: list[str] | None = None,
    dataset_tables: dict[str, str] | None = None,
) -> InterviewCard | None:
    """B4d: ¿dónde corre el procesamiento de lo que es enteramente tablas?

    Es la preferencia real detrás de ``translation.default_target`` — una
    clave de YAML que nadie veía — convertida en decisión del usuario: unos
    quieren full SQL si todo pasa por tablas; otros prefieren bajar a pandas.
    Se pregunta DESPUÉS de resolver los prefijos (definen el universo) y solo
    si hay nodos elegibles: la tarjeta dice cuántos cambian con la respuesta y
    cuántos NO (archivos/Excel, PROCs de orden, passthrough) — prometer que
    "todo" corre en SQL cuando SQL Server no puede leer un xlsx sería mentir.

    ``None`` si ningún nodo puede correr entero en la base: preguntar sería
    decorativo.

    ``dataset_tables`` es la respuesta B4e de ESTA corrida (viaja en memoria —
    ADR-0002): sin ella, el conteo de nodos elegibles diría "3" donde la
    decisión que el usuario acaba de tomar deja 17.
    """
    from sas_migrator.core.parser.placement import project_db_librefs
    from sas_migrator.core.parser.segments import (
        classify_segments,
        node_placement_from_segments,
    )
    from sas_migrator.core.parser.statements import parse_sas_code, resolve_db_engines
    from sas_migrator.core.utils.node_io import load_node

    state_dir = Path(state_dir)
    engines = resolve_db_engines(state_dir.parent)
    parses = {}
    codes: dict[str, str] = {}
    for node_file in sorted((state_dir / "nodes").glob("*.json")):
        node = load_node(node_file) or {}
        if not node.get("id"):
            continue
        codes[node["id"]] = node.get("code") or ""
        parses[node["id"]] = parse_sas_code(codes[node["id"]], dataset_tables)

    db_libs = project_db_librefs(parses, engines)
    for lr in _db_evidence(state_dir).get("librefs", []):
        if lr.get("source") == "libname_statement":
            db_libs.add(str(lr.get("libref", "")).upper())
    db_libs |= {str(p).upper() for p in confirmed}
    if not db_libs:
        return None
    local = {str(p).upper() for p in [*(noise or []), *(excel or [])]}

    # Simula la respuesta "SQL": cuántos nodos correrían enteros en la base.
    enteros = mixtos = quedan_pandas = passthrough = sin_resolver = 0
    for nid, code in codes.items():
        segments = classify_segments(
            code, db_libs, engines, sql_first=True, local_librefs=local,
            dataset_tables=dataset_tables,
        )
        placement = (
            node_placement_from_segments(segments) if segments else "utility"
        )
        if placement == "sql_passthrough":
            passthrough += 1
        elif placement == "sql_pushdown":
            enteros += 1
        elif placement == "hybrid":
            mixtos += 1
        elif placement == "pandas":
            quedan_pandas += 1
        elif placement == "ambiguous":
            sin_resolver += 1
    if not enteros:
        return None

    from sas_migrator.core.config import load_project_config

    default_cfg = load_project_config(state_dir.parent).translation.default_target
    recomendada = (
        EXECUTION_TARGET_OPTIONS[0] if default_cfg == "sql" else EXECUTION_TARGET_OPTIONS[1]
    )
    no_cambian = []
    if mixtos:
        no_cambian.append(
            f"{mixtos} nodo(s) mixto(s) (archivos/Excel, PROCs de orden o lógica "
            "procedural): sus bloques SQL sí siguen la respuesta"
        )
    if quedan_pandas:
        no_cambian.append(f"{quedan_pandas} nodo(s) sin tablas de BD: pandas")
    if passthrough:
        no_cambian.append(f"{passthrough} nodo(s) CONNECT TO: ya corrían en la base")
    if sin_resolver:
        no_cambian.append(
            f"{sin_resolver} nodo(s) con prefijos sin resolver siguen ambiguous"
        )
    evidence = [
        f"elegibles: {enteros} nodo(s) trabajan íntegramente sobre tablas de "
        f"{', '.join(sorted(db_libs))} y pueden correr en cualquiera de los dos lados",
        "no cambia con esta respuesta: " + "; ".join(no_cambian)
        if no_cambian
        else "todos los nodos con datos son elegibles",
        f"project_config.yaml: translation.default_target = {default_cfg}",
    ]
    return _card(
        "B4d:execution-target",
        "B4d-execution-target",
        "Motor de ejecución por defecto",
        questions=[
            Question(
                id="Q-B4d-1",
                text=(
                    f"{enteros} nodo(s) leen y escriben SOLO tablas de la base y su "
                    "lógica es expresable en SQL. ¿Dónde corre su procesamiento?"
                ),
                question_type=QuestionType.SINGLE_CHOICE,
                options=list(EXECUTION_TARGET_OPTIONS),
                recommended_default=recomendada,
                evidence=evidence,
            )
        ],
    )


def _db_work_datasets(state_dir: Path, db_libs: set[str]) -> list[dict]:
    """Datasets WORK que nacen de la base y vuelven a cruzarse con ella en SQL.

    Candidato = algún nodo lo produce teniendo entradas de librefs BD
    (BD-born) y algún nodo —el mismo u otro— lo consume con placement SQL.
    Solo señales que ya existen: ``inputs``/``outputs`` calificados de
    ``nodes/<id>.json`` y el ``placement`` de ``nodes_index.json``.
    """
    state_dir = Path(state_dir)
    index = load_json(state_dir / "nodes_index.json") or {}
    placements = {
        str(n.get("id")): str(n.get("placement") or "")
        for n in index.get("nodes", [])
    }
    sql_like = {"sql_pushdown", "sql_passthrough", "hybrid"}

    producers: dict[str, list[str]] = {}
    consumers: dict[str, list[str]] = {}
    fuentes: dict[str, set[str]] = {}
    for node_file in sorted((state_dir / "nodes").glob("*.json")):
        node = load_node(node_file) or {}
        nid = str(node.get("id") or "")
        if not nid:
            continue
        entradas = [str(i).upper() for i in (node.get("inputs") or [])]
        salidas = [str(o).upper() for o in (node.get("outputs") or [])]
        entradas_bd = sorted(
            e for e in entradas if e.split(".", 1)[0] in db_libs
        )
        for ds in salidas:
            if ds.startswith("WORK.") and entradas_bd:
                producers.setdefault(ds, []).append(nid)
                fuentes.setdefault(ds, set()).update(entradas_bd)
        if placements.get(nid) in sql_like:
            for ds in entradas:
                if ds.startswith("WORK."):
                    consumers.setdefault(ds, []).append(nid)

    candidatos = []
    for ds in sorted(set(producers) & set(consumers)):
        candidatos.append(
            {
                "dataset": ds,
                "producers": sorted(set(producers[ds])),
                "consumers": sorted(set(consumers[ds])),
                "sources": sorted(fuentes.get(ds, set())),
                "cross_node": bool(
                    set(consumers[ds]) - set(producers[ds])
                ),
            }
        )
    return candidatos


def _temp_table_db_libs(state_dir: Path, confirmed: list[str]) -> set[str]:
    """Librefs BD del proyecto: LIBNAME + confirmaciones B4b (mismo cómputo
    que ``build_execution_target_card``)."""
    from sas_migrator.core.parser.placement import project_db_librefs
    from sas_migrator.core.parser.statements import parse_sas_code, resolve_db_engines

    state_dir = Path(state_dir)
    engines = resolve_db_engines(state_dir.parent)
    parses = {}
    for node_file in sorted((state_dir / "nodes").glob("*.json")):
        node = load_node(node_file) or {}
        if node.get("id"):
            parses[node["id"]] = parse_sas_code(node.get("code") or "")
    db_libs = project_db_librefs(parses, engines)
    for lr in _db_evidence(state_dir).get("librefs", []):
        if lr.get("source") == "libname_statement":
            db_libs.add(str(lr.get("libref", "")).upper())
    return db_libs | {str(p).upper() for p in confirmed}


def build_temp_table_policy_card(
    state_dir: Path,
    confirmed: list[str],
    noise: list[str] | None = None,
    excel: list[str] | None = None,
    execution_target: str = "",
) -> InterviewCard | None:
    """B4d:temp-tables — cómo se materializan los WORK que nacen de la base.

    Refinación de Q-B4d-1: solo tiene sentido con target sql (con pandas,
    WORK ya es memoria y la pregunta sería decorativa). ``execution_target``
    es la respuesta B4d de ESTA corrida (viaja en memoria — ADR-0002); vacío
    → vale el efectivo del proyecto.

    La causa raíz de esta tarjeta es real: sin decisión, el traductor
    materializó el mismo dataset (EJEC_CGR) de dos maneras distintas en el
    mismo notebook, y 7 de 12 temporales quedaron creadas en una conexión del
    pool y consultadas en otra (una ``#tmp`` no sobrevive ese cambio).
    """
    from sas_migrator.core.config import effective_default_target, load_project_config

    state_dir = Path(state_dir)
    objetivo = execution_target or effective_default_target(state_dir.parent)
    if objetivo != "sql":
        return None
    db_libs = _temp_table_db_libs(state_dir, confirmed)
    if not db_libs:
        return None
    candidatos = _db_work_datasets(state_dir, db_libs)
    if not candidatos:
        return None

    default_cfg = load_project_config(state_dir.parent).translation.temp_table_strategy
    recomendada = (
        TEMP_TABLE_POLICY_OPTIONS[0]
        if default_cfg == "session_sql"
        else TEMP_TABLE_POLICY_OPTIONS[1]
    )
    cruzan = [c for c in candidatos if c["cross_node"]]
    nombres = ", ".join(c["dataset"] for c in candidatos[:6])
    evidence = [
        f"{len(candidatos)} dataset(s) WORK nacen de tablas de "
        f"{', '.join(sorted(db_libs))} y se vuelven a cruzar en SQL: {nombres}",
        f"project_config.yaml: translation.temp_table_strategy = {default_cfg}",
        "DataFrames: cada cruce posterior baja la tabla a memoria o cruza en "
        "pandas; algunos nodos contados como enteros en la pregunta anterior "
        "pueden volverse mixtos",
    ]
    if cruzan:
        ej = cruzan[0]
        evidence.insert(
            1,
            f"{len(cruzan)} cruzan de un nodo a otro (p. ej. {ej['dataset']}: "
            f"{ej['producers'][0]} → {ej['consumers'][0]})",
        )
    return _card(
        "B4d:temp-tables",
        "B4d-execution-target",
        "Tablas temporales (datasets WORK)",
        questions=[
            Question(
                id="Q-B4d-2",
                text=(
                    "Los datasets WORK de este flujo nacen de tablas de la base "
                    "y vuelven a cruzarse con ellas en SQL. ¿Cómo se "
                    "materializan en los notebooks?"
                ),
                question_type=QuestionType.SINGLE_CHOICE,
                options=list(TEMP_TABLE_POLICY_OPTIONS),
                recommended_default=recomendada,
                evidence=evidence,
            )
        ],
    )


def build_temp_table_node_cards(
    state_dir: Path,
    confirmed: list[str],
    noise: list[str] | None = None,
    excel: list[str] | None = None,
    scope: set[str] | None = None,
) -> list[InterviewCard]:
    """Tarjetas por nodo para «Decidir nodo por nodo» (B4d:tmp:<id>).

    Una por nodo candidato (produce o consume un WORK BD-born en SQL), con la
    evidencia de qué datasets toca y desde qué tablas nacen.
    """
    state_dir = Path(state_dir)
    db_libs = _temp_table_db_libs(state_dir, confirmed)
    if not db_libs:
        return []
    candidatos = _db_work_datasets(state_dir, db_libs)
    por_nodo: dict[str, dict[str, list]] = {}
    for c in candidatos:
        for nid in c["producers"]:
            por_nodo.setdefault(nid, {"crea": [], "consume": []})["crea"].append(c)
        for nid in c["consumers"]:
            por_nodo.setdefault(nid, {"crea": [], "consume": []})["consume"].append(c)

    index = load_json(state_dir / "nodes_index.json") or {}
    placements = {
        str(n.get("id")): str(n.get("placement") or "")
        for n in index.get("nodes", [])
    }
    nodos = sorted(nid for nid in por_nodo if _en_scope(nid, scope))
    cards: list[InterviewCard] = []
    for i, nid in enumerate(nodos, start=1):
        node = load_node(state_dir / "nodes" / f"{nid}.json") or {}
        label = str(node.get("label") or nid)
        partes = []
        for c in por_nodo[nid]["crea"]:
            desde = ", ".join(c["sources"][:3]) or "tablas de la base"
            partes.append(f"crea {c['dataset']} desde {desde}")
        for c in por_nodo[nid]["consume"]:
            if nid not in c["producers"]:
                partes.append(f"consume {c['dataset']} (creado en otro nodo)")
            elif not por_nodo[nid]["crea"]:
                partes.append(f"consume {c['dataset']}")
        evidence = [
            "; ".join(partes) or "toca datasets WORK nacidos de la base",
            f"placement: {placements.get(nid) or 'sin clasificar'}",
        ]
        cards.append(
            _card(
                f"B4d:tmp:{nid}",
                "B4d-execution-target",
                f"Temporales de: {label}",
                questions=[
                    Question(
                        id=f"Q-B4d-T-{nid}",
                        text=(
                            f"¿Cómo materializa '{label}' sus datasets WORK "
                            "nacidos de la base?"
                        ),
                        question_type=QuestionType.SINGLE_CHOICE,
                        options=list(TEMP_TABLE_OPTIONS),
                        recommended_default=TEMP_TABLE_OPTIONS[0],
                        evidence=evidence,
                    )
                ],
                progress=CardProgress(index=i, total=len(nodos)),
            )
        )
    return cards


def build_db_connection_card(state_dir: Path) -> InterviewCard:
    """Paso 2 de B4b (solo si step1 = sí): qué conexión usar y con qué rol."""
    from sas_migrator.core.config import load_project_config

    cfg = load_project_config(Path(state_dir).parent)
    default_server = cfg.db.default_server
    ev = _db_evidence(state_dir)
    any_write = any(
        t.get("access") in ("write", "both")
        for lr in ev.get("librefs", [])
        for t in lr.get("tables", [])
    )
    server_evidence = (
        [f"project_config.yaml: default_server = {default_server}"]
        if default_server
        else ["project_config.yaml: sin default_server configurado"]
    )
    return _card(
        "B4b:step2",
        "B4b-db-connections",
        "Conexión a usar",
        questions=[
            Question(
                id="Q-B4b-2",
                text=(
                    f"¿Qué servidor SQL Server usarán los notebooks? El proyecto "
                    f"trae '{default_server}' como default."
                    if default_server
                    else "¿Qué servidor SQL Server usarán los notebooks? El proyecto "
                    "no tiene un servidor por defecto configurado."
                ),
                question_type=QuestionType.SINGLE_CHOICE,
                options=list(DB_CONNECTION_OPTIONS),
                recommended_default=(
                    "Usar la conexión por defecto del proyecto"
                    if default_server
                    else "Especificar otra conexión"
                ),
                evidence=server_evidence,
            ),
            Question(
                id="Q-B4b-4",
                text="¿La conexión se usa como fuente, destino o ambos?",
                question_type=QuestionType.SINGLE_CHOICE,
                options=list(DB_ROLE_OPTIONS),
                recommended_default=(
                    "Lectura y escritura" if any_write else "Solo lectura (fuente)"
                ),
                evidence=[
                    "db_evidence.json: "
                    + ("hay tablas con escritura detectada" if any_write else "solo lecturas")
                ],
            ),
        ],
    )


def _db_mapping_entries(
    state_dir: Path, confirmed_prefixes: list[str] | None = None
) -> list[tuple[str, int]]:
    """Las librerías del mapeo con su cantidad de tablas, ordenadas."""
    ev = _db_evidence(state_dir)
    confirmed = set(confirmed_prefixes or [])
    entries: list[tuple[str, int]] = [
        (str(lr.get("libref")), int(lr.get("table_count", 0)))
        for lr in ev.get("librefs", [])
        if lr.get("source") == "libname_statement" or str(lr.get("libref")) in confirmed
    ]
    entries.extend(
        (str(c["prefix"]), len(c["tables"]))
        for c in unconfirmed_prefixes(state_dir)
        if str(c["prefix"]) in confirmed
    )
    return sorted(set(entries))


def db_mapping_librefs(
    state_dir: Path, confirmed_prefixes: list[str] | None = None
) -> list[str]:
    """Las librerías que la tarjeta de mapeo pone en pantalla.

    La entrevista las necesita para expandir ``todas -> NUEVA`` y para rechazar
    un rename que nombra una librería que no existe (un typo renombraba nada,
    en silencio).
    """
    return [libref for libref, _ in _db_mapping_entries(state_dir, confirmed_prefixes)]


def build_db_mapping_card(
    state_dir: Path, confirmed_prefixes: list[str] | None = None
) -> InterviewCard | None:
    """Paso 3 de B4b: mapeo libref → base. Los nombres de tabla nunca cambian.

    ``confirmed_prefixes``: prefijos que la resolución de placement confirmó
    como BD en esta misma entrevista — también entran al mapeo.
    """
    entries = _db_mapping_entries(state_dir, confirmed_prefixes)
    if not entries:
        return None
    return _card(
        "B4b:step3",
        "B4b-db-connections",
        "Mapeo de librerías SAS a bases",
        questions=[
            Question(
                id="Q-B4b-5",
                text=(
                    "Propongo mantener el nombre de cada librería SAS como nombre de base "
                    "(esquema dbo, tablas sin cambio). ¿Mantenemos todos los nombres? "
                    f"Para renombrar, escribí {DB_MAPPING_RENAME_FORMAT}."
                ),
                question_type=QuestionType.SINGLE_CHOICE,
                options=list(DB_MAPPING_OPTIONS),
                recommended_default="Mantener todos los nombres",
                evidence=[
                    f"{libref}.TABLA → {libref}.dbo.TABLA ({count} tabla(s))"
                    for libref, count in entries
                ],
            )
        ],
        # Acá el texto libre SÍ decide: el rename no es una opción de la lista,
        # se escribe, y `_write_db_connections` lo lee con `parse_renames`. Sin
        # esto la tarjeta prometía «el texto libre queda como nota» —mentira— y
        # el CLI no abría el prompt donde ese rename se escribe.
        free_text_answers=True,
    )


def rename_summary(renames: dict[str, str]) -> list[str]:
    """Los renames agrupados por base destino, para leerlos de un vistazo.

    43 líneas «X → PYDCNIGOB» no se revisan: se saltean. Agrupadas, la línea
    dice lo único que importa —cuántas librerías van a qué base— y nombra las
    primeras para reconocerlas.
    """
    por_destino: dict[str, list[str]] = {}
    for libref, destino in sorted(renames.items()):
        por_destino.setdefault(destino, []).append(libref)
    lineas = []
    for destino, libs in sorted(por_destino.items()):
        nombres = ", ".join(libs[:6])
        if len(libs) > 6:
            nombres += f" y {len(libs) - 6} más"
        cuenta = f"{len(libs)} librerías: " if len(libs) > 6 else ""
        lineas.append(f"{cuenta}{nombres} → {destino}")
    return lineas


def build_db_rename_confirm_card(renames: dict[str, str]) -> InterviewCard:
    """Lo que se entendió del rename, ANTES de escribirlo.

    El nombre de base viaja al plan, a los notebooks y a cada query: un rename
    mal leído —una frase interpretada de más, o un `todas -> la base X` donde
    la flecha agarró «la»— aparecía recién en la fase 6. Mostrarlo cuesta un
    Enter y es el último momento en que corregirlo es gratis.
    """
    return _card(
        "B4b:step3:confirm",
        "B4b-db-connections",
        "Confirmación del renombre de bases",
        questions=[
            Question(
                id="Q-B4b-6",
                text="Entendí esto. ¿Renombro así?",
                question_type=QuestionType.SINGLE_CHOICE,
                options=list(DB_RENAME_CONFIRM_OPTIONS),
                recommended_default=DB_RENAME_CONFIRM_OPTIONS[0],
                evidence=rename_summary(renames),
            )
        ],
    )


# ── B4c: conexiones externas (APIs HTTP) ────────────────────────────────────

def _http_evidence(state_dir: Path) -> dict:
    return load_json(Path(state_dir) / "http_evidence.json") or {}


def build_api_connection_cards(
    state_dir: Path, scope: set[str] | None = None
) -> list[InterviewCard]:
    """Una tarjeta por host HTTP detectado en el SAS (causa raíz, no por nodo).

    Sin hosts (o sin ``http_evidence.json``) no hay tarjetas: el UX lean jamás
    pregunta sin evidencia. Las URLs dinámicas (macro vars) no generan tarjeta —
    quedan declaradas en la evidencia, nunca se adivina el host.
    """
    hosts = [
        h
        for h in _http_evidence(state_dir).get("hosts", [])
        # Un host que solo aparece en flujos diferidos se decide en el lote que
        # los traduzca: el gate 4 lo exige con el mismo criterio.
        if scope is None or any(_en_scope(n, scope) for n in h.get("node_ids", []))
    ]
    cards: list[InterviewCard] = []
    for i, h in enumerate(hosts, start=1):
        host = str(h.get("host"))
        methods = ", ".join(h.get("methods", [])) or "?"
        node_ids = [str(n) for n in h.get("node_ids", [])]
        evidence = [
            f"http_evidence.json: {host} — método(s): {methods} "
            f"({', '.join(h.get('sources', [])) or 'http'})",
            f"nodos afectados: {', '.join(node_ids[:8]) or '—'}",
        ]
        evidence.extend(f"URL: {u}" for u in h.get("sample_urls", [])[:2])
        cards.append(
            _card(
                f"B4c:api:{host}",
                "B4c-api-connections",
                f"Conexión externa: {host}",
                questions=[
                    Question(
                        id=f"Q-B4c-{host}",
                        text=(
                            f"El SAS consulta {host} por HTTP. ¿Cómo migramos esa "
                            "conexión: replicar la llamada con requests (mismo host y "
                            "método), o usar una librería/SDK oficial? Si eliges SDK, "
                            "indica el nombre de import del paquete en la misma línea "
                            "(ej: «2 bcchapi» para la API BDE del Banco Central)."
                        ),
                        question_type=QuestionType.SINGLE_CHOICE,
                        options=list(API_MODE_OPTIONS),
                        recommended_default="Replicar la llamada HTTP con requests",
                        evidence=evidence,
                    )
                ],
                # Al re-presentar la tarjeta pidiendo el paquete, responder solo
                # «bcchapi» es la respuesta correcta: la elección SDK ya estaba
                # hecha y el texto libre la completa (ver `_ask_api_block`).
                free_text_answers=True,
                progress=CardProgress(index=i, total=len(hosts)),
            )
        )
    return cards


# ── B5: mejoras M-xxx ───────────────────────────────────────────────────────

def _improvements(state_dir: Path) -> list[dict]:
    doc = load_yaml(Path(state_dir) / "improvements_proposed.yaml") or {}
    return [i for i in doc.get("improvements", []) if isinstance(i, dict)]


def decided_improvements(state_dir: Path) -> dict[str, dict]:
    """Fichas M-xxx con decisión ya registrada, por id."""
    doc = load_yaml(Path(state_dir) / "approved_improvements.yaml") or {}
    return {
        str(i.get("id")): i
        for i in doc.get("improvements", [])
        if isinstance(i, dict) and i.get("id")
    }


def improvement_in_scope(item: dict, scope: set[str] | None) -> bool:
    """Una ficha sin nodos afectados es del proyecto: entra en cualquier lote."""
    nodes = [str(n) for n in item.get("affected_nodes", [])]
    return scope is None or not nodes or any(n in scope for n in nodes)


def pending_improvements(state_dir: Path, scope: set[str] | None = None) -> list[dict]:
    """Fichas que TOCA decidir ahora, en orden de id.

    Se saltean dos grupos: las que ya tienen decisión (un lote nuevo no
    re-pregunta lo resuelto) y las de flujos diferidos (las decide el lote que
    los traduzca — ``apply`` las deja ``postponed`` con motivo, no en silencio).
    Una postergación por diferimiento SÍ vuelve cuando su flujo entra al lote.
    """
    # Sin lotes se preguntan todas, como siempre: la entrevista es la única
    # fuente y un `approved_improvements.yaml` de una corrida anterior no puede
    # decidir por el usuario.
    ya = decided_improvements(state_dir) if batches.load(state_dir) is not None else {}
    pendientes: list[dict] = []
    for item in sorted(_improvements(state_dir), key=lambda i: str(i.get("id"))):
        en_lote = improvement_in_scope(item, scope)
        previa = ya.get(str(item.get("id")))
        if previa is not None and not (
            str(previa.get("postponed_reason") or "") == batches.DEFERRED_BATCH and en_lote
        ):
            continue
        if en_lote:
            pendientes.append(item)
    return pendientes


def _improvement_question(item: dict, *, detail: bool) -> Question:
    imp_id = str(item.get("id"))
    # El enunciado es solo la propuesta: el título de la ficha YA es la acción
    # que se aprueba o rechaza, y con eso a la vista "Aprobar (Recomendado)"
    # se lee solo. La descripción baja a la evidencia (`problema:`) — antes iba
    # en el enunciado Y en ``context``, y ese bloque │ es para código: no
    # pliega, así que un párrafo ahí salía duplicado y en una sola línea
    # kilométrica que tapaba justo lo que había que decidir.
    evidence = [
        f"problema: {item.get('description', '')}",
        f"impacto {item.get('impact', '?')} · esfuerzo {item.get('effort', '?')} · "
        f"riesgo {item.get('risk', '?')}",
        f"afecta {len(item.get('affected_nodes', []))} nodo(s)",
        f"justificación: {item.get('justification', '')}",
    ]
    if detail:
        evidence.append("nodos: " + (", ".join(item.get("affected_nodes", [])[:20]) or "—"))
        evidence.append(f"recomendación del análisis: {item.get('recommendation', '')}")
    rec = str(item.get("recommendation", "")).lower()
    recommended = "Aprobar" if rec.startswith(("approve", "aprobar")) else "Rechazar"
    return Question(
        id=f"Q-{imp_id}",
        text=f"Propuesta: {item.get('title', imp_id)}. ¿Qué decides?",
        question_type=QuestionType.APPROVAL,
        options=list(IMPROVEMENT_DETAIL_OPTIONS if detail else IMPROVEMENT_OPTIONS),
        recommended_default=recommended,
        evidence=evidence,
    )


def build_prefix_policy_card(cards: list[InterviewCard]) -> InterviewCard | None:
    """Política sobre los prefijos sin confirmar: N tarjetas → 1 si son todos
    lo mismo. «Revisar de a uno» es el default — clasificar en bloque es
    opt-in, y el caso real (prefijos que son todos hojas de un mismo Excel)
    existe y costaba una tarjeta por prefijo."""
    if len(cards) < 4:
        return None
    prefijos = [c.card_id.split("B4b:resolve:", 1)[1] for c in cards]
    return _card(
        "B4b:policy",
        "B4b-db-connections",
        "Prefijos sin confirmar — política",
        questions=[
            Question(
                id="Q-B4b-RP",
                text=(
                    f"Quedan {len(cards)} prefijo(s) sin confirmar "
                    f"({', '.join(prefijos[:8])}{'…' if len(prefijos) > 8 else ''}). "
                    "¿Son todos lo mismo, o los revisamos de a uno?"
                ),
                question_type=QuestionType.SINGLE_CHOICE,
                options=list(PREFIX_POLICY_OPTIONS),
                recommended_default=PREFIX_POLICY_OPTIONS[0],
                evidence=[c.title for c in cards][:12],
            )
        ],
    )


def build_improvement_policy_card(
    state_dir: Path, scope: set[str] | None = None
) -> InterviewCard | None:
    """Política sobre las fichas M-xxx: aprobar en bloque las de riesgo bajo.

    En una migración real eran ~20 interrupts seguidos con el mismo gesto.
    Las de riesgo medio/alto SIEMPRE se revisan de a una; el bloque solo
    cubre las bajas, y «revisar todas» sigue siendo el default recomendado.
    """
    items = pending_improvements(state_dir, scope)
    bajas = [i for i in items if str(i.get("risk", "")).lower() == "low"]
    if len(bajas) < 2 or len(items) < 3:
        return None
    return _card(
        "B5:policy",
        "B5-improvements",
        "Mejoras propuestas — política",
        questions=[
            Question(
                id="Q-B5-POL",
                text=(
                    f"El análisis propone {len(items)} mejora(s); {len(bajas)} "
                    "son de riesgo bajo. ¿Las aprobamos en bloque y revisamos "
                    "solo el resto, o vemos todas de a una?"
                ),
                question_type=QuestionType.SINGLE_CHOICE,
                options=list(IMPROVEMENT_POLICY_OPTIONS),
                recommended_default=IMPROVEMENT_POLICY_OPTIONS[1],
                evidence=[
                    f"{i.get('id')}: {i.get('title', '')} "
                    f"(riesgo {i.get('risk')}, impacto {i.get('impact')})"
                    for i in bajas
                ][:12],
            )
        ],
    )


def build_improvement_cards(
    state_dir: Path, scope: set[str] | None = None
) -> list[InterviewCard]:
    """Una tarjeta por ficha M-xxx, en orden de id. `postponed` no es opción:
    solo se registra si el usuario lo pide en texto libre."""
    items = pending_improvements(state_dir, scope)
    cards = []
    for i, item in enumerate(items, start=1):
        imp_id = str(item.get("id"))
        cards.append(
            _card(
                f"B5:{imp_id}",
                "B5-improvements",
                f"Mejora {imp_id}: {item.get('title', '')}",
                questions=[_improvement_question(item, detail=False)],
                # Acá el texto libre SÍ decide: postergar y contrapropuesta no
                # son opciones de la lista, se escriben (`decide_improvement`).
                free_text_answers=True,
                progress=CardProgress(index=i, total=len(items)),
            )
        )
    return cards


def build_improvement_detail_card(state_dir: Path, imp_id: str) -> InterviewCard | None:
    """Variante 'Explicar más': misma ficha con detalle ampliado, sin registrar
    decisión todavía."""
    item = next((i for i in _improvements(state_dir) if str(i.get("id")) == imp_id), None)
    if item is None:
        return None
    return _card(
        f"B5:{imp_id}:detalle",
        "B5-improvements",
        f"Mejora {imp_id} (detalle): {item.get('title', '')}",
        questions=[_improvement_question(item, detail=True)],
        free_text_answers=True,  # misma tarjeta, mismo camino de postergar
    )


# ── B5b: logging por celda ──────────────────────────────────────────────────

def build_cell_logging_card(state_dir: Path) -> InterviewCard:
    """B5b: logging liviano de resultados en los notebooks generados.

    Decisión global de generación (no depende de evidencia del .egp), por eso
    la tarjeta siempre se presenta. `translation.cell_logging` del config es
    solo la recomendación; la decisión que manda es la del usuario.
    """
    from sas_migrator.core.config import load_project_config

    cfg = load_project_config(Path(state_dir).parent)
    recommended = CELL_LOGGING_OPTIONS[0] if cfg.translation.cell_logging else CELL_LOGGING_OPTIONS[1]
    return _card(
        "B5b-cell-logging",
        "B5b-cell-logging",
        "Logging de resultados en los notebooks",
        questions=[
            Question(
                id="Q-B5b-1",
                text=(
                    "¿Agregamos una línea de log al final de las celdas con resultados "
                    "importantes? Imprime filas/shape en pantalla y lo persiste en "
                    "output/log/<notebook>.log, con marca de cada corrida."
                ),
                question_type=QuestionType.APPROVAL,
                options=list(CELL_LOGGING_OPTIONS),
                recommended_default=recommended,
                evidence=[
                    "project_config.yaml: translation.cell_logging = "
                    + str(cfg.translation.cell_logging).lower()
                ],
            )
        ],
    )


# ── B6: cierre ──────────────────────────────────────────────────────────────

def build_closure_card(state_dir: Path, counts: dict) -> InterviewCard:
    """Q6.1 con conteos calculados desde las decisiones de los bloques previos.
    Q6.2 del protocolo v1 se eliminó: la revisión del plan es el interrupt de
    aprobación de la Fase 5 (una decisión a la vez).

    Con lote, el resumen abre por lo que sale de ESTA corrida. "Migraremos 150
    nodos" es cierto del proyecto y falso de la corrida, y puesto solo —encima
    de un lote de 31— se lee como que la elección del lote no tuvo efecto.
    """
    lote = counts.get("batch")
    proyecto = (
        f"migraremos {counts.get('migrate', 0)} nodo(s), "
        f"excluiremos {counts.get('excluded', 0)}"
    )
    resumen = (
        f"Resumen: {proyecto}"
        if lote is None
        else f"Resumen: este lote traduce {lote} nodo(s); en todo el proyecto {proyecto}"
    )
    return _card(
        "B6-closure",
        "B6-closure",
        "Cierre de la entrevista",
        questions=[
            Question(
                id="Q-B6-1",
                text=(
                    f"{resumen}, aplicaremos "
                    f"{counts.get('improvements', 0)} mejora(s) y quedan "
                    f"{counts.get('assumptions', 0)} supuesto(s) visibles. "
                    "¿Procedemos con el plan de traducción?"
                ),
                question_type=QuestionType.APPROVAL,
                options=list(CLOSURE_OPTIONS),
                recommended_default="Sí, proceder al plan de traducción",
            )
        ],
    )
