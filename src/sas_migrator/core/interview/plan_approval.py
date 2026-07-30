"""Tarjeta de aprobación del plan de traducción (Fase 5).

Rechazar el plan no necesita lógica extra: ``user_approved`` queda en false y
el gate 5 bloquea solo (schema_validation exige user_approved == true).

Con lotes, la tarjeta habla del LOTE y no del plan. El plan cubre el proyecto
entero porque el gate 5 exige que lo cubra y porque la numeración ``NB-NN`` es
posicional —restringirlo renumeraría los notebooks ya entregados—, pero anunciar
"176 nodos en 17 notebooks" tres tarjetas después de que el usuario eligió un
flujo se lee como que su elección se perdió. Se aprueba lo que se va a
construir ahora.
"""

from __future__ import annotations

from pathlib import Path

from sas_migrator.core import batches
from sas_migrator.core.interview._io import load_json
from sas_migrator.core.models.interview import InterviewCard, Question, QuestionType

PLAN_OPTIONS = ["Aprobar el plan", "Rechazar el plan"]


def build_plan_card(state_dir: Path) -> InterviewCard:
    state_dir = Path(state_dir)
    plan = load_json(state_dir / "translation_plan.json") or {}
    targets = plan.get("targets", [])
    # El MISMO predicado que usa la fase 6 para decidir qué traduce
    # (llm/phases.py, run_translation): lo anunciado y lo generado no pueden
    # divergir. ``None`` = sin lotes, el plan entero es lo que se traduce.
    scope = batches.current_pfd_ids(state_dir)
    del_lote = (
        targets
        if scope is None
        else [t for t in targets if str(t.get("pfd_id") or "") in scope]
    )
    notebooks = sorted({t.get("notebook_path") for t in del_lote if t.get("notebook_path")})

    # Metadatos del plan: son del plan y no del lote (un supuesto no se reparte
    # por flujo), así que se muestran igual en los dos casos.
    del_plan = [
        f"nodos ignorados: {len(plan.get('ignored_nodes', []))}",
        f"mejoras globales: {len(plan.get('global_improvements', []))}",
        f"supuestos: {len(plan.get('assumptions', []))}",
    ]
    listado = [f"notebook: {nb}" for nb in notebooks[:10]]

    if scope is None:
        transition = "El plan está listo. Una sola decisión:"
        evidence = [
            f"translation_plan.json: {len(targets)} nodo(s) en {len(notebooks)} notebook(s)",
            *del_plan,
            *listado,
        ]
    else:
        # Primero lo que se construye ahora y con qué nombre, después lo que
        # queda: es el orden en que se lee la decisión que se está tomando.
        # Sin la cola de pendientes: acá se listan abajo con sus nodos, y la
        # tarjeta no puede decir dos veces lo mismo en cinco líneas.
        transition = batches.scope_line(state_dir, pendientes=False)
        pendientes = batches.pending_flows(state_dir)
        evidence = [
            f"este lote traduce: {len(del_lote)} nodo(s) en {len(notebooks)} notebook(s)",
            *listado,
        ]
        if pendientes:
            nodos = sum(int(f.get("node_count", 0)) for f in pendientes)
            evidence.append(f"quedan pendientes: {len(pendientes)} flujo(s) ({nodos} nodos)")
        evidence.extend(del_plan)
    return InterviewCard(
        card_id="plan_approval",
        interview_type="plan_approval",
        phase=5,
        block_id="plan-approval",
        title="Aprobación del plan de traducción",
        transition=transition,
        questions=[
            Question(
                id="Q-PLAN-1",
                text="¿Apruebas el plan de traducción?",
                question_type=QuestionType.APPROVAL,
                options=list(PLAN_OPTIONS),
                recommended_default="Aprobar el plan",
                evidence=evidence,
            )
        ],
    )
