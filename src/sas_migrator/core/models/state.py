"""State models — MigrationState, PhaseResult, GateCheck."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import IntEnum

from pydantic import BaseModel, Field


class Phase(IntEnum):
    INTAKE = 0
    INITIAL_INTERVIEW = 1
    SAS_ANALYSIS = 2
    PROFILING_MATCHING = 3
    POST_ANALYSIS_INTERVIEW = 4
    TRANSLATION_PLAN = 5
    GENERATION = 6
    VALIDATION = 7
    DOCUMENTATION = 8
    POST_MIGRATION = 9


# Etiqueta humana de cada fase — la ÚNICA fuente; la CLI la importa. Vive al
# lado del enum para que agregar una fase sin etiquetarla no compile "bien":
# hay un test que exige la biyección Phase ↔ PHASE_LABELS.
PHASE_LABELS: dict[Phase, str] = {
    Phase.INTAKE: "Intake",
    Phase.INITIAL_INTERVIEW: "Entrevista inicial",
    Phase.SAS_ANALYSIS: "Análisis SAS",
    Phase.PROFILING_MATCHING: "Profiling + matching",
    Phase.POST_ANALYSIS_INTERVIEW: "Entrevista post-análisis",
    Phase.TRANSLATION_PLAN: "Plan de traducción",
    Phase.GENERATION: "Generación de notebooks",
    Phase.VALIDATION: "Ejecución y validación",
    Phase.DOCUMENTATION: "Documentación",
    Phase.POST_MIGRATION: "Post-migración (iteraciones)",
}


class GateCheck(BaseModel):
    """Result of a gate validation between phases."""

    phase: Phase
    passed: bool
    errors: list[str] = Field(default_factory=list)
    checked_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class PhaseResult(BaseModel):
    """Outcome of executing a single phase."""

    phase: Phase
    started_at: datetime
    completed_at: datetime | None = None
    artifacts_produced: list[str] = Field(default_factory=list)
    gate: GateCheck | None = None


# ── Cola needs_human (Etapa 4) ──────────────────────────────────────────────

class NeedsHumanItem(BaseModel):
    """Un trabajo LLM que no produjo output utilizable — NUNCA silencio.

    Se resuelve editando ``state/needs_human.yaml`` (``resolved: true`` +
    ``resolution``) tras atender la causa; el gate de la fase bloquea mientras
    haya items sin resolver.
    """

    id: str  # NH-001, NH-002, ...
    phase: int
    task: str  # "analysis_reviews" | "matching" | "translation" | "assembly"
    node_id: str | None = None
    # Nombre que el nodo tiene en EG. No es identidad (los labels se repiten):
    # es lo único que hace legible la lista que bloquea el gate — un
    # `CodeTask-vRkhqURhrfdncIIr` no le dice a nadie qué hay que arreglar.
    node_label: str = ""
    reason: str  # "validation_retries_exhausted" | "refusal" | "static_check_failed"
    detail: str = ""
    attempts: int = 0
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    resolved: bool = False
    resolution: str = ""


class NeedsHumanQueue(BaseModel):
    """Artefacto ``state/needs_human.yaml``."""

    items: list[NeedsHumanItem] = Field(default_factory=list)


class Decision(BaseModel):
    """A decision made during the migration."""

    id: str
    description: str
    decided_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    context: str = ""


class OpenQuestion(BaseModel):
    """A question pending resolution."""

    id: str
    question: str
    source_agent: str
    phase: Phase
    resolved: bool = False
    answer: str | None = None


class IterationEntry(BaseModel):
    """A single post-migration iteration request and its outcome."""

    id: str  # IT-001, IT-002, ...
    cycle: int  # iteration cycle number (1, 2, 3, ...)
    request_type: str  # "bug_fix" | "enhancement" | "postponed_improvement" | "new_requirement" | "data_change" | "context_update"
    description: str
    affected_notebooks: list[str] = Field(default_factory=list)
    affected_nodes: list[str] = Field(default_factory=list)
    related_improvement: str | None = None  # M-xxx if applies
    context_questions: list[str] = Field(default_factory=list)  # questions asked to user
    context_answers: list[str] = Field(default_factory=list)  # user answers
    changes_made: list[str] = Field(default_factory=list)  # files modified
    validation_result: str | None = None  # "PASS" | "WARN" | "FAIL" | None
    status: str = "open"  # "open" | "in_progress" | "completed" | "deferred"
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    completed_at: datetime | None = None


class MigrationState(BaseModel):
    """Root state object — persisted as state/migration_state.json."""

    project_name: str = ""
    egp_file: str | None = None
    framework_mode: str = "generic"
    current_phase: Phase = Phase.INTAKE
    output_strategy: str | None = "notebook-flow"  # "notebook-flow" | "single" | "hybrid"
    phases_completed: list[PhaseResult] = Field(default_factory=list)
    artifacts: dict[str, str] = Field(default_factory=dict)  # artifact_name → file path
    decisions: list[Decision] = Field(default_factory=list)
    open_questions: list[OpenQuestion] = Field(default_factory=list)
    improvements_proposed: int = 0
    improvements_approved: int = 0
    improvements_rejected: int = 0
    improvements_postponed: int = 0
    iteration_cycle: int = 0  # current post-migration iteration cycle
    iteration_log: list[IterationEntry] = Field(default_factory=list)
    tokens_consumed: dict[str, int] = Field(default_factory=dict)  # task LLM → tokens (in+out)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
