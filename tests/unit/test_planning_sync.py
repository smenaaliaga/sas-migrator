"""planning.sync: el plan se reescribe cuando las decisiones cambiaron, y solo
entonces.

El caso real: `rewind --phase 4` para excluir 3 consultas, la fase 5 conservó el
plan viejo "porque el archivo ya existía", y el gate 5 quedó bloqueado con
"3 nodo(s) fuera del alcance" sin forma de salir.
"""

from __future__ import annotations

import json
from pathlib import Path

import yaml

from sas_migrator.core import planning
from sas_migrator.core.utils.fsio import load_json


def _state(tmp_path: Path, node_ids: list[str]) -> Path:
    state = tmp_path / "state"
    state.mkdir()
    (state / "migration_state.json").write_text(
        json.dumps({"project_name": "demo", "egp_file": "demo.egp",
                    "output_strategy": "notebook-flow"}),
        encoding="utf-8",
    )
    (state / "flow_summary.json").write_text(
        json.dumps({"flows": [{
            "pfd_id": "PFD-1", "pfd_label": "Flujo", "migratable_candidate": True,
            "node_count": len(node_ids), "node_ids": node_ids, "notebook_slug": "flujo",
        }]}),
        encoding="utf-8",
    )
    (state / "nodes_index.json").write_text(
        json.dumps({"nodes": [
            {"id": nid, "label": nid, "node_type": "PROC_SQL", "topo_order": i,
             "placement": "pandas"}
            for i, nid in enumerate(node_ids)
        ]}),
        encoding="utf-8",
    )
    return state


def _approve(state: Path) -> None:
    path = state / "translation_plan.json"
    plan = load_json(path)
    plan["user_approved"] = True
    path.write_text(json.dumps(plan), encoding="utf-8")


def test_sync_escribe_el_plan_que_falta(tmp_path: Path) -> None:
    state = _state(tmp_path, ["A", "B"])

    assert planning.sync(state) is True
    plan = load_json(state / "translation_plan.json")
    assert [t["node_id"] for t in plan["targets"]] == ["A", "B"]
    assert plan["user_approved"] is False


def test_sync_no_pisa_la_aprobacion_al_re_ejecutarse(tmp_path: Path) -> None:
    """El nodo de la fase 5 se re-ejecuta al reanudar tras el interrupt: si
    reconstruyera siempre, borraría el user_approved recién escrito y el
    pipeline no avanzaría nunca."""
    state = _state(tmp_path, ["A", "B"])
    planning.sync(state)
    _approve(state)

    assert planning.sync(state) is False
    assert load_json(state / "translation_plan.json")["user_approved"] is True


def test_sync_reconstruye_cuando_cambian_las_exclusiones(tmp_path: Path) -> None:
    state = _state(tmp_path, ["A", "B"])
    planning.sync(state)
    _approve(state)

    # Lo que hace un `rewind --phase 4`: la fase 4 reescribe sus decisiones.
    (state / "ignored_nodes.yaml").write_text(
        yaml.safe_dump({"ignored_nodes": ["B"]}), encoding="utf-8"
    )

    assert planning.sync(state) is True
    plan = load_json(state / "translation_plan.json")
    assert [t["node_id"] for t in plan["targets"]] == ["A"]
    assert plan["ignored_nodes"] == ["B"]
    # Aprobar de nuevo no es un trámite: el plan que se aprobó ya no es este.
    assert plan["user_approved"] is False


def test_las_macro_vars_salen_del_codigo_del_nodo_no_de_la_evidencia(
    tmp_path: Path,
) -> None:
    """`analysis_evidence.json` es un recorte para leer: las 20 macro vars más
    frecuentes, con 20 nodos de muestra cada una. Derivar de ahí qué parámetros
    tiene un nodo dejaba `macro_params: []` en 75 de los 95 nodos que usaban
    `&Year`, y `&Analista` no figuraba en ninguno: el traductor recibía "este
    nodo no tiene parámetros" y resolvía el `&Year` como podía."""
    from sas_migrator.core.utils.node_io import dump_node

    ids = [f"N{i:02d}" for i in range(25)]
    state = _state(tmp_path, ids)
    (state / "nodes").mkdir()
    for nid in ids:
        dump_node(state / "nodes" / f"{nid}.json", {"id": nid, "code": "WHERE ANIO=&Year;"})
    dump_node(state / "nodes" / f"{ids[-1]}.json", {
        "id": ids[-1],
        # La credencial se detecta pero NO es un parámetro: va a os.environ.
        "code": 'WHERE ANIO=&Year AND A="&Analista"; SERVERPASS="&Password_PASSWORD";',
    })
    # La evidencia nombra tres nodos de los 25: si el planner la leyera, los
    # otros 22 quedarían sin parámetros.
    (state / "analysis_evidence.json").write_text(
        json.dumps({"macro_variables": [
            {"variable": "Year", "node_count": 25, "node_ids_sample": ids[:3]}
        ]}),
        encoding="utf-8",
    )

    planning.sync(state)
    targets = {t["node_id"]: t for t in load_json(state / "translation_plan.json")["targets"]}

    assert [t["macro_params"] for t in targets.values()].count(["Year"]) == 24
    assert targets[ids[-1]]["macro_params"] == ["Analista", "Year"]
    assert not any(
        "Password" in v for t in targets.values() for v in t["macro_params"]
    ), "una credencial nunca sube a la celda de parámetros"


def test_el_plan_reconstruido_pasa_el_gate_5(tmp_path: Path) -> None:
    """Cierre del bug: con el plan viejo el gate 5 reporta nodos "fuera del
    alcance"; con el plan sincronizado, no."""
    from sas_migrator.core.utils.schema_validation import _phase5_errors

    state = _state(tmp_path, ["A", "B"])
    planning.sync(state)
    (state / "ignored_nodes.yaml").write_text(
        yaml.safe_dump({"ignored_nodes": ["B"]}), encoding="utf-8"
    )
    assert any("fuera del alcance" in e for e in _phase5_errors(state))

    planning.sync(state)
    _approve(state)
    assert _phase5_errors(state) == []
