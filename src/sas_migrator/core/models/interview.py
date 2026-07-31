"""Interview models — questions, answers, blocks for structured interviews."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import Enum

from pydantic import BaseModel, Field


class QuestionType(str, Enum):
    FREE_TEXT = "free_text"
    SINGLE_CHOICE = "single_choice"
    MULTI_CHOICE = "multi_choice"
    YES_NO = "yes_no"
    APPROVAL = "approval"  # for improvement cards: approve / reject / postpone


class Question(BaseModel):
    """A single interview question."""

    id: str  # Q-001, Q-002, ...
    text: str
    question_type: QuestionType = QuestionType.FREE_TEXT
    required: bool = True
    options: list[str] = Field(default_factory=list)
    source_finding: str = ""  # reference to the finding that triggered this question
    context: str = ""  # additional context shown to the user
    # Payload de interrupt (Etapa 3): el default que el migrador recomienda
    # (debe ser una de options si las hay) y la evidencia que lo sustenta,
    # como líneas cortas con referencia a artefacto.
    recommended_default: str | None = None
    evidence: list[str] = Field(default_factory=list)


class Answer(BaseModel):
    """User's answer to a question."""

    question_id: str
    value: str
    answered_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class QuestionBlock(BaseModel):
    """A thematic group of questions within an interview."""

    block_id: str
    title: str
    description: str = ""
    questions: list[Question] = Field(default_factory=list)
    answers: list[Answer] = Field(default_factory=list)

    @property
    def required_answered(self) -> bool:
        required_ids = {q.id for q in self.questions if q.required}
        answered_ids = {a.question_id for a in self.answers}
        return required_ids.issubset(answered_ids)


class InterviewQA(BaseModel):
    """Complete interview (initial or post-analysis)."""

    interview_type: str  # "initial" | "post_analysis"
    phase: int  # 1 or 4
    blocks: list[QuestionBlock] = Field(default_factory=list)
    started_at: datetime | None = None
    completed_at: datetime | None = None

    @property
    def is_complete(self) -> bool:
        return all(b.required_answered for b in self.blocks)


# ── Payloads de interrupt() (Etapa 3) ───────────────────────────────────────

class CardProgress(BaseModel):
    """Posición de la tarjeta dentro de su bloque (para 'tarjeta 2 de 5')."""

    index: int  # 1-based
    total: int | None = None  # None si el total depende de ramas condicionales


class InterviewCard(BaseModel):
    """Payload tipado de UNA llamada a ``interrupt()``.

    Es la unidad de conversación del UX lean: 1..n preguntas presentadas
    juntas, con default recomendado y evidencia por pregunta. Sin timestamps
    por diseño: el replay del nodo debe producir bytes idénticos.
    """

    card_id: str  # "B1-initial", "B2-scope:flows", "B5:M-003", "plan_approval", ...
    interview_type: str  # "initial" | "post_analysis" | "plan_approval"
    phase: int  # 1 | 4 | 5
    block_id: str
    title: str
    transition: str = ""  # micro-línea de transición; NUNCA un recap
    questions: list[Question] = Field(default_factory=list)
    allow_free_text: bool = True
    # ¿El texto libre puede OCUPAR EL LUGAR de las requeridas, o solo
    # acompañarlas? Casi siempre solo acompaña, y por eso el default es False:
    # una contrapropuesta que ningún `apply` lee es una respuesta perdida en
    # silencio. Contestar B4b «es una bd» en vez de elegir "Es una base de
    # datos" dejó `db_connections.yaml` vacío y 14 nodos sin `engine`, tres
    # fases más tarde y sin una sola advertencia. Las tarjetas cuyo `apply` SÍ
    # consume el texto libre como decisión —las mejoras (postergar) y B4c (el
    # paquete del SDK)— lo declaran en True.
    free_text_answers: bool = False
    validation_error: str | None = None  # poblado al re-presentar tras respuesta inválida
    # Cuál de las preguntas causó ``validation_error``, si fue UNA sola. El
    # cliente re-pregunta solo esa y conserva lo demás: en una tarjeta de tres
    # preguntas con 16 opciones, un typo no puede costar retipear la tarjeta
    # entera. Vacío cuando el error es de la tarjeta (id equivocado, requeridas
    # faltantes) y no hay una sola pregunta a la que volver.
    invalid_question_id: str = ""
    progress: CardProgress | None = None


class CardAnswers(BaseModel):
    """Valor esperado en ``Command(resume=...)`` para una tarjeta."""

    card_id: str
    answers: list[Answer] = Field(default_factory=list)
    free_text: str = ""
