"""Contratos del plan de traduccion SAS a Python."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field


class OutputStrategy(str, Enum):
    NOTEBOOK_FLOW = "notebook-flow"
    SINGLE = "single"
    HYBRID = "hybrid"


class TranslationTarget(BaseModel):
    """Plan de traduccion para un nodo del DAG o grupo de notebook."""

    node_id: str
    node_label: str = ""
    node_type: str = ""
    # Process Flow de origen (PFD-… / ProcessFlowContainer-…). El nombre del
    # notebook es posicional (NB-NN_<slug>): si cambia el alcance, la
    # numeración corre. El pfd_id es el ancla estable, y sin este campo el
    # vínculo flujo→notebook solo existía como join implícito por node_id.
    pfd_id: str = ""
    pfd_label: str = ""
    strategy: str = "pandas"
    # Placement efectivo (clasificador + overrides de la entrevista B4b).
    placement: str | None = None
    notebook_path: str | None = None
    input_datasets: list[str] = Field(default_factory=list)
    output_datasets: list[str] = Field(default_factory=list)
    input_dir: str | None = None
    input_files: list[str] = Field(default_factory=list)
    output_files: list[str] = Field(default_factory=list)
    output_tables: list[str] = Field(default_factory=list)
    reference_csv: str | None = None
    approved_improvements: list[str] = Field(default_factory=list)
    preprocess_steps: list[str] = Field(default_factory=list)
    dependencies: list[str] = Field(default_factory=list)
    # Variables macro que el nodo usa (&ANIO): suben a la celda de parámetros
    # del notebook. Sin este campo en el modelo, validar el plan las borraba.
    macro_params: list[str] = Field(default_factory=list)
    # Opciones de cada PROC IMPORT del nodo (path, dbms, out, sheet, range,
    # getnames, datarow) tal como las leyó el parser. Es un pass-through hacia
    # el prompt y por eso viaja como dict: un modelo anidado obligaría a
    # versionar el schema del plan cada vez que se soporte una opción más.
    file_imports: list[dict[str, str]] = Field(default_factory=list)
    # Veredicto por bloque del parser (index/offset/kind/placement/reasons),
    # presente SOLO en nodos mixtos. Mismo criterio pass-through que
    # file_imports: el prompt lo consume tal cual.
    placement_segments: list[dict] = Field(default_factory=list)
    # Estrategia de temporales del nodo (decisión B4d:temp-tables, con el
    # override por nodo ya resuelto). Presente SOLO en nodos con datasets
    # WORK y lado SQL; "" = no aplica.
    temp_table_strategy: str = ""
    # Los `.sas7bdat` que el nodo cita por RUTA y que la decisión B4e declaró
    # tablas de la base ([{path, table}]). Presente SOLO en esos nodos; sin él
    # el traductor volvería a leer la ruta como un archivo de disco.
    dataset_file_tables: list[dict[str, str]] = Field(default_factory=list)
    # Tablas de librería que ESTE nodo crea de cero — nadie las leyó antes en
    # el flujo (``core.planning.created_tables``). El notebook las CREA
    # (``if_exists="replace"`` / ``SELECT ... INTO``) en vez de asumirlas y
    # hacerles DELETE + append, que la primera corrida revienta. Presente SOLO
    # en esos nodos.
    created_tables: list[str] = Field(default_factory=list)
    notes: str = ""


class TranslationPlan(BaseModel):
    """Plan aprobado de Fase 5 consumido por el agente translator."""

    project_name: str = ""
    egp_file: str = ""
    output_strategy: OutputStrategy = OutputStrategy.NOTEBOOK_FLOW
    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    targets: list[TranslationTarget] = Field(default_factory=list)
    # Valores de las macro vars (project_config.yaml → run.macro_params); el
    # ensamblador escribe la celda de parámetros desde acá sin releer config.
    macro_param_values: dict[str, Any] = Field(default_factory=dict)
    # Decisión B5b de la entrevista: logging liviano por celda (`_log` +
    # output/log/<notebook>.log). Traductor y ensamblador la leen de acá.
    cell_logging: bool = False
    # Decisión B4d:temp-tables (global): cómo se materializan los WORK que
    # nacen de la base ("session_sql" | "dataframe").
    temp_table_strategy: str = "session_sql"
    ignored_nodes: list[str] = Field(default_factory=list)
    global_improvements: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    user_approved: bool = False


# ── Output estructurado de la traducción (Etapa 4) ──────────────────────────

class Confidence(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class Traceability(BaseModel):
    """Trazabilidad SAS→Python de un nodo traducido."""

    sas_construct: str = ""  # "PROC SQL CREATE TABLE", "DATA step MERGE", ...
    business_rule: str = ""  # 1 línea, lenguaje de negocio


# Las 5 strategies válidas — las mismas que STRATEGY_BY_PLACEMENT produce.
TranslationStrategy = Literal["pandas", "python", "sql_passthrough", "sql_pushdown", "hybrid"]


class NodeTranslation(BaseModel):
    """Output estructurado del traductor para UN nodo.

    Es también el ``output_model`` de la llamada LLM (structured output): las
    ``description`` de los campos viajan en el JSON Schema al modelo, así que
    son instrucciones, no decoración. Contrato FUERTE a propósito — en
    producción ``cells: []`` validó dos veces y produjo nodos vacíos que
    parecían traducidos; con ``min_length=1`` eso es un error de validación
    con retry inmediato, no un artefacto persistido.

    Las ``cells`` van SIN header ni ancla — los agrega el ensamblador, que es
    quien calcula ``cell_index`` por construcción.
    """

    node_id: str = Field(description="Copia EXACTA del node_id del mensaje user.")
    node_label: str = Field(default="", description="Copia del node_label del user.")
    strategy: TranslationStrategy = Field(
        default="pandas",
        description="Copia de la strategy del plan para este nodo — no se renegocia acá.",
    )
    imports: list[str] = Field(
        default_factory=list,
        description=(
            "Líneas de import completas ('import pandas as pd'). Solo stdlib y "
            "librerías permitidas del proyecto. Nunca imports dentro de cells."
        ),
    )
    cells: list[str] = Field(
        min_length=1,
        description=(
            "1..n celdas de código Python SIN headers ni anclas. Los comentarios "
            "del SAS que dicen qué hace o por qué se copian como comentario "
            "Python arriba del código que los implementa. Un nodo sin "
            "código traducible NO devuelve cells vacías: devuelve una celda con "
            "raise NotImplementedError('<qué falta>') y el motivo en warnings."
        ),
    )
    traceability: Traceability = Field(
        default_factory=Traceability,
        description=(
            "Construct SAS dominante y regla de negocio en 1 línea. La regla "
            "encabeza el nodo en el notebook: se lee sola, en lenguaje de "
            "negocio y sin nombres de PROCs."
        ),
    )
    confidence: Confidence = Field(
        default=Confidence.LOW,
        description="Confianza honesta: low si hubo supuestos fuertes.",
    )
    warnings: list[str] = Field(
        default_factory=list,
        description="Supuestos tomados, ambigüedades, todo lo que un revisor debe mirar.",
    )


class MappingEntry(BaseModel):
    """Una fila de sas_python_mapping.json — la escribe el ensamblador."""

    node_id: str
    node_label: str = ""
    sas_construct: str = ""
    python_artifact: str = ""  # == notebook_path (compat v1)
    notebook_path: str = ""  # canónico: relativo al workspace, "output/NB-01_x.ipynb"
    cell_index: int = 0  # PRIMERA celda code del nodo, calculada al ensamblar
    cell_count: int = 1  # nº de celdas code del nodo
    business_rule: str = ""
    confidence: Confidence = Confidence.LOW
    degraded: bool = False  # falló un chequeo estático y se emitió igual, marcado
    degraded_reason: str = ""  # "<kind>: <detalle>" del chequeo que falló


class SasPythonMapping(BaseModel):
    """Artefacto state/sas_python_mapping.json — correcto por construcción."""

    mappings: list[MappingEntry] = Field(default_factory=list)