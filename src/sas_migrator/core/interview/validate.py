"""Validación semántica de respuestas a una tarjeta.

Pydantic valida la FORMA (``CardAnswers.model_validate``); aquí se valida el
CONTENIDO contra la tarjeta: ids conocidos, opciones reales, requeridas
cubiertas. Una respuesta inválida nunca es un crash: el nodo re-presenta la
tarjeta con ``validation_error`` poblado.

Determinista por diseño (sin reloj ni red): el replay de un nodo interrumpido
revalida lo mismo y converge al mismo resultado.
"""

from __future__ import annotations

from sas_migrator.core.models.interview import (
    CardAnswers,
    InterviewCard,
    Question,
    QuestionType,
)

# Valores aceptados para yes_no sin options explícitas.
_YES_NO = {"sí", "si", "no", "no sé", "no se"}

# La selección "todos" es el atajo canónico de multi_choice.
MULTI_ALL = "todos"


class AnswerError(ValueError):
    """Respuesta bien formada pero semánticamente inválida para la tarjeta.

    ``question_id`` señala LA pregunta que falló, cuando falló una sola. Es lo
    que permite al cliente re-preguntar solo esa y conservar el resto de la
    tarjeta ya validado. Queda vacío a propósito en los errores de tarjeta
    (id equivocado, texto libre no admitido, VARIAS requeridas sin contestar):
    ahí no hay una respuesta puntual que corregir.
    """

    def __init__(self, message: str, *, question_id: str = "") -> None:
        super().__init__(message)
        self.question_id = question_id


def _check_choice(q: Question, value: str) -> None:
    if q.question_type == QuestionType.MULTI_CHOICE:
        if value.strip().lower() == MULTI_ALL:
            return
        parts = [p.strip() for p in value.split(";") if p.strip()]
        if not parts:
            raise AnswerError(f"{q.id}: selección vacía", question_id=q.id)
        for part in parts:
            if part not in q.options:
                raise AnswerError(
                    f"{q.id}: '{part}' no es una opción válida — la selección es "
                    f"'{MULTI_ALL}' o una lista de opciones separadas por ';'",
                    question_id=q.id,
                )
        return
    if q.question_type in (QuestionType.SINGLE_CHOICE, QuestionType.APPROVAL):
        if q.options and value not in q.options:
            raise AnswerError(
                f"{q.id}: '{value}' no es una opción válida de {q.options}", question_id=q.id
            )
        return
    if q.question_type == QuestionType.YES_NO:
        allowed = set(q.options) if q.options else _YES_NO
        if value.lower() not in {a.lower() for a in allowed}:
            raise AnswerError(
                f"{q.id}: '{value}' no es una respuesta sí/no válida", question_id=q.id
            )


def validate_answers(card: InterviewCard, ans: CardAnswers) -> None:
    """Lanza ``AnswerError`` si las respuestas no satisfacen la tarjeta."""
    if ans.card_id != card.card_id:
        raise AnswerError(
            f"respuestas para '{ans.card_id}' pero la tarjeta activa es '{card.card_id}'"
        )
    if ans.free_text and not card.allow_free_text:
        raise AnswerError(f"{card.card_id}: esta tarjeta no acepta texto libre")

    by_id = {q.id: q for q in card.questions}
    seen: set[str] = set()
    for a in ans.answers:
        q = by_id.get(a.question_id)
        if q is None:
            raise AnswerError(f"pregunta desconocida: {a.question_id}")
        if a.question_id in seen:
            raise AnswerError(
                f"respuesta duplicada: {a.question_id}", question_id=a.question_id
            )
        seen.add(a.question_id)
        if not str(a.value).strip():
            raise AnswerError(f"{a.question_id}: respuesta vacía", question_id=a.question_id)
        _check_choice(q, str(a.value))

    # Las requeridas deben estar respondidas. El texto libre solo las reemplaza
    # donde el `apply` de la tarjeta lo lee como decisión (``free_text_answers``);
    # en el resto es una nota, y aceptarlo como respuesta perdía la elección sin
    # decir nada — el usuario creía haber contestado.
    missing = [q.id for q in card.questions if q.required and q.id not in seen]
    if missing and not (card.free_text_answers and ans.free_text.strip()):
        # Una sola requerida faltante SÍ tiene culpable: el cliente re-pregunta
        # esa y conserva el resto de la tarjeta (ver ``retained_answers``).
        culpable = missing[0] if len(missing) == 1 else ""
        if ans.free_text.strip():
            raise AnswerError(
                f"falta elegir una opción en: {', '.join(missing)} — el texto "
                f"libre («{ans.free_text.strip()[:60]}») se registra como nota, "
                "pero no cuenta como respuesta en esta tarjeta",
                question_id=culpable,
            )
        raise AnswerError(
            f"faltan respuestas requeridas: {', '.join(missing)}", question_id=culpable
        )
