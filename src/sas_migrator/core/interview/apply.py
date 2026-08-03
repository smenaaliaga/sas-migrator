"""Escritores deterministas de decisiones de entrevista.

Los YAML de decisión los escribe SIEMPRE código (temp+rename), nunca un LLM ni
texto libre del usuario directamente. Se construyen instanciando los modelos
Pydantic del core: válidos contra schema por construcción. Los gates 1 y 4
reales son el contrato de salida (los tests lo verifican con ``check_gate``).
"""

from __future__ import annotations

import re
from pathlib import Path

from sas_migrator.core import batches, macro_params
from sas_migrator.core.interview import post_analysis
from sas_migrator.core.interview._io import (
    atomic_write_json,
    atomic_write_yaml,
    load_json,
    load_yaml,
)
from sas_migrator.core.models.analysis import PlacementDecisions, PlacementResolution
from sas_migrator.core.models.data import (
    ApiConnection,
    ApiConnectionMode,
    ApiConnections,
    ConnectionRole,
    DatabaseConnection,
    DatabaseConnections,
)
from sas_migrator.core.models.interview import (
    Answer,
    CardAnswers,
    InterviewCard,
    InterviewQA,
    QuestionBlock,
)
from sas_migrator.core.utils.node_io import dump_node, load_node

Collected = list[tuple[InterviewCard, CardAnswers]]

_POSTPONE = re.compile(r"\bposterg|\bpostpone", re.IGNORECASE)
_RENAME = re.compile(r"([A-Za-z_][\w]*)\s*(?:→|->)\s*([A-Za-z_][\w]*)")

_ROLE_BY_ANSWER = {
    "Solo lectura (fuente)": ConnectionRole.SOURCE,
    "Solo escritura (destino)": ConnectionRole.TARGET,
    "Lectura y escritura": ConnectionRole.BOTH,
}


def _model_dump(model) -> dict:
    import json as _json

    return _json.loads(model.model_dump_json())


def _value_of(ans: CardAnswers, question_id: str) -> str:
    for a in ans.answers:
        if a.question_id == question_id:
            return str(a.value)
    return ""


def _interview_yaml(interview_type: str, phase: int, collected: Collected) -> dict:
    """Reconstruye una InterviewQA desde las tarjetas + respuestas."""
    blocks: dict[str, QuestionBlock] = {}
    for card, ans in collected:
        block = blocks.get(card.block_id)
        if block is None:
            block = QuestionBlock(block_id=card.block_id, title=card.title)
            blocks[card.block_id] = block
        block.questions.extend(card.questions)
        block.answers.extend(ans.answers)
        if ans.free_text.strip():
            block.answers.append(
                Answer(question_id=f"{card.card_id}#texto-libre", value=ans.free_text.strip())
            )
    qa = InterviewQA(
        interview_type=interview_type, phase=phase, blocks=list(blocks.values())
    )
    return _model_dump(qa)


# ── Fase 1 ──────────────────────────────────────────────────────────────────

def apply_initial(state_dir: Path, collected: Collected) -> None:
    state_dir = Path(state_dir)
    atomic_write_yaml(
        state_dir / "initial_interview.yaml", _interview_yaml("initial", 1, collected)
    )


# ── Fase 4 ──────────────────────────────────────────────────────────────────

def decide_improvement(option: str, free_text: str) -> tuple[str, str]:
    """Decisión final de una ficha M-xxx.

    Regla léxica documentada: ``postponed`` SOLO existe si el usuario lo pidió
    en texto libre; jamás es una opción de la tarjeta.
    """
    text = free_text.strip()
    if option == "Aprobar":
        return "approved", text
    if option == "Rechazar":
        return "rejected", text
    if not option and text and _POSTPONE.search(text):
        return "postponed", text
    raise ValueError(
        f"ficha sin decisión resoluble (opción='{option}', texto='{text[:60]}') — "
        "una contrapropuesta debe re-presentarse como tarjeta modificada antes de aplicar"
    )


def parse_renames(free_text: str) -> dict[str, str]:
    """Renombres 'LIBREF → NUEVA_BASE' del paso 3 de B4b."""
    return {m.group(1).upper(): m.group(2).upper() for m in _RENAME.finditer(free_text)}


# Un valor termina en la coma, el punto y coma o el fin de línea siguiente: son
# los tres separadores que alguien escribe sin pensarlo al dictar varios pares.
_MACRO_PAIR = re.compile(r"([A-Za-z_]\w*)\s*=\s*([^,;\n]+)")
_ENTERO = re.compile(r"-?\d+")
_DECIMAL = re.compile(r"-?\d+\.\d+")


def _typed_macro_value(text: str):
    """`2024` → int, `1.5` → float, el resto → str.

    Sin esto todo valor viajaría como string y un ``df[df.Year == '2024']``
    no coincide con una columna numérica — el notebook corre y filtra a cero.
    Los ceros a la izquierda se quedan en str a propósito: ``Mes=01`` es un
    literal de dos dígitos, y convertirlo a 1 le cambia el significado.
    """
    value = text.strip().strip("\"'").strip()
    if _ENTERO.fullmatch(value) and not value.lstrip("-").startswith("0"):
        return int(value)
    if _DECIMAL.fullmatch(value):
        return float(value)
    return value


def parse_macro_values(text: str) -> dict:
    """Pares `Year=2024, Trim=4` dictados en B4, con el tipo puesto.

    Un valor con coma adentro no es expresable acá (la coma separa pares): es
    el precio de que dictar dos valores sea una sola línea, y el caso real
    —períodos, años, nombres— no lo necesita.
    """
    return {
        m.group(1): _typed_macro_value(m.group(2)) for m in _MACRO_PAIR.finditer(text or "")
    }


def _macro_values_answered(collected: Collected) -> dict:
    """Valores dictados en la tarjeta B4, mirando respuesta Y texto libre.

    La pregunta es de texto libre, así que el valor llega como respuesta; pero
    el usuario que escribe los pares junto a una nota los deja en el texto
    libre de la tarjeta, y perderlos ahí sería exactamente el silencio que esta
    tarjeta tenía antes.
    """
    valores: dict = {}
    for card, ans in collected:
        if card.card_id != "B4-macro-params":
            continue
        for texto in (_value_of(ans, "Q-B4-1P"), ans.free_text):
            valores.update(parse_macro_values(texto))
    return valores


def _write_macro_params(state_dir: Path, collected: Collected) -> dict:
    """B4 → state/macro_params.yaml (solo si el usuario dictó algún valor).

    Escribir el archivo vacío diría "no hay nada que declarar" donde lo que
    hubo fue un Enter; el planner y el ``doctor`` tienen que seguir viendo esas
    variables como pendientes.

    Lo dictado en lotes anteriores se conserva: el lote 2 solo pregunta por las
    macro vars de SUS flujos, así que reescribir el archivo de cero borraría el
    valor de ``&Year`` que el lote 1 ya tenía — y los notebooks entregados
    quedarían pidiendo un parámetro que el usuario ya había dado.
    """
    valores = {
        **macro_params.interview_values(state_dir),
        **{
            k: v
            for k, v in _macro_values_answered(collected).items()
            # Una credencial dictada acá no se guarda: este archivo se commitea
            # y su destino es os.environ (misma regla que planner y ensamblador).
            if not macro_params.is_credential_macro(k)
        },
    }
    if valores:
        atomic_write_yaml(
            state_dir / macro_params.DECLARED_FILE,
            {"macro_params": {k: valores[k] for k in sorted(valores)}},
        )
    return valores


def _scope_decisions(
    state_dir: Path, collected: Collected, scope: set[str] | None = None
) -> tuple[set[str], dict[str, str]]:
    """(nodos ignorados, translation_notes por nodo) desde las tarjetas B2."""
    ignored: set[str] = set()
    notes: dict[str, str] = {}

    for card, ans in collected:
        if card.card_id == "B2-scope:flows":
            # Elegir flujos ya NO excluye: lo no elegido va al lote siguiente
            # (Q-B2-1L → _batch_flows). Acá solo quedan exclusiones de NODO,
            # que son las que el usuario declara una por una.
            if _value_of(ans, "Q-B2-2") == "Excluirlos":
                ignored.update(post_analysis._orphan_nodes(state_dir))
        elif card.card_id == "B2-scope:queries":
            # Política sobre TODAS las consultas de inspección. "Revisar una
            # por una" no decide nada acá: deciden las tarjetas B2-scope:query.
            if _value_of(ans, "Q-B2-4Q") == "Excluir todas":
                # "Todas" son las que se le mostraron: las del lote. Las de un
                # flujo diferido no las decidió — se le preguntan cuando entre.
                ignored.update(n["id"] for n in post_analysis.preview_queries(state_dir, scope))
        elif card.card_id.startswith("B2-scope:query:"):
            nid = card.card_id.removeprefix("B2-scope:query:")
            if _value_of(ans, f"Q-B2-4-{nid}") == "Descartar":
                ignored.add(nid)
            # Aceptada no lleva translation_notes: la consulta TIENE código
            # (del log de EG), así que no hay nada que describir a mano.
        elif card.card_id.startswith(("B2-scope:native:", "B2-scope:codeless:")):
            # Nativas y nodos sin payload difieren en el texto y en el default,
            # no en qué significa cada respuesta: se aplican igual.
            # El node_id viaja en el id de la pregunta, no en el de la tarjeta.
            for question in card.questions:
                nid = question.id.removeprefix("Q-B2-4-")
                choice = _value_of(ans, question.id)
                if choice == "Excluir de la migración":
                    ignored.add(nid)
                elif choice == "Traducir a mano":
                    notes[nid] = (
                        ans.free_text.strip() or "(a traducir a mano; sin descripción)"
                    )
    return ignored, notes


def _batch_flows(state_dir: Path, collected: Collected) -> list[dict] | None:
    """Flujos elegidos para el lote actual (Q-B2-1L), o None si van todos.

    None ⇒ no se escribe ``translation_batches.yaml`` y el pipeline se comporta
    como siempre: sin lotes, todo el alcance se traduce de una.
    """
    for card, ans in collected:
        if card.card_id not in ("B2-scope:flows", "B2-scope:batch"):
            continue
        seleccion = (_value_of(ans, "Q-B2-1L") or "").strip()
        if not seleccion or seleccion.lower() == "todos":
            # En "B2-scope:batch" el usuario ya está trabajando por lotes:
            # "todos" significa "lo que queda entra en este lote", no "sin lotes".
            if card.card_id == "B2-scope:batch":
                return batches.pending_flows(state_dir)
            return None
        elegidas = {p.strip() for p in seleccion.split(";") if p.strip()}
        candidatos = (
            batches.pending_flows(state_dir)
            if card.card_id == "B2-scope:batch"
            else batches.migratable_flows(state_dir)
        )
        return [f for f in candidatos if post_analysis.flow_option(f) in elegidas]
    return None


def _apply_batch_decision(
    state_dir: Path, elegidos: list[dict] | None, ignored: set[str]
) -> None:
    if elegidos is None:
        return
    # Un flujo cuyos nodos quedaron todos excluidos (Q-B2-2/Q-B2-3, o nodos sin
    # código) no abre lote: no hay nada que traducir en él.
    con_trabajo = [
        f for f in elegidos if {str(n) for n in f.get("node_ids", [])} - ignored
    ]
    batches.open_next(
        state_dir,
        [str(f.get("pfd_id")) for f in con_trabajo],
        [str(f.get("pfd_label") or f.get("pfd_id")) for f in con_trabajo],
    )


def _improvement_decisions(collected: Collected) -> dict[str, tuple[str, str]]:
    decisions: dict[str, tuple[str, str]] = {}
    for card, ans in collected:
        if not card.card_id.startswith("B5:"):
            continue
        imp_id = card.card_id.split(":")[1]
        option = _value_of(ans, card.questions[0].id)
        if option == "Explicar más":
            continue  # la decisión llega en la tarjeta de detalle
        decisions[imp_id] = decide_improvement(option, ans.free_text)
    return decisions


def _db_decisions(
    state_dir: Path, collected: Collected
) -> tuple[bool, list[str], list[str], list[str]]:
    """(conectar a BD, prefijos BD, prefijos ruta/no-BD, prefijos Excel).

    Excel y ruta de archivos resuelven al mismo placement —ninguno es una BD—;
    se separan para que la razón del `placement_decisions.yaml` diga cuál fue,
    y para que el traductor sepa que esas tablas se leen con `pd.read_excel`.
    """
    connect = False
    confirmed: list[str] = []
    noise: list[str] = []
    excel: list[str] = []
    for card, ans in collected:
        if card.card_id == "B4b:step1":
            connect = _value_of(ans, "Q-B4b-1") == "Sí, conectar a la base de datos"
        elif card.card_id.startswith("B4b:resolve:"):
            prefix = card.card_id.split("B4b:resolve:", 1)[1]
            choice = _value_of(ans, card.questions[0].id)
            if choice == post_analysis.PREFIX_OPTIONS[0]:
                confirmed.append(prefix)
            elif choice == post_analysis.PREFIX_OPTIONS[1]:
                excel.append(prefix)
            elif choice == post_analysis.PREFIX_OPTIONS[2]:
                noise.append(prefix)
            # "No sé" → el nodo queda ambiguous y visible; no se adivina.
    return connect, sorted(confirmed), sorted(noise), sorted(excel)


def _apply_mapping_confirmations(state_dir: Path, collected: Collected) -> None:
    """B1M → file_mapping.json actualizado. Confirmar no escribía nada: la
    fase 5 (entradas por nodo, referencia de validación) seguía leyendo el
    matching crudo como si la tarjeta no hubiera existido."""
    for card, ans in collected:
        if card.card_id != "B1-mapping":
            continue
        path = state_dir / "file_mapping.json"
        doc = load_json(path) or {}
        mappings = [m for m in doc.get("mappings", []) if isinstance(m, dict)]
        if not mappings:
            return
        confirm_all = (
            _value_of(ans, "Q-B1M-1") == post_analysis.MAPPING_CONFIRM_OPTIONS[0]
        )
        # Confirmaciones puntuales: el usuario nombra el archivo en Q-B1M-2 o
        # en el texto libre de la tarjeta.
        texto = " ".join(
            t for t in (_value_of(ans, "Q-B1M-2"), ans.free_text) if t
        ).lower()
        for m in mappings:
            name = Path(str(m.get("file_path", ""))).name.lower()
            conf = float(m.get("confidence") or 0)
            if (confirm_all and conf >= 0.5) or (name and name in texto):
                m["needs_confirmation"] = False
                m["user_confirmed"] = True
        faltan = _value_of(ans, "Q-B1M-3").strip()
        if faltan and faltan.lower() not in ("no", "no.", "no sé", "no se"):
            # Queda en el artefacto, a la vista del plan y de la documentación.
            doc["user_reported_missing"] = faltan
        atomic_write_json(path, doc)
        return


def _write_preprocess_playbook(state_dir: Path, collected: Collected) -> None:
    """B3 → preprocess_playbook.yaml. El consumidor ya existía (el plan mapea
    steps a nodos vía file_mapping) pero el productor no: responder «Sí,
    automatizar en Python» no escribía nada y la tarjeta era decorativa."""
    for card, ans in collected:
        if card.card_id != "B3-preprocessing":
            continue
        auto = _value_of(ans, "Q-B3-1") == post_analysis.PREPROCESS_OPTIONS[0]
        manual_note = _value_of(ans, "Q-B3-3").strip()
        doc = load_json(state_dir / "profile_report.json")
        profiles = doc if isinstance(doc, list) else (doc or {}).get("profiles", [])
        steps = [
            {
                "id": f"PP-{i:03d}",
                "file_path": str(p.get("file_path", "")),
                "error": str(p.get("error", "")),
                "action": "auto" if auto else "manual",
            }
            for i, p in enumerate(
                (p for p in profiles if isinstance(p, dict) and p.get("error")),
                start=1,
            )
        ]
        playbook: dict = {"steps": steps}
        if manual_note and manual_note.lower() not in ("no", "no.", "ninguno"):
            playbook["manual_note"] = manual_note
        atomic_write_yaml(state_dir / "preprocess_playbook.yaml", playbook)
        return


def _cell_logging_decision(collected: Collected) -> bool:
    """B5b → ¿logging por celda en los notebooks? Tarjeta ausente = False."""
    for card, ans in collected:
        if card.card_id == "B5b-cell-logging":
            return _value_of(ans, "Q-B5b-1") == post_analysis.CELL_LOGGING_OPTIONS[0]
    return False


def _write_db_connections(
    state_dir: Path, collected: Collected, confirmed: list[str], *, assumed: bool = False
) -> None:
    ev = load_json(state_dir / "db_evidence.json") or {}
    role = ConnectionRole.SOURCE
    renames: dict[str, str] = {}
    server = ""
    port = 0
    for card, ans in collected:
        if card.card_id == "B4b:step2":
            role = _ROLE_BY_ANSWER.get(_value_of(ans, "Q-B4b-4"), ConnectionRole.SOURCE)
            # Q-B4b-2 «Especificar otra conexión»: el server (y port) vienen
            # del texto libre como `server=HOST, port=1433`. Elegir la opción
            # no hacía NADA y la conexión seguía siendo la default del
            # proyecto; la entrevista ahora re-pregunta si falta `server=`.
            if _value_of(ans, "Q-B4b-2") == post_analysis.DB_CONNECTION_OPTIONS[1]:
                pares = {
                    str(k).lower(): str(v)
                    for k, v in parse_macro_values(ans.free_text).items()
                }
                server = pares.get("server", "").strip()
                try:
                    port = int(pares.get("port", "") or 0)
                except ValueError:
                    port = 0
        elif card.card_id == "B4b:step3":
            renames = parse_renames(ans.free_text)

    tables_by_libref: dict[str, list[str]] = {}
    for lr in ev.get("librefs", []):
        if lr.get("source") == "libname_statement":
            tables_by_libref[str(lr.get("libref"))] = sorted(
                str(t.get("table")) for t in lr.get("tables", [])
            )
    for cause in post_analysis.unconfirmed_prefixes(state_dir):
        if cause["prefix"] in confirmed:
            tables_by_libref[str(cause["prefix"])] = sorted(map(str, cause["tables"]))

    extra = {}
    if server:
        extra["server"] = server
    if port:
        extra["port"] = port
    connections = [
        DatabaseConnection(
            alias=libref,
            database=renames.get(libref, libref),
            role=role,
            tables=tables,
            assumed=assumed,
            **extra,
        )
        for libref, tables in sorted(tables_by_libref.items())
    ]
    atomic_write_yaml(
        state_dir / "db_connections.yaml",
        _model_dump(DatabaseConnections(connections=connections)),
    )


def _local_reason(unknown: set[str], noise: list[str], excel: list[str]) -> str:
    """Por qué un nodo dejó de ser ambiguo, nombrando qué dijo el usuario."""
    partes = []
    if xs := sorted(unknown & set(excel)):
        partes.append("prefijos confirmados como archivo Excel: " + ", ".join(xs))
    if ns := sorted(unknown & set(noise)):
        partes.append("prefijos confirmados como ruta de archivos: " + ", ".join(ns))
    return "; ".join(partes)


def _write_placement_decisions(
    state_dir: Path, confirmed: list[str], noise: list[str], excel: list[str] | None = None
) -> int:
    """Re-clasifica los nodos ambiguos con los prefijos resueltos por B4b."""
    excel = excel or []
    # Excel y "ruta de archivos" son el mismo caso para el placement: no son
    # BD. La distinción sobrevive en la razón y en el YAML.
    local = sorted(set(noise) | set(excel))
    from sas_migrator.core.parser.placement import classify_placement, project_db_librefs
    from sas_migrator.core.parser.statements import parse_sas_code, resolve_db_engines

    index = load_json(state_dir / "nodes_index.json") or {}
    ambiguous = [n for n in index.get("nodes", []) if n.get("placement") == "ambiguous"]
    resolutions: list[PlacementResolution] = []

    if ambiguous and (confirmed or local):
        engines = resolve_db_engines(Path(state_dir).parent)
        parses = {}
        for n in ambiguous:
            node = load_node(state_dir / "nodes" / f"{n['id']}.json") or {}
            parses[n["id"]] = parse_sas_code(node.get("code") or "")
        db_libs = project_db_librefs(parses, engines) | set(confirmed)

        for nid in sorted(parses):
            parse = parses[nid]
            decision = classify_placement(parse, db_libs, engines)
            if decision.placement != "ambiguous":
                resolutions.append(
                    PlacementResolution(
                        node_id=nid,
                        placement=decision.placement,
                        reason=f"prefijos confirmados como BD: {', '.join(confirmed)}",
                    )
                )
                continue
            unknown = {
                r.libref
                for r in [*parse.inputs, *parse.outputs]
                if r.libref != "WORK" and r.libref not in db_libs
            }
            if unknown and unknown <= set(local):
                touches_db = any(
                    r.libref in db_libs for r in [*parse.inputs, *parse.outputs]
                )
                resolutions.append(
                    PlacementResolution(
                        node_id=nid,
                        placement="hybrid" if touches_db else "pandas",
                        reason=_local_reason(unknown, noise, excel),
                    )
                )
            # sino: sigue ambiguous ("No sé") — visible para la Etapa 4.

    doc = PlacementDecisions(
        decisions=resolutions,
        confirmed_prefixes=confirmed,
        noise_prefixes=noise,
        excel_prefixes=excel,
    )
    atomic_write_yaml(state_dir / "placement_decisions.yaml", _model_dump(doc))
    return len(resolutions)


_IMPORT_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def parse_sdk_package(free_text: str) -> str:
    """Primer token con forma de nombre de import en el texto libre; '' si no hay."""
    match = _IMPORT_NAME.search(free_text or "")
    return match.group(0) if match else ""


def _api_decisions(collected: Collected) -> list[tuple[str, str, str]]:
    """[(host, mode, package)] desde las tarjetas B4c, en orden de tarjeta."""
    decisions: list[tuple[str, str, str]] = []
    for card, ans in collected:
        if not card.card_id.startswith("B4c:api:"):
            continue
        host = card.card_id.split("B4c:api:", 1)[1]
        choice = _value_of(ans, card.questions[0].id)
        if choice == "Usar una librería/SDK oficial (indico el paquete en texto libre)":
            decisions.append((host, "sdk", parse_sdk_package(ans.free_text)))
        else:
            decisions.append((host, "http", ""))
    return decisions


def _write_api_connections(state_dir: Path, collected: Collected) -> None:
    """B4c → api_connections.yaml. mode=http también se registra: la auditoría
    y el prompt necesitan saber que la decisión fue replicar, no que faltó."""
    decisions = _api_decisions(collected)
    if not decisions:
        return
    ev = load_json(state_dir / "http_evidence.json") or {}
    nodes_by_host = {
        str(h.get("host")): [str(n) for n in h.get("node_ids", [])]
        for h in ev.get("hosts", [])
    }
    connections = [
        ApiConnection(
            host=host,
            mode=ApiConnectionMode(mode),
            package=package,
            node_ids=nodes_by_host.get(host, []),
        )
        for host, mode, package in sorted(decisions)
    ]
    atomic_write_yaml(
        state_dir / "api_connections.yaml",
        _model_dump(ApiConnections(connections=connections)),
    )


def summarize_counts(state_dir: Path, collected: Collected) -> dict:
    """Conteos para la tarjeta B6 — misma fuente que los artefactos finales.

    "Misma fuente" incluye el lote: se resuelve con el MISMO ``scope_lote`` que
    usa ``apply_post_analysis`` para escribir. Sin él, el resumen contaba
    exclusiones de consultas de flujos diferidos que el archivo final no iba a
    tener, y supuestos de prefijos que a este lote ni se le preguntaron —
    números que no cuadraban con nada.
    """
    state_dir = Path(state_dir)
    lote = _batch_flows(state_dir, collected)
    scope_lote = (
        None if lote is None else {str(n) for f in lote for n in f.get("node_ids", [])}
    )
    ignored, _ = _scope_decisions(state_dir, collected, scope_lote)
    improvements = _improvement_decisions(collected)
    approved = sum(1 for status, _ in improvements.values() if status == "approved")
    index = load_json(state_dir / "nodes_index.json") or {}
    total = len(index.get("nodes", []))
    _, confirmed, noise, excel = _db_decisions(state_dir, collected)
    # Supuesto = el usuario no dijo qué era. Cualquiera de las tres respuestas
    # lo resuelve; solo "No sé" deja el prefijo sin decidir.
    resueltos = {*confirmed, *noise, *excel}
    unresolved = [
        c["prefix"]
        for c in post_analysis.unconfirmed_prefixes(state_dir, scope_lote)
        if c["prefix"] not in resueltos
    ]
    # Un supuesto por macro var sin valor, no uno por "hay macro vars": el
    # cierre decía "1 supuesto visible" donde había 34 variables sin resolver, y
    # cada una es un `= None` distinto en la celda de parámetros. Se cuentan
    # contra lo que el usuario acaba de dictar, que todavía no está en disco.
    dictados = _macro_values_answered(collected)
    declarados = {
        **macro_params.declared_values(state_dir),
        **{k: v for k, v in dictados.items() if not macro_params.is_credential_macro(k)},
    }
    sin_valor = macro_params.pending_macro_vars(state_dir, scope_lote, declared=declarados)
    assumptions = len(unresolved) + len(sin_valor)
    return {
        "migrate": max(total - len(ignored), 0),
        "excluded": len(ignored),
        "improvements": approved,
        "assumptions": assumptions,
        # Lo que sale de ESTA corrida: los nodos del lote que no quedaron
        # excluidos. None sin lotes, donde el proyecto y la corrida coinciden.
        "batch": None if scope_lote is None else len(scope_lote - ignored),
    }


def apply_post_analysis(state_dir: Path, collected: Collected) -> dict:
    """Escribe TODOS los artefactos de decisión de la Fase 4.

    Se llama una sola vez, después del último interrupt del nodo (regla de
    re-ejecución: nada de escrituras de decisión a mitad de entrevista).
    """
    state_dir = Path(state_dir)

    # 1. La entrevista en sí (contrato del gate 4).
    atomic_write_yaml(
        state_dir / "post_analysis_interview.yaml",
        _interview_yaml("post_analysis", 4, collected),
    )

    # 2. Alcance → ignored_nodes.yaml + translation_notes.
    lote = _batch_flows(state_dir, collected)
    scope_lote = (
        None if lote is None else {str(n) for f in lote for n in f.get("node_ids", [])}
    )
    ignored, notes = _scope_decisions(state_dir, collected, scope_lote)
    if batches.load(state_dir) is not None:
        # Lote ≥2: las tarjetas de alcance ya no se presentan, así que
        # `collected` no las trae y reescribir el archivo de cero borraría las
        # exclusiones del lote anterior — el plan cambiaría y con él la
        # numeración NB-NN de los notebooks ya entregados.
        previos = load_yaml(state_dir / "ignored_nodes.yaml") or {}
        ignored |= {str(n) for n in (previos.get("ignored_nodes") or [])}
    atomic_write_yaml(state_dir / "ignored_nodes.yaml", {"ignored_nodes": sorted(ignored)})
    for nid, note in sorted(notes.items()):
        node_path = state_dir / "nodes" / f"{nid}.json"
        node = load_node(node_path)
        if node is not None:
            node["translation_notes"] = note
            dump_node(node_path, node)

    # 2b. Lote de traducción → translation_batches.yaml (solo si eligió algunos).
    _apply_batch_decision(state_dir, lote, ignored)

    # 3. Mejoras → approved_improvements.yaml (toda M-xxx con decisión).
    decisions = _improvement_decisions(collected)
    proposed = load_yaml(state_dir / "improvements_proposed.yaml") or {}
    # El lote acota qué fichas se preguntan; las demás no pueden quedar sin
    # registro (el gate 4 las exige todas decididas) ni fingirse decididas.
    scope = batches.in_scope_node_ids(state_dir)
    # Solo con lotes se arrastra lo decidido antes: sin ellos la entrevista es
    # la única fuente, y un archivo viejo no puede tapar una ficha sin decidir.
    previas = post_analysis.decided_improvements(state_dir) if scope is not None else {}
    decided = []
    for item in proposed.get("improvements", []):
        item = dict(item)
        imp_id = str(item.get("id"))
        if imp_id not in decisions:
            previa = previas.get(imp_id)
            if previa is not None and str(
                previa.get("postponed_reason") or ""
            ) != batches.DEFERRED_BATCH:
                decided.append(dict(previa))  # decidida en un lote anterior
                continue
            if not post_analysis.improvement_in_scope(item, scope):
                item["status"] = "postponed"
                item["postponed_reason"] = batches.DEFERRED_BATCH
                item["user_comment"] = (
                    "sus nodos están en flujos que este lote no traduce; se vuelve a "
                    "preguntar cuando entren"
                )
                decided.append(item)
                continue
            raise ValueError(f"la ficha {imp_id} quedó sin decisión — la entrevista no cerró")
        status, comment = decisions[imp_id]
        item["status"] = status
        item["user_comment"] = comment
        item["postponed_reason"] = ""
        decided.append(item)
    atomic_write_yaml(state_dir / "approved_improvements.yaml", {"improvements": decided})

    # 4. B4b → db_connections.yaml + placement_decisions.yaml.
    connect, confirmed, noise, excel = _db_decisions(state_dir, collected)
    # Si el usuario nombró librefs como base de datos, hay base de datos.
    # Aunque los prefijos ahora se preguntan ANTES que Q-B4b-1, «prefijos
    # confirmados como BD» + «no conectar» sigue siendo alcanzable (y
    # legítimo: traducir el SQL sin verificar conexión) — y así se perdieron
    # 55 nodos una vez: sin db_connections.yaml el ensamblador no define
    # `engine` y todo nodo que lo usa cae por undefined_name. Con prefijos
    # confirmados se escribe igual, marcado como supuesto.
    if connect or confirmed:
        _write_db_connections(state_dir, collected, confirmed, assumed=not connect)
    resolved = _write_placement_decisions(state_dir, confirmed, noise, excel)

    # 4b. B4 → macro_params.yaml (los valores que el usuario dictó).
    _write_macro_params(state_dir, collected)

    # 4c. B3 → preprocess_playbook.yaml (los pasos que el plan mapea a nodos).
    _write_preprocess_playbook(state_dir, collected)

    # 4d. B1M → file_mapping.json (confirmaciones y archivos que faltan).
    _apply_mapping_confirmations(state_dir, collected)

    # 5. B4c → api_connections.yaml (solo si hubo tarjetas de conexión externa).
    _write_api_connections(state_dir, collected)

    # 6. B5b → cell_logging.yaml (preferencia de generación; la lee la Fase 5).
    atomic_write_yaml(
        state_dir / "cell_logging.yaml",
        {"cell_logging": {"enabled": _cell_logging_decision(collected)}},
    )

    counts = summarize_counts(state_dir, collected)
    counts["placements_resolved"] = resolved
    return counts


# ── Fase 5 ──────────────────────────────────────────────────────────────────

def apply_plan_approval(state_dir: Path, ans: CardAnswers) -> bool:
    """Registra la decisión sobre el plan. Rechazo → user_approved=False y el
    gate 5 bloquea solo (exige user_approved == true)."""
    state_dir = Path(state_dir)
    plan_path = state_dir / "translation_plan.json"
    plan = load_json(plan_path) or {}
    approved = _value_of(ans, "Q-PLAN-1") == "Aprobar el plan"
    plan["user_approved"] = approved
    note = "plan aprobado por el usuario" if approved else "plan RECHAZADO por el usuario"
    if ans.free_text.strip():
        note += f" — {ans.free_text.strip()}"
    plan.setdefault("notes", []).append(note)
    atomic_write_json(plan_path, plan)
    return approved
