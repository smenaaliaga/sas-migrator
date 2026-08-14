"""Render lean de tarjetas de entrevista para terminal — funciones puras.

El estilo lean vive aquí y solo aquí (y en los builders): sin recaps, opciones
numeradas con "(Recomendado)", evidencia como líneas cortas, el default por
Enter. Testeado por snapshot para proteger el formato por regresión.
"""

from __future__ import annotations

import re
import textwrap
from typing import Any

from sas_migrator.core.models.state import PHASE_LABELS

CardDict = dict[str, Any]

# El id de EG dentro de un question id (Q-B2-4-CodeTask-vRkhqURhrfdncIIr) es
# ruido puro en el prompt: el enunciado está justo arriba y el id completo
# sigue viajando en el payload (answers-file, status --json).
_NODE_ID_SUFFIX = re.compile(
    r"-(?:CodeTask|Query|ImportTask|ProcessFlowContainer|PFD)-\S+$"
)


def short_question_label(question_id: str) -> str:
    """Etiqueta corta para el prompt de respuesta (D8): sin el id de EG."""
    return _NODE_ID_SUFFIX.sub("", question_id)


# Prometía texto libre en TODA pregunta, y en las de lista numerada es mentira:
# ahí el texto suelto se rechaza (en multi_choice) o se guarda como comentario
# dejando la pregunta sin responder. Decir dónde vale cada cosa es la diferencia
# entre una contrapropuesta y una respuesta perdida.
FREE_TEXT_HINT = "  (texto libre vale como contrapropuesta; en las listas, elegí por número)"
# El mismo aviso en la tarjeta donde el texto libre NO decide nada. La versión
# de arriba invitaba a escribir «es una bd» donde había que elegir una opción, y
# la elección se perdía: ahora el aviso dice que la nota no reemplaza la lista.
FREE_TEXT_NOTE_HINT = (
    "  (elegí por número; el texto libre queda como nota y no reemplaza la elección)"
)
# Y el aviso de la tarjeta sin una sola lista: ahí "elegí por número" nombra
# algo que no está en pantalla, y lo que se escribe es la respuesta entera
# (B4 pide el valor de cada macro var, no una opción).
FREE_TEXT_ONLY_HINT = "  (lo que escribas es la respuesta; Enter toma el default)"


def free_text_hint(card: CardDict) -> str:
    """Qué promete la tarjeta sobre el texto libre — nota o respuesta."""
    if not any(q.get("options") for q in card.get("questions", [])):
        return FREE_TEXT_ONLY_HINT
    return FREE_TEXT_HINT if card.get("free_text_answers") else FREE_TEXT_NOTE_HINT

# Ancho de la regla y de los enunciados. Un enunciado de 200 caracteres en una
# sola línea es ilegible en cualquier terminal: se pliega, no se trunca.
WIDTH = 78
# El cuerpo de una pregunta (SQL, evidencia, opciones) cuelga a la derecha del
# enunciado; el prompt vuelve al margen para que la línea que se escribe no se
# confunda con lo que se está leyendo.
BODY = "      "


# Nombres de fase para el tablero de `status`: la fuente única es
# core.models.state.PHASE_LABELS (al lado del enum Phase). Antes había dos
# copias — una acá y el enum allá — y agregar una fase podía dejarlas en
# desacuerdo sin que nada fallara.
PHASE_NAMES: dict[int, str] = {int(p): label for p, label in PHASE_LABELS.items()}


def render_phases(current: int, completed: list[int]) -> str:
    """Las fases con su estado: ✅ pasada, ▶ acá, · pendiente.

    Un `Fase actual: 4` suelto no dice si 0-3 pasaron ni cuánto falta. La lista
    completa cuesta diez líneas y responde las dos preguntas de una.
    """
    done = set(completed)
    lines = []
    for phase, name in PHASE_NAMES.items():
        # Los marcadores se alinean por ANCHO de columna, no por cantidad de
        # caracteres: el emoji ocupa dos y las flechas una.
        if phase == current:
            marker, suffix = " ▶", "   ← acá"
        elif phase in done:
            marker, suffix = "✅", ""
        else:
            marker, suffix = " ·", ""
        lines.append(f"  {marker} {phase}  {name}{suffix}")
    return "\n".join(lines)


def _wrap(text: str, initial: str, subsequent: str) -> list[str]:
    """Pliega respetando los saltos de línea que el texto ya traía."""
    out: list[str] = []
    for i, para in enumerate(text.splitlines() or [""]):
        first = initial if i == 0 else subsequent
        if not para.strip():
            continue
        out.extend(
            textwrap.wrap(
                para,
                width=WIDTH,
                initial_indent=first,
                subsequent_indent=subsequent,
                break_long_words=False,
                break_on_hyphens=False,
            )
            or [first.rstrip()]
        )
    return out


def _rule(title: str, tag: str) -> str:
    """Regla de título con el progreso anclado a la derecha."""
    left = f"── {title} "
    right = f" {tag} ──" if tag else "──"
    return left + "─" * max(2, WIDTH - len(left) - len(right)) + right


def render_card_header(card: CardDict) -> str:
    """Encabezado de la tarjeta: error de validación, transición y título."""
    lines: list[str] = []
    if card.get("validation_error"):
        lines.append(f"⚠ Respuesta no válida: {card['validation_error']}")
        lines.append("")
    progress = card.get("progress") or {}
    tag = f"[{progress['index']}/{progress['total']}]" if progress.get("total") else ""
    lines.append(_rule(card.get("title", ""), tag))
    if card.get("transition"):
        lines.extend(_wrap(card["transition"], "  ", "  "))
    return "\n".join(lines)


def render_question(
    question: CardDict, number: int | None = None, total: int | None = None
) -> str:
    """Una pregunta: enunciado, código, evidencia, opciones y el default.

    ``number``/``total`` numeran la pregunta dentro de una tarjeta que agrupa
    varias (las consultas de inspección): sin la posición a la vista, siete
    preguntas seguidas se leen como una sola pared de texto.
    """
    prefix = f"{number}/{total} · " if number and total and total > 1 else ""
    lines = _wrap(question["text"], "  " + prefix, "  " + " " * len(prefix))
    for code_line in (question.get("context") or "").splitlines():
        lines.append(f"{BODY}│ {code_line}".rstrip())
    for ev in question.get("evidence", []):
        lines.extend(_wrap(ev, f"{BODY}· ", f"{BODY}  "))
    options = question.get("options", [])
    recommended = question.get("recommended_default")
    for i, opt in enumerate(options, start=1):
        marker = "  (Recomendado)" if opt == recommended else ""
        lines.append(f"{BODY}{i}. {opt}{marker}")
    tail: list[str] = []
    if question.get("question_type") == "multi_choice" and len(options) > 1:
        # La lista numerada no dice cómo se eligen VARIAS, y con 16 opciones
        # tipear las etiquetas enteras no es una alternativa real.
        tail.append("varios con ';' — ej: «2; 5»")
    if recommended and recommended not in options:
        tail.append(f"Enter = {recommended}")
    elif recommended:
        tail.append(f"Enter = opción recomendada: {recommended}")
    if tail:
        lines.append(f"{BODY}[{' · '.join(tail)}]")
    return "\n".join(lines)


def render_card(card: CardDict) -> str:
    """Texto de una tarjeta completa para la terminal."""
    lines = [render_card_header(card)]
    questions = card.get("questions", [])
    for i, q in enumerate(questions, start=1):
        lines.append("")
        lines.append(render_question(q, i, len(questions)))
    if card.get("allow_free_text"):
        lines.append("")
        lines.append(free_text_hint(card))
    return "\n".join(lines)


def _multi_selection(text: str, options: list[str]) -> str:
    """Selección múltiple por número: ``"2; 5"`` → las etiquetas 2 y 5.

    La lista viene numerada, pero hasta acá el número solo servía para elegir
    UNA: en multi_choice había que tipear las etiquetas completas. Elegir 3 de
    16 flujos significaba escribir tres veces
    ``Salida CNF trim (19 nodos) · ProcessFlowContainer-4VjfvpnLoacGRwMe``.

    Se traduce todo o nada: si una parte no resuelve, vuelve el texto crudo y
    el validador dice cuál sobra. Traducir a medias armaría una selección que
    el usuario no escribió — y acá una selección de más es un flujo traducido
    de más, no un error de tipeo.
    """
    parts = [p.strip() for p in text.split(";") if p.strip()]
    if not parts:
        return text
    elegidas: list[str] = []
    for part in parts:
        if part.isdigit() and 1 <= int(part) <= len(options):
            elegidas.append(options[int(part) - 1])
            continue
        exacta = next((o for o in options if o.lower() == part.lower()), None)
        if exacta is None:
            return text  # "todos", o algo que no es una opción: lo valida el grafo
        elegidas.append(exacta)
    return "; ".join(elegidas)


def parse_answer(question: CardDict, raw: str) -> str | None:
    """Interpreta la entrada del usuario para UNA pregunta.

    Devuelve el valor de respuesta, o None si el texto no corresponde a una
    opción (el caller lo trata como texto libre).
    """
    text = raw.strip()
    options = question.get("options", [])
    if not text:
        return question.get("recommended_default") or None
    if options:
        if question.get("question_type") == "multi_choice":
            return _multi_selection(text, options)
        if text.isdigit() and 1 <= int(text) <= len(options):
            return options[int(text) - 1]
        for opt in options:
            if opt.lower() == text.lower():
                return opt
        return None
    return text


def parse_answer_and_note(question: CardDict, raw: str) -> tuple[str | None, str]:
    """Como ``parse_answer``, pero admite opción y texto libre en una línea:
    "2 bcchapi" = opción 2 con nota "bcchapi". Sin esto, una tarjeta de una
    sola pregunta no tiene cómo llevar ambas cosas (el prompt es uno solo).

    Solo aplica a opción única con número: en multi_choice el resto de la
    línea es parte de la selección, y un label con espacios no es una nota.
    """
    text = raw.strip()
    options = question.get("options", [])
    if options and question.get("question_type") != "multi_choice":
        head, _, rest = text.partition(" ")
        if rest.strip() and head.isdigit() and 1 <= int(head) <= len(options):
            return options[int(head) - 1], rest.strip()
    return parse_answer(question, raw), ""


def retained_answers(card: CardDict, previous: CardDict | None) -> list[CardDict]:
    """Respuestas del intento anterior que siguen valiendo tras un rechazo.

    Una tarjeta rechazada vuelve entera (mismo ``card_id``, mismas preguntas),
    y re-preguntarla entera castiga un typo en la pregunta 2 con retipear la 1
    y la 3 — que en ``B2-scope:flows`` son dos listas de 16 opciones.

    Solo se conserva cuando la tarjeta señala UNA culpable
    (``invalid_question_id``): lo demás ya pasó ``validate_answers``. Sin
    culpable el error puede ser de la combinación (varias requeridas sin
    contestar, texto libre no admitido) y conservar respuestas ocultaría
    justamente lo que hay que revisar.
    """
    culpable = str(card.get("invalid_question_id") or "")
    if not previous or not culpable:
        return []
    if previous.get("card_id") != card.get("card_id"):
        return []
    conocidas = {q["id"] for q in card.get("questions", [])}
    if culpable not in conocidas:
        # La culpable no está en la tarjeta: no hay nada que re-preguntar y
        # conservar el resto dejaría el reintento sin preguntas — mismo payload
        # rechazado, otra vez, para siempre.
        return []
    return [
        {"question_id": a["question_id"], "value": a["value"]}
        for a in previous.get("answers", [])
        if a.get("question_id") in conocidas and a.get("question_id") != culpable
    ]


def default_card_answers(card: CardDict) -> CardDict:
    """Respuestas por el camino recomendado (guion 'default: recommended')."""
    answers = []
    for q in card.get("questions", []):
        if q.get("question_type") == "multi_choice":
            value = "todos"
        elif q.get("options"):
            value = q.get("recommended_default") or q["options"][0]
        else:
            value = q.get("recommended_default") or "sin respuesta"
        answers.append({"question_id": q["id"], "value": value})
    return {"card_id": card["card_id"], "answers": answers, "free_text": ""}


def answers_from_script(card: CardDict, script: CardDict) -> CardDict:
    """Respuestas desde un guion YAML (``--answers-file``).

    Formato del guion::

        default: recommended        # tarjetas no listadas → camino recomendado
        answers:
          B1-initial:
            Q-001: "Flujo de ventas mensuales"
            Q-003: "no"
            free_text: "comentario opcional"

    Sin ``default: recommended``, una tarjeta no listada es un error explícito.
    """
    spec = (script.get("answers") or {}).get(card["card_id"])
    if spec is None:
        if str(script.get("default", "")).lower() == "recommended":
            return default_card_answers(card)
        raise KeyError(
            f"la tarjeta '{card['card_id']}' no está en el guion y no hay "
            "'default: recommended'"
        )
    free_text = str(spec.get("free_text", ""))
    answers = [
        {"question_id": qid, "value": str(value)}
        for qid, value in spec.items()
        if qid != "free_text"
    ]
    # Preguntas no cubiertas por el guion → default recomendado si existe.
    covered = {a["question_id"] for a in answers}
    for q in card.get("questions", []):
        if q["id"] not in covered and q.get("recommended_default"):
            answers.append({"question_id": q["id"], "value": q["recommended_default"]})
    return {"card_id": card["card_id"], "answers": answers, "free_text": free_text}
