"""Nodos del grafo — cada fase invoca funciones del core (determinista) o
stubs LLM (Etapa 1). Ningún nodo escribe migration_state a mano: el estado
del grafo lo persiste el checkpointer.
"""

from __future__ import annotations

from pathlib import Path

from sas_migrator.core import batches
from sas_migrator.core import intake as core_intake
from sas_migrator.core import planning as core_planning
from sas_migrator.core.analysis import analyze as core_analyze
from sas_migrator.core.analysis import indexes as core_indexes
from sas_migrator.core.analysis import ledger as core_ledger
from sas_migrator.core.audit import load_ignored_nodes
from sas_migrator.core.extractors.egp import extract_egp
from sas_migrator.core.utils.fsio import dump_json as _dump_json
from sas_migrator.graph import stubs
from sas_migrator.graph.state import MigrationGraphState


def _paths(state: MigrationGraphState) -> tuple[Path, Path, Path]:
    ws = Path(state["workspace"])
    return ws, ws / "state", ws / "output"


# ── Fase 0: intake ───────────────────────────────────────────────────────────

def phase0_intake(state: MigrationGraphState) -> dict:
    ws, st, _ = _paths(state)
    st.mkdir(parents=True, exist_ok=True)
    catalog = core_intake.scan(ws / "input")
    _dump_json(st / "intake.json", catalog)
    return {"current_phase": 0, "notes": ["fase 0: intake.json generado"]}


# ── Fase 1: entrevista inicial (stub | interrupt) ───────────────────────────

def phase1_initial_interview(state: MigrationGraphState) -> dict:
    _, st, _ = _paths(state)
    if state.get("stub_mode", True):
        stubs.stub_initial_interview(st)
        return {"current_phase": 1, "notes": ["fase 1: entrevista inicial (stub)"]}
    from sas_migrator.graph.interviews import run_initial_interview

    run_initial_interview(st)
    return {"current_phase": 1, "notes": ["fase 1: entrevista inicial (usuario)"]}


# ── Fase 2: extracción + análisis determinista + criterio (stub) ────────────

def phase2_analysis(state: MigrationGraphState) -> dict:
    ws, st, _ = _paths(state)
    egp = Path(state["egp_file"])

    extract_egp(egp, st)
    core_analyze.main(st)
    core_indexes.build(st)

    # Parser v2: placement + inputs/outputs recuperados + reporte comparativo.
    from sas_migrator.core.parser.enrich import enrich_state

    enrich_state(st)
    core_ledger.cmd_init(st, quiet=True)

    # Criterio del code-analyst: reviews, descripciones, fichas M-xxx.
    if state.get("stub_mode", True):
        stubs.stub_analysis_reviews(st)
        note = "fase 2: extracción + análisis + reviews (stub)"
    else:
        from sas_migrator.llm.phases import run_analysis

        counts = run_analysis(st, ws)
        note = (
            "fase 2: extracción + análisis + reviews (LLM) — "
            f"{counts['pfds_ok']}/{counts['pfds_total']} PFDs"
        )
    core_ledger.cmd_sync(st, quiet=True)

    return {"current_phase": 2, "notes": [note]}


# ── Fase 3: profiling + matching (stub) ──────────────────────────────────────

def phase3_profiling(state: MigrationGraphState) -> dict:
    ws, st, _ = _paths(state)
    from sas_migrator.core import profiling as core_profiling

    data_dir = ws / "input" / "data"
    profiles = []
    if data_dir.exists():
        for f in core_profiling.data_files(data_dir):
            try:
                profiles.append(core_profiling.profile_file(f))
            except Exception as exc:  # perfil fallido se reporta, no revienta
                profiles.append({"file_path": str(f), "file_type": f.suffix.lstrip("."), "error": str(exc)})
    _dump_json(st / "profile_report.json", profiles)
    # Un perfil fallido no bloquea el gate 3 A PROPÓSITO: su consumidor es la
    # tarjeta B3 de la entrevista (que ofrece automatizar la preparación y
    # escribe el playbook) — bloquear antes impediría justamente ese camino.
    # Pero tampoco puede pasar en silencio: se cuenta en la nota de fase.
    fallidos = sum(1 for p in profiles if isinstance(p, dict) and p.get("error"))
    sufijo = f" · {fallidos} con error (los pregunta la entrevista)" if fallidos else ""

    if state.get("stub_mode", True):
        stubs.stub_file_mapping(st)
        note = f"fase 3: {len(profiles)} perfil(es){sufijo} + matching (stub)"
    else:
        from sas_migrator.llm.phases import run_matching

        counts = run_matching(st, ws)
        note = (
            f"fase 3: {len(profiles)} perfil(es){sufijo} + matching "
            f"(LLM: {counts['mappings']})"
        )
    return {"current_phase": 3, "notes": [note]}


# ── Fase 4: entrevista post-análisis (stub | interrupts) ────────────────────

def phase4_post_interview(state: MigrationGraphState) -> dict:
    _, st, _ = _paths(state)
    if state.get("stub_mode", True):
        stubs.stub_post_analysis_interview(st)
        return {"current_phase": 4, "notes": ["fase 4: entrevista post-análisis (stub)"]}
    from sas_migrator.graph.interviews import run_post_analysis_interview

    counts = run_post_analysis_interview(st)
    return {
        "current_phase": 4,
        "notes": [
            "fase 4: entrevista post-análisis (usuario) — "
            f"{counts.get('excluded', 0)} exclusiones, "
            f"{counts.get('improvements', 0)} mejoras aprobadas, "
            f"{counts.get('placements_resolved', 0)} placements resueltos"
        ],
    }


# ── Fase 5: plan de traducción (determinista) + aprobación (stub | interrupt) ─

def phase5_plan(state: MigrationGraphState) -> dict:
    _, st, _ = _paths(state)
    if state.get("stub_mode", True):
        core_planning.sync(st)
        stubs.stub_approve_plan(st)
        return {"current_phase": 5, "notes": ["fase 5: plan construido y aprobado (stub)"]}

    # Escritura previa al interrupt: solo si el plan quedó distinto de lo que
    # dicen las decisiones en state/. El nodo se re-ejecuta al reanudar y pisar
    # el archivo en cada replay borraría la aprobación; no tocarlo nunca deja un
    # plan viejo tras un `rewind --phase 4` y el gate 5 bloquea sin salida.
    rehecho = core_planning.sync(st)
    from sas_migrator.graph.interviews import run_plan_approval

    approved = run_plan_approval(st)
    note = "aprobado por el usuario" if approved else "RECHAZADO por el usuario (gate 5 bloquea)"
    construido = "plan reconstruido (las decisiones cambiaron)" if rehecho else "plan construido"
    return {"current_phase": 5, "notes": [f"fase 5: {construido}; {note}"]}


# ── Fase 6: generación (traducción stub | LLM + ensamblador determinista) ───

def phase6_generation(state: MigrationGraphState) -> dict:
    ws, st, out = _paths(state)
    from sas_migrator.core.gen_run_all import stray_notebooks, write_run_all

    if state.get("stub_mode", True):
        stubs.stub_generate_notebooks(st, out)
        note = "fase 6: notebooks generados (stub/ensamblador)"
    else:
        from sas_migrator.llm.phases import run_translation

        counts = run_translation(st, out, ws)
        # Con lote, contar sobre el total del proyecto miente sobre la corrida:
        # "7/176" se lee como que faltan 169 por hacer AHORA. El denominador
        # tiene que ser lo que esta corrida se propuso traducir.
        alcance = (
            f"{counts['batch_translated']}/{counts['batch_targets']} nodos "
            f"del lote {counts['batch_number']}"
            if counts.get("batch_number") is not None
            else f"{counts['translated']}/{counts['targets']} nodos"
        )
        # Los revalidados no son del lote pero sí de la corrida: callarlos deja
        # una nota que dice 10 donde se tradujeron 20.
        if counts.get("revalidated"):
            alcance += (
                f" + {counts['revalidated']} revalidados de lotes anteriores"
            )
        note = (
            "fase 6: notebooks generados (LLM/ensamblador) — "
            f"{alcance}, {counts['assembly_failures']} fallos estáticos"
        )
    # Antes de escribir run_all: los NB-NN que el plan ya no nombra siguen en
    # disco y el orquestador los levanta por glob. No se borran solos —son la
    # salida del usuario—, pero callarse deja un run_all que ejecuta código de
    # un plan viejo.
    from sas_migrator.core.utils.fsio import load_json

    sobrantes = stray_notebooks(
        out,
        [
            str(t.get("notebook_path") or "")
            for t in (load_json(st / "translation_plan.json") or {}).get("targets", [])
        ],
    )
    if sobrantes:
        import sys

        print(
            f"  ⚠ {len(sobrantes)} notebook(s) en output/ que el plan ya no nombra "
            f"(la numeración NB-NN se corrió): {', '.join(sobrantes)}\n"
            "    run_all.py los va a ejecutar igual — borrarlos si son de un plan viejo.",
            file=sys.stderr, flush=True,
        )
    write_run_all(out)

    # La auditoría semántica es trabajo de la FASE, no del gate: el gate 6
    # solo lee node_translation_audit.json. Un gate que produce artefactos no
    # es idempotente ni re-evaluable (retry tras resolver needs_human).
    from sas_migrator.core.audit import run_audit

    run_audit(st, out, quiet=True)
    return {"current_phase": 6, "notes": [note]}


# ── Fase 7 en TRES sub-nodos: verificación → autorización → ejecución+cascada.
#
# Antes era un monolito de 85 líneas con el interrupt() en el medio: por
# ADR-0002 el nodo se re-ejecuta COMPLETO al reanudar, así que cada resume
# volvía a golpear la BD, y un corte durante execute_notebooks re-ejecutaba
# los notebooks al retomar (con escrituras a medias ya aplicadas). Con el
# interrupt aislado en su propio nodo, reanudar la respuesta de la tarjeta
# re-ejecuta SOLO phase7_authorize; verify/staging quedaron en su checkpoint
# y la ejecución tiene skip idempotente por hash. Ver ADR-0009.

def phase7_verify(state: MigrationGraphState) -> dict:
    """Verificación de tablas contra la BD + staging de referencias SAS."""
    ws, st, _out = _paths(state)
    if state.get("stub_mode", True):
        stubs.stub_validation_report(st)
        return {"notes": []}

    from sas_migrator.core.config import load_project_config
    from sas_migrator.core.db.verify_tables import verify
    from sas_migrator.core.validation.references import stage_references

    cfg = load_project_config(ws)
    vreport, _vcode = verify(st, cfg)
    stage_references(st, ws / "input" / "data", st / "reference_outputs")
    notes = []
    if vreport.get("status") not in ("not_applicable",):
        notes.append(f"fase 7: verificación de tablas — {vreport.get('status')}")
    return {"notes": notes}


def phase7_authorize(state: MigrationGraphState) -> dict:
    """SOLO la pausa sagrada. Ninguna escritura a state/ (ADR-0002 al pie:
    el nodo con interrupt no tiene efectos previos que replicar al reanudar).
    La decisión viaja por el estado del grafo — la persiste el checkpointer."""
    _ws, st, out = _paths(state)
    if state.get("stub_mode", True):
        return {"execution_authorized": False}

    from sas_migrator.core.gen_run_all import discover_notebooks

    if not discover_notebooks(out):
        return {"execution_authorized": False}

    from sas_migrator.core.interview.execution import AUTHORIZE, build_execution_card
    from sas_migrator.graph.interviews import ask

    answer = ask(build_execution_card(st))
    return {"execution_authorized": any(a.value == AUTHORIZE for a in answer.answers)}


def phase7_execute_validate(state: MigrationGraphState) -> dict:
    """Ejecución autorizada (con skip idempotente) + cascada + reporte."""
    ws, st, out = _paths(state)
    if state.get("stub_mode", True):
        return {"current_phase": 7, "notes": ["fase 7: validación not_applicable (stub)"]}

    from sas_migrator.core.config import load_project_config
    from sas_migrator.core.gen_run_all import discover_notebooks
    from sas_migrator.core.utils.fsio import load_json
    from sas_migrator.core.validation.references import stage_references

    cfg = load_project_config(ws)
    notes: list[str] = []

    # Los insumos de los sub-nodos previos viven en disco (la fuente de verdad
    # de siempre); re-derivarlos acá es lectura + una copia byte-idempotente.
    vstatus = (load_json(st / "table_verification.json") or {}).get(
        "status", "not_applicable"
    )
    if vstatus != "not_applicable":
        notes.append(f"verificación de tablas: {vstatus}")
    staged = stage_references(st, ws / "input" / "data", st / "reference_outputs")

    notebooks = discover_notebooks(out)
    authorized = bool(state.get("execution_authorized"))

    exec_summary: dict | None = None
    if authorized and notebooks:
        if vstatus == "blocked_missing_targets":
            notes.append(
                "ejecución NO corrida: faltan tablas DESTINO (ver table_verification.json)"
            )
        else:
            from sas_migrator.core.execution import execute_notebooks, resolve_db_url

            exec_report = execute_notebooks(
                out, notebooks, db_url=resolve_db_url(st, cfg),
                progress_path=st / "execution_progress.json",
            )
            _dump_json(st / "execution_report.json", exec_report)
            exec_summary = {
                "passed": exec_report["passed"],
                "failed": exec_report["failed"],
            }
            notes.append(
                f"ejecución: {exec_report['passed']}/{exec_report['total']} notebooks OK"
            )
    elif notebooks:
        notes.append("ejecución no autorizada por el usuario — notebooks sin correr")

    if staged and (st / "db_connections.yaml").exists():
        from sas_migrator.core.validation.cascade import run_cascade

        report, code = run_cascade(st, config=cfg)
        report["mode"] = report.get("validation_mode", "full")
        report.setdefault("results", [])
        if exec_summary is not None:
            report["execution"] = exec_summary
        if report.get("failed") or report.get("errors"):
            from sas_migrator.llm.phases import run_mismatch_diagnosis

            report["diagnoses"] = run_mismatch_diagnosis(st, ws, report)
            notes.append(
                f"validación: {report.get('failed', 0)} FAIL / "
                f"{report.get('errors', 0)} ERROR — diagnóstico adjunto"
            )
        elif report["mode"] == "full":
            notes.append(f"validación: cascada PASS ({report.get('passed', 0)} tabla(s))")
        else:
            notes.append(f"validación: {report['mode']}")
        report["overall_status"] = (
            "PASS" if code == 0 else ("BLOCKED" if code == 3 else "FAIL")
        )
        report["notes"] = list(notes)
        _dump_json(st / "validation_report.json", report)
    else:
        report = _build_validation_report(st, staged, exec_summary, notes)
        _dump_json(st / "validation_report.json", report)
    return {"current_phase": 7, "notes": [f"fase 7: {'; '.join(notes) or 'sin insumos'}"]}


def _build_validation_report(
    st: Path, staged: list[str], exec_summary: dict | None, notes: list[str]
) -> dict:
    if staged:
        report = {
            "mode": "references_staged",
            "overall_status": "PASS",
            "results": [],
            "references": staged,
            "notes": list(notes),
        }
    else:
        report = {
            "mode": "not_applicable",
            "overall_status": "PASS",
            "results": [],
            "notes": list(notes) or ["sin referencias SAS ni tablas destino"],
        }
    if exec_summary is not None:
        report["execution"] = exec_summary
        if exec_summary.get("failed"):
            report["overall_status"] = "FAIL"
    return report


# ── Fase 8: documentación (stub | doc-writer LLM) ───────────────────────────

def phase8_docs(state: MigrationGraphState) -> dict:
    ws, st, out = _paths(state)
    if state.get("stub_mode", True):
        stubs.stub_docs(st, out)
        return {"current_phase": 8, "notes": ["fase 8: docs generados (stub)"]}

    from sas_migrator.llm.phases import run_docs

    ok = run_docs(st, out, ws)
    if not ok:
        # Fallback al template para que los archivos existan; el item
        # needs_human ya quedó registrado y el gate 8 bloquea igual.
        stubs.stub_docs(st, out)
    note = "fase 8: docs redactados (doc-writer)" if ok else \
        "fase 8: docs template (doc-writer needs_human)"
    return {"current_phase": 8, "notes": [note]}


# ── Cierre ───────────────────────────────────────────────────────────────────

def finish(state: MigrationGraphState) -> dict:
    """Cierra el lote y dice, si corresponde, qué flujos quedan.

    ``done`` sigue significando "esta corrida llegó al final" — un lote que
    cerró bien no es una corrida bloqueada. Lo que no puede pasar en silencio
    es que queden flujos sin traducir: eso va en la nota, lo repite el CLI al
    terminar y lo lista ``status``.
    """
    st = Path(state["workspace"]) / "state"
    try:
        lote = batches.close_current(st)
        pendientes = batches.pending_flows(st, ignored=load_ignored_nodes(st))
    except batches.BatchesError as exc:
        # BatchesError existe precisamente para no degradar en silencio: un
        # archivo de lotes corrupto que terminara en "migración base completa"
        # sería el mismo agujero que ese error vino a tapar, un piso más
        # arriba. Se registra y el cierre lo dice — cualquier otra excepción
        # propaga: visible y reanudable, como el resto del grafo.
        from sas_migrator.core.utils.needs_human import record

        record(
            st, phase=9, task="batches", reason="batches_unreadable",
            detail=str(exc),
        )
        return {
            "current_phase": 9,
            "done": True,
            "notes": [
                "fase 9: el estado de lotes no se pudo leer — el cierre queda "
                f"en needs_human y la migración NO se da por terminada ({exc})"
            ],
        }

    if lote is None:
        return {"current_phase": 9, "done": True, "notes": ["fase 9: migración base completa"]}

    hecho = ", ".join(lote.labels) or f"{len(lote.pfd_ids)} flujo(s)"
    if not pendientes:
        return {
            "current_phase": 9,
            "done": True,
            "notes": [f"fase 9: lote {lote.number} cerrado ({hecho}); no quedan flujos"],
        }
    faltan = ", ".join(str(f.get("pfd_label") or f.get("pfd_id")) for f in pendientes)
    return {
        "current_phase": 9,
        "done": True,
        "notes": [
            f"fase 9: lote {lote.number} cerrado ({hecho}); "
            f"quedan {len(pendientes)} flujo(s) sin traducir: {faltan}"
        ],
    }
