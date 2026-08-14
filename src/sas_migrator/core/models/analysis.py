"""Analysis models — classification, lineage, code smells, improvements."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import Enum

from pydantic import BaseModel, Field

# ── Analysis progress ledger ────────────────────────────────────────────────

class NodeReview(BaseModel):
    """Estado de revisión de un nodo en el ledger nodo-por-nodo de Fase 2."""

    node_id: str
    batch: str = ""  # pfd_id del Process Flow (lote de invocación del analista)
    batch_label: str = ""  # nombre del flujo en EG — el pfd_id solo no dice nada
    status: str = "pending"  # pending | reviewed
    note: str = ""  # 1 línea del code-analyst: propósito + riesgo de traducción
    reviewed_at: datetime | None = None


class AnalysisProgress(BaseModel):
    """Ledger de cobertura del análisis LLM — ``state/analysis_progress.json``.

    Garantiza en disco lo que el contexto del agente no puede: que CADA nodo
    fue leído por code-analyst. El gate 2 exige cero ``pending``.
    """

    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    total_nodes: int = 0
    reviewed: int = 0
    pending: int = 0
    nodes: list[NodeReview] = Field(default_factory=list)


# ── Lineage ─────────────────────────────────────────────────────────────────

class LineageEntry(BaseModel):
    """Column-level lineage: how a column flows through a node."""

    node_id: str
    source_dataset: str
    source_column: str
    target_dataset: str
    target_column: str
    transformation: str = ""  # description of what happens (rename, calc, pass-through)


# ── Code Smells ─────────────────────────────────────────────────────────────

class SmellSeverity(str, Enum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class CodeSmell(BaseModel):
    """A problematic pattern detected in SAS code."""

    id: str  # CS-001, CS-002, ...
    node_id: str
    category: str  # dynamic_macro, float_comparison, disconnected_node, ...
    description: str
    severity: SmellSeverity = SmellSeverity.WARNING
    line_hint: str = ""  # approximate location in the code
    recommendation: str = ""


# ── Improvements ────────────────────────────────────────────────────────────

class ImprovementCategory(str, Enum):
    PERFORMANCE = "performance"
    QUALITY = "quality"
    MAINTAINABILITY = "maintainability"
    REPRODUCIBILITY = "reproducibility"
    MODERNIZATION = "modernization"
    SECURITY = "security"
    OBSERVABILITY = "observability"
    ARCHITECTURE = "architecture"


class ImprovementStatus(str, Enum):
    PROPOSED = "proposed"
    APPROVED = "approved"
    REJECTED = "rejected"
    POSTPONED = "postponed"


class Improvement(BaseModel):
    """A proposed improvement — presented as a card (ficha) to the user."""

    id: str  # M-001, M-002, ...
    category: ImprovementCategory
    title: str
    description: str
    justification: str
    impact: str  # low | medium | high
    effort: str  # low | medium | high
    risk: str    # low | medium | high
    recommendation: str
    affected_nodes: list[str] = Field(default_factory=list)
    status: ImprovementStatus = ImprovementStatus.PROPOSED
    user_comment: str = ""
    # Por qué quedó postergada, cuando no la postergó el usuario. Hoy vale
    # ``deferred_batch``: sus nodos están en flujos que este lote no traduce,
    # así que la ficha se vuelve a preguntar en el lote que sí los tome.
    postponed_reason: str = ""


# ── Resolución de placement (entrevista B4b, Etapa 3) ───────────────────────

class PlacementResolution(BaseModel):
    """Placement final de un nodo que el clasificador dejó ambiguous/hybrid,
    decidido (o confirmado) por el usuario en el bloque B4b."""

    node_id: str
    placement: str  # sql_passthrough | sql_pushdown | pandas | hybrid | utility
    reason: str = ""  # causa raíz que lo resolvió (p. ej. "prefijo SRC = BD")


class TempTableOverride(BaseModel):
    """Excepción por nodo a la estrategia global de tablas temporales,
    decidida por el usuario en la tarjeta B4d:tmp:<node_id>."""

    node_id: str
    strategy: str  # session_sql | dataframe
    reason: str = ""


class DatasetFileTable(BaseModel):
    """Un ``.sas7bdat`` citado por ruta que el usuario declaró tabla de la base
    (tarjeta B4e). El nombre se resuelve UNA vez —al aplicar la entrevista— y
    queda escrito: enrich, el plan y el prompt lo leen, no lo re-derivan."""

    path: str          # la ruta tal cual la cita el SAS
    table: str         # ALIAS.TABLA (el alias es el de db_connections.yaml)
    access: str = "read"  # read | write | both
    node_ids: list[str] = Field(default_factory=list)


class PlacementDecisions(BaseModel):
    """Artefacto ``state/placement_decisions.yaml`` — lo escribe código tras
    B4b; el traductor (Etapa 4) lo consume como override del clasificador."""

    decisions: list[PlacementResolution] = Field(default_factory=list)
    confirmed_prefixes: list[str] = Field(default_factory=list)  # librefs que SÍ son BD
    noise_prefixes: list[str] = Field(default_factory=list)  # falsos positivos (no BD)
    # Respuesta de la tarjeta B4d: dónde corre el procesamiento de los nodos
    # que trabajan íntegramente sobre tablas de la base ("sql" | "pandas").
    # Vacío = sin decisión → vale translation.default_target del config.
    # La lee config.effective_default_target; ningún clasificador debe leer
    # el config directo.
    execution_target: str = ""
    # Respuesta de la tarjeta B4d:temp-tables: cómo se materializan los WORK
    # que nacen de la base ("session_sql" | "dataframe"). Vacío = sin decisión
    # → vale translation.temp_table_strategy del config, vía
    # config.effective_temp_table_strategy (mismo contrato que arriba).
    temp_table_strategy: str = ""
    # Excepciones por nodo (tarjetas B4d:tmp:<id>); solo las que difieren del
    # global — rellenar N entradas idénticas duplicaría la decisión.
    temp_table_overrides: list[TempTableOverride] = Field(default_factory=list)
    # Librefs que el usuario identificó como libros Excel. Para el placement son
    # como los anteriores (no son BD); se separan porque el traductor tiene que
    # saber que esas tablas se leen con pd.read_excel y no con una conexión.
    excel_prefixes: list[str] = Field(default_factory=list)
    # Respuesta de la tarjeta B4e: qué son los ``.sas7bdat`` citados por ruta
    # ("db_table" = ya existen como tabla en la base | "file" = se leen de
    # disco). Vacío = nunca se preguntó → se comportan como archivos, que es
    # lo que hacía el migrador antes de que la tarjeta existiera.
    dataset_file_strategy: str = ""
    # La resolución archivo → tabla, con qué nodos lo tocan y si lo leen o lo
    # escriben. Solo se escribe con estrategia db_table.
    dataset_file_tables: list[DatasetFileTable] = Field(default_factory=list)
