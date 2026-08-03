"""Lecturas del workspace para el tablero (`status`) — sin tragar errores.

Cada lector devuelve ``(dato, problemas)``. Un artefacto ilegible no puede
volverse "no hay datos" en silencio: el tablero mentía por omisión justo
cuando algo se había roto — un ``translation_batches.yaml`` corrupto se veía
como «este workspace no usa lotes» mientras el gate 4 bloqueaba por él. Los
extras no instalados (llm) NO son problemas: son capacidades ausentes.
"""

from __future__ import annotations

import json
from pathlib import Path


def needs_human_items(state_dir: Path) -> tuple[list, list[str]]:
    from sas_migrator.core.utils.needs_human import unresolved

    try:
        return unresolved(state_dir), []
    except Exception as exc:
        return [], [f"needs_human.yaml ilegible: {exc}"]


def trace_summary(state_dir: Path) -> tuple[dict, list[str]]:
    vacio = {"calls": 0, "by_task": {}}
    try:
        from sas_migrator.llm.trace import summarize
    except ImportError:
        return vacio, []
    try:
        return summarize(state_dir), []
    except Exception as exc:
        return vacio, [f"llm_trace.jsonl ilegible: {exc}"]


def cost_summary(state_dir: Path) -> tuple[dict, list[str]]:
    try:
        from sas_migrator.llm.costs import run_totals
    except ImportError:
        return {}, []
    try:
        from sas_migrator.core.config import load_project_config

        overrides = load_project_config(state_dir.parent).llm.prices
        return run_totals(state_dir, overrides), []
    except Exception as exc:
        return {}, [f"costos ilegibles (trace o config): {exc}"]


def ignored_nodes(state_dir: Path) -> tuple[set[str], list[str]]:
    from sas_migrator.core.audit import load_ignored_nodes

    try:
        return load_ignored_nodes(state_dir), []
    except Exception as exc:
        return set(), [f"ignored_nodes.yaml ilegible: {exc}"]


def batches_summary(state_dir: Path) -> tuple[dict, list[str]]:
    """Lotes cerrados, lote en curso y flujos pendientes.

    Vacío si el workspace no usa lotes; ilegible se DECLARA — es exactamente
    el archivo por el que el gate 4 bloquea.
    """
    from sas_migrator.core import batches

    try:
        doc = batches.load(state_dir)
    except Exception as exc:
        return {}, [f"translation_batches.yaml ilegible: {exc}"]
    if doc is None:
        return {}, []
    problemas: list[str] = []
    ignorados, prob = ignored_nodes(state_dir)
    problemas.extend(prob)
    try:
        pendientes = batches.pending_flows(state_dir, ignored=ignorados)
    except Exception as exc:
        pendientes = []
        problemas.append(f"flujos pendientes ilegibles: {exc}")
    resumen = {
        "closed": [
            {"number": b.number, "flows": b.labels or b.pfd_ids}
            for b in doc.batches
            if b.status == "closed"
        ],
        "current": next(
            (
                {"number": b.number, "flows": b.labels or b.pfd_ids}
                for b in doc.batches
                if b.status == "open"
            ),
            None,
        ),
        "pending_flows": [
            {
                "pfd_id": f.get("pfd_id"),
                "label": f.get("pfd_label") or f.get("pfd_id"),
                "nodes": f.get("node_count", 0),
            }
            for f in pendientes
        ],
    }
    return resumen, problemas


def decisions_summary(state_dir: Path) -> tuple[list[tuple[str, str]], list[str]]:
    """Las decisiones humanas registradas, en una línea cada una.

    Antes solo se veía la tarjeta PENDIENTE (`status`); lo ya decidido vivía
    repartido en ocho YAML y la única vista consolidada era DECISIONS.md — que
    recién existe en la fase 8.
    """
    from sas_migrator.core.utils.fsio import load_yaml

    filas: list[tuple[str, str]] = []
    problemas: list[str] = []

    def _carga(nombre: str):
        path = state_dir / nombre
        if not path.exists():
            return None
        try:
            return load_yaml(path)
        except Exception as exc:
            problemas.append(f"{nombre} ilegible: {exc}")
            return None

    doc = _carga("ignored_nodes.yaml")
    if doc is not None:
        ids = [str(n) for n in (doc.get("ignored_nodes") or [])]
        detalle = f"{len(ids)} nodo(s) excluido(s)"
        if ids:
            detalle += ": " + ", ".join(ids[:5]) + ("…" if len(ids) > 5 else "")
        filas.append(("Alcance", detalle))

    doc = _carga("translation_batches.yaml")
    if doc is not None:
        lotes = doc.get("batches") or []
        cerrados = [b for b in lotes if b.get("status") == "closed"]
        abiertos = [b for b in lotes if b.get("status") == "open"]
        detalle = f"{len(cerrados)} lote(s) cerrado(s)"
        if abiertos:
            detalle += f" · lote {abiertos[0].get('number')} en curso"
        filas.append(("Lotes", detalle))

    doc = _carga("placement_decisions.yaml")
    if doc is not None:
        partes = []
        if doc.get("confirmed_prefixes"):
            partes.append("BD: " + ", ".join(map(str, doc["confirmed_prefixes"])))
        if doc.get("excel_prefixes"):
            partes.append("Excel: " + ", ".join(map(str, doc["excel_prefixes"])))
        if doc.get("noise_prefixes"):
            partes.append("archivos: " + ", ".join(map(str, doc["noise_prefixes"])))
        filas.append(("Prefijos", " · ".join(partes) or "sin resoluciones"))

    doc = _carga("db_connections.yaml")
    if doc is not None:
        conns = doc.get("connections") or []
        detalle = " · ".join(
            f"{c.get('alias')}→{c.get('database')}"
            + (" (supuesta)" if c.get("assumed") else "")
            for c in conns
        )
        filas.append(("Conexiones BD", detalle or "ninguna"))

    doc = _carga("api_connections.yaml")
    if doc is not None:
        conns = doc.get("connections") or []
        detalle = " · ".join(
            f"{c.get('host')} ({c.get('mode')})" for c in conns
        )
        filas.append(("Conexiones API", detalle or "ninguna"))

    doc = _carga("macro_params.yaml")
    if doc is not None:
        valores = doc.get("values") or doc.get("macro_params") or {}
        detalle = ", ".join(f"{k}={v}" for k, v in list(valores.items())[:8])
        filas.append(("Macro params", detalle or "sin valores dictados"))

    doc = _carga("cell_logging.yaml")
    if doc is not None:
        enabled = bool((doc.get("cell_logging") or {}).get("enabled"))
        filas.append(("Logging por celda", "sí" if enabled else "no"))

    doc = _carga("approved_improvements.yaml")
    if doc is not None:
        por_status: dict[str, int] = {}
        for i in doc.get("improvements") or []:
            s = str(i.get("status", "?"))
            por_status[s] = por_status.get(s, 0) + 1
        detalle = " · ".join(f"{k} {v}" for k, v in sorted(por_status.items()))
        filas.append(("Mejoras M-xxx", detalle or "ninguna"))

    plan = state_dir / "translation_plan.json"
    if plan.exists():
        try:
            doc = json.loads(plan.read_text(encoding="utf-8"))
            filas.append(
                ("Plan", "aprobado" if doc.get("user_approved") else "SIN aprobar")
            )
        except Exception as exc:
            problemas.append(f"translation_plan.json ilegible: {exc}")

    return filas, problemas


def confidence_summary(state_dir: Path) -> tuple[dict, list[str]]:
    """Distribución de confianza + veredictos del verificador."""
    out: dict = {}
    problemas: list[str] = []

    path = state_dir / "sas_python_mapping.json"
    if path.exists():
        try:
            mapping = json.loads(path.read_text(encoding="utf-8"))
            dist: dict[str, int] = {}
            for m in mapping.get("mappings", []):
                c = str(m.get("confidence", "?"))
                dist[c] = dist.get(c, 0) + 1
            if dist:
                out["confidence"] = dist
        except Exception as exc:
            problemas.append(f"sas_python_mapping.json ilegible: {exc}")

    path = state_dir / "translation_review.json"
    if path.exists():
        try:
            reviews = json.loads(path.read_text(encoding="utf-8")).get("reviews", [])
            verdicts: dict[str, int] = {}
            for r in reviews:
                v = str(r.get("verdict", "?"))
                verdicts[v] = verdicts.get(v, 0) + 1
            if verdicts:
                out["verify"] = verdicts
        except Exception as exc:
            problemas.append(f"translation_review.json ilegible: {exc}")

    return out, problemas
