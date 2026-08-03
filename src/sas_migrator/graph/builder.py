"""Ensamblaje del grafo: fases encadenadas con gates como edges condicionales.

La garantía central de v2: avanzar de fase SIN pasar el gate es imposible por
topología. Cada fase desemboca en un router que corre check_gate() (el mismo
del v1, con sus chequeos de sustancia); si falla, el grafo termina en el nodo
`gate_blocked` con los errores registrados — no existe arista hacia la fase
siguiente que no pase por el gate.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from langgraph.graph import END, StateGraph

from sas_migrator.core.utils.fsio import atomic_write_text
from sas_migrator.core.utils.schema_validation import check_gate
from sas_migrator.graph import nodes
from sas_migrator.graph.state import GateRecord, MigrationGraphState

# Orden de fases: (nombre de nodo, función, fase que valida su gate).
# Una fila con fase None es un sub-nodo intermedio: se encadena directo al
# siguiente sin gate — la fase 7 son tres sub-nodos para que el interrupt de
# autorización viva en su propia frontera de checkpoint (ADR-0009). El gate
# sigue siendo el ÚNICO camino a la fase siguiente: solo la última fila de
# cada fase desemboca en su gate.
PHASES: list[tuple[str, object, int | None]] = [
    ("phase0_intake", nodes.phase0_intake, 0),
    ("phase1_initial_interview", nodes.phase1_initial_interview, 1),
    ("phase2_analysis", nodes.phase2_analysis, 2),
    ("phase3_profiling", nodes.phase3_profiling, 3),
    ("phase4_post_interview", nodes.phase4_post_interview, 4),
    ("phase5_plan", nodes.phase5_plan, 5),
    ("phase6_generation", nodes.phase6_generation, 6),
    ("phase7_verify", nodes.phase7_verify, None),
    ("phase7_authorize", nodes.phase7_authorize, None),
    ("phase7_execute_validate", nodes.phase7_execute_validate, 7),
    ("phase8_docs", nodes.phase8_docs, 8),
]

# Nodo de ENTRADA de cada fase (la primera fila del tramo que desemboca en su
# gate): es lo que rewind_to_phase necesita — rebobinar la fase 7 arranca en
# phase7_verify, no en el sub-nodo que toca el gate.
PHASE_ENTRY_NODE: dict[int, str] = {}
_pending_entry: str | None = None
for _name, _fn, _ph in PHASES:
    if _pending_entry is None:
        _pending_entry = _name
    if _ph is not None:
        PHASE_ENTRY_NODE[_ph] = _pending_entry
        _pending_entry = None

# Nodo de entrada → fase, para anunciar el arranque una sola vez por fase (los
# tres sub-nodos de la fase 7 no anuncian tres arranques).
_ENTRY_TO_PHASE: dict[str, int] = {n: p for p, n in PHASE_ENTRY_NODE.items()}


def _anunciando_fase(name: str, fn, anunciadas: set[int]):
    """Envuelve el nodo de entrada de una fase para que anuncie su arranque.

    ``invoke()`` corre varias fases de un saque, así que el cliente no puede
    marcarlas desde afuera: solo ve el resultado. El cierre ("✅ Fase N
    completada") lo emite el gate por el mismo motivo. Va a stderr, igual que el
    progreso por nodo: el canal de señal de vida, separado del JSON de resumen
    que va a stdout.

    ``anunciadas`` es por GRAFO, no por proceso: una fase con entrevista se
    re-ejecuta entera cuando el interrupt se reanuda (LangGraph reentra en el
    nodo) y anunciaría su arranque dos veces. Un grafo nuevo —otra corrida—
    vuelve a anunciar, que es lo correcto.
    """
    phase = _ENTRY_TO_PHASE.get(name)
    if phase is None:
        return fn

    from sas_migrator.core.models.state import PHASE_LABELS, Phase

    etiqueta = PHASE_LABELS.get(Phase(phase), "")

    def con_anuncio(state: MigrationGraphState):
        import sys

        if phase not in anunciadas:
            anunciadas.add(phase)
            print(f"\n▶ Fase {phase} · {etiqueta}", file=sys.stderr, flush=True)
            # De la 6 en adelante se trabaja SOLO sobre el lote (traducir,
            # validar, documentar). El progreso por nodo ya cuenta sobre el
            # lote, pero sin decir de qué lote habla "[3/4]" se lee como que
            # el proyecto entero son cuatro nodos.
            if phase >= 6:
                from sas_migrator.core import batches

                linea = batches.scope_line(Path(state["workspace"]) / "state")
                if linea:
                    print(f"  {linea}", file=sys.stderr, flush=True)
        return fn(state)

    return con_anuncio


def _project_migration_state(
    state: MigrationGraphState, phase: int, passed: bool
) -> dict:
    """Proyecta migration_state.json a disco — lo escribe el RUNTIME, nunca un LLM.

    Es la inversión clave respecto de v1, donde el orquestador LLM redactaba
    este JSON a mano y era el único artefacto central sin validar.

    Devuelve el acumulado del trace, que el gate reusa para el cierre de fase:
    releerlo una segunda vez sería recorrer el mismo archivo dos veces.
    """
    from sas_migrator.core.models.state import MigrationState, Phase

    ws = Path(state["workspace"])
    current = Phase(min(phase + 1, 9)) if passed else Phase(phase)
    # tokens_consumed por fin poblado: sale del trace (fuente de verdad del
    # gasto), agregado por task. Antes el campo existía y quedaba {} siempre.
    try:
        from sas_migrator.llm.costs import run_totals
    except ImportError:
        # Extra `llm` no instalado (stub_mode): no hay gasto que proyectar.
        totals = {}
    else:
        totals = run_totals(ws / "state")
    ms = MigrationState(
        project_name=Path(state.get("egp_file", "")).stem,
        egp_file=state.get("egp_file"),
        current_phase=current,
        output_strategy="notebook-flow",
        tokens_consumed=totals.get("tokens_by_task", {}),
    )
    atomic_write_text(
        ws / "state" / "migration_state.json", ms.model_dump_json(indent=2)
    )
    return totals


def _gasto_acumulado(totals: dict, visto: dict) -> str:
    """Sufijo con el gasto de la corrida, o vacío si no cambió desde el gate anterior.

    Es ACUMULADO, no de la fase, y por eso lo dice: el número sale del trace
    entero, que sobrevive reinicios y no sabe de fases. Las fases que no llaman
    al LLM (0, 3, 5) no repiten el número de la anterior — sería ruido.
    """
    llamadas = (totals.get("priced_calls") or 0) + (totals.get("unpriced_calls") or 0)
    if not llamadas or visto.get("llamadas") == llamadas:
        return ""
    visto["llamadas"] = llamadas
    entrada = (
        (totals.get("input_tokens") or 0)
        + (totals.get("cache_read_tokens") or 0)
        + (totals.get("cache_write_tokens") or 0)
    )
    salida = totals.get("output_tokens") or 0
    costo = totals.get("cost_usd") or 0.0
    return (
        f" · acumulado: {llamadas} llamada{'s' if llamadas != 1 else ''} · "
        f"{entrada / 1000:,.0f}k in / {salida / 1000:,.0f}k out · ~${costo:,.2f}"
    )


def _make_gate_node(phase: int, gasto_visto: dict):
    """Nodo que evalúa el gate y registra el resultado en el estado del grafo."""

    def gate_node(state: MigrationGraphState) -> dict:
        passed, errors = check_gate(phase, Path(state["workspace"]) / "state")
        totals = _project_migration_state(state, phase, passed)
        if passed:
            # Acá y no en el cliente: `invoke()` puede encadenar varias fases
            # antes de devolver, y el cliente terminaba imprimiendo el cierre de
            # la fase N DESPUÉS del arranque de la N+1. El mensaje sigue viajando
            # en SessionResult.messages para los consumidores que no ven stderr
            # (API, MCP); el CLI lo saltea porque ya salió acá, en su momento.
            import sys

            print(
                f"✅ Fase {phase} completada{_gasto_acumulado(totals, gasto_visto)}",
                file=sys.stderr, flush=True,
            )
        record: GateRecord = {"phase": phase, "passed": passed, "errors": errors}
        return {"last_gate": record, "gate_history": [record]}

    return gate_node


def _gate_router(state: MigrationGraphState) -> Literal["advance", "blocked"]:
    gate = state.get("last_gate") or {}
    return "advance" if gate.get("passed") else "blocked"


def gate_blocked(state: MigrationGraphState) -> dict:
    gate = state.get("last_gate") or {}
    phase = gate.get("phase", "?")
    return {
        "done": False,
        "notes": [f"BLOQUEADO en gate {phase}: {gate.get('errors', [])[:5]}"],
    }


def build_graph(checkpointer=None):
    """Construye y compila el grafo de migración."""
    g = StateGraph(MigrationGraphState)

    # Estado del REPORTE, por grafo: qué fases ya se anunciaron y cuánto gasto
    # se informó. Por grafo y no por módulo para que dos corridas en el mismo
    # proceso (los tests, o una API que sirve varias) no se pisen el log.
    anunciadas: set[int] = set()
    gasto_visto: dict = {}

    for name, fn, phase in PHASES:
        g.add_node(name, _anunciando_fase(name, fn, anunciadas))
        if phase is not None:
            g.add_node(f"gate{phase}", _make_gate_node(phase, gasto_visto))
    g.add_node("gate_blocked", gate_blocked)
    g.add_node("finish", nodes.finish)

    g.set_entry_point(PHASES[0][0])

    for i, (name, _fn, phase) in enumerate(PHASES):
        if phase is None:
            # Sub-nodo intermedio: encadena directo al siguiente de la fase.
            g.add_edge(name, PHASES[i + 1][0])
            continue
        g.add_edge(name, f"gate{phase}")
        next_node = PHASES[i + 1][0] if i + 1 < len(PHASES) else "finish"
        g.add_conditional_edges(
            f"gate{phase}",
            _gate_router,
            {"advance": next_node, "blocked": "gate_blocked"},
        )

    g.add_edge("gate_blocked", END)
    g.add_edge("finish", END)

    return g.compile(checkpointer=checkpointer)


def initial_state(workspace: Path, egp_file: Path, *, stub_mode: bool = True) -> MigrationGraphState:
    return {
        "workspace": str(workspace),
        "egp_file": str(egp_file),
        "current_phase": -1,
        "done": False,
        "last_gate": None,
        "gate_history": [],
        "stub_mode": stub_mode,
        "notes": [],
    }
