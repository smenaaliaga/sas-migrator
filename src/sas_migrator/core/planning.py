#!/usr/bin/env python3
"""Assemble state/translation_plan.json deterministically from Phase 2-4 state.

The translation plan is ~90% a mechanical join over artifacts that already
reference nodes by id. Building it by hand (LLM) is slow and non-deterministic:
node ordering, notebook grouping, and improvement/preprocess assignment can
drift between runs. This script produces the full plan skeleton so the agent
only reviews strategy/notes and presents it to the user for approval (the
Phase 5 approval step is unchanged; user_approved stays false here).

Granularity: one TranslationTarget per non-ignored node (matching the Pydantic
model), grouped into notebooks by notebook_path. Notebooks are numbered per
in-scope Process Flow in flow_summary order: NB-NN_<notebook_slug>.ipynb.

Inputs (from --state-dir):
    required : flow_summary.json, nodes_index.json, migration_state.json
    optional : ignored_nodes.yaml, approved_improvements.yaml,
               preprocess_playbook.yaml, file_mapping.json, flow_graph.json
Loaders are tolerant of container shape (bare list / {key: list} / {id: obj}).

Usage:
    python .github/skills/sas-to-python/scripts/build_translation_plan.py --state-dir state/

Exit codes:
    0 = translation_plan.json written
    1 = a required input is missing
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

from sas_migrator.core import dataset_files, macro_params
from sas_migrator.core.utils.fsio import dump_json
from sas_migrator.core.utils.node_io import load_node, work_inputs

try:
    import yaml
except ImportError:  # yaml is a project dep; degrade gracefully for JSON-only inputs
    yaml = None


# ---------------------------------------------------------------------------
# Tolerant loading
# ---------------------------------------------------------------------------

def load_artifact(path: Path):
    """Load a JSON or YAML artifact, or None if it does not exist."""
    if not path.exists():
        return None
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() in (".yaml", ".yml"):
        if yaml is None:
            return None
        return yaml.safe_load(text)
    return json.loads(text)


def as_list(obj, *keys) -> list:
    """Extract a list from an artifact regardless of its container shape."""
    if obj is None:
        return []
    if isinstance(obj, list):
        return obj
    if isinstance(obj, dict):
        for k in keys:
            if isinstance(obj.get(k), list):
                return obj[k]
        vals = list(obj.values())
        if vals and all(isinstance(v, dict) for v in vals):
            return vals
    return []


def to_node_id(item) -> str:
    """Normalize a node reference (string id or dict) to a node id string."""
    if isinstance(item, str):
        return item
    if isinstance(item, dict):
        for k in ("node_id", "id", "nodeId"):
            if item.get(k):
                return str(item[k])
    return ""


# ---------------------------------------------------------------------------
# Build
# ---------------------------------------------------------------------------

# Estrategia de traducción por placement (Etapas 2-3: clasificador + entrevista
# B4b). El default replica la localidad que SAS tenía; `utility` es Python
# plano sin motor de datos; `ambiguous` sin resolver cae a pandas con un
# supuesto VISIBLE en el plan.
STRATEGY_BY_PLACEMENT = {
    "sql_passthrough": "sql_passthrough",
    "sql_pushdown": "sql_pushdown",
    "pandas": "pandas",
    "hybrid": "hybrid",
    "utility": "python",
    "ambiguous": "pandas",
}


def load_placement_overrides(state: Path) -> dict[str, str]:
    """node_id → placement desde placement_decisions.yaml (entrevista B4b)."""
    doc = load_artifact(state / "placement_decisions.yaml") or {}
    return {
        str(d["node_id"]): str(d["placement"])
        for d in doc.get("decisions", [])
        if isinstance(d, dict) and d.get("node_id") and d.get("placement")
    }


def effective_placement(node_meta: dict, overrides: dict[str, str]) -> str | None:
    """Placement efectivo de un nodo: override de B4b > clasificador."""
    nid = str(node_meta.get("id", ""))
    return overrides.get(nid) or node_meta.get("placement")


# Qué macro vars suben a la celda de parámetros y con qué valor: la regla vive
# en `core.macro_params` porque la comparten el planner, el `doctor` y la
# entrevista B4, y tres copias son tres respuestas que pueden divergir. Se
# re-exporta con el nombre histórico: lo importan por acá desde antes.
is_credential_macro = macro_params.is_credential_macro
declared_macro_values = macro_params.declared_values


def choose_strategy(placement: str | None, ambiguous_strategy: str = "pandas") -> str:
    """Estrategia de un placement. ``ambiguous_strategy`` es configurable
    (translation.ambiguous_strategy): el default pandas siempre EJECUTA, pero
    con ``default_target: sql`` falla hacia el lado caro — baja tablas de
    servidor enteras a memoria."""
    if (placement or "") == "ambiguous":
        return ambiguous_strategy or "pandas"
    return STRATEGY_BY_PLACEMENT.get(placement or "", "pandas")


QUERIES_NOTEBOOK_SLUG = "consultas_inspeccion"


def queries_notebook_nodes(
    state: Path, idx: dict, ignored: set[str], output_strategy: str
) -> set[str]:
    """Consultas de inspección que van al notebook aparte.

    Tres filtros, y el tercero es el que importa: una consulta que lee
    ``WORK.X`` depende del nodo que la produce, y ``WORK`` no sobrevive al
    notebook que lo creó. Moverla la rompería, así que se queda en el de su
    flujo aunque eso deje el criterio menos parejo — mejor disparejo que roto.

    Con ``output_strategy: single`` no hay a dónde separar: todo va al mismo
    archivo.
    """
    if output_strategy == "single":
        return set()
    apart: set[str] = set()
    for nid, meta in idx.items():
        if not meta.get("query_preview") or nid in ignored:
            continue
        node_doc = load_node(state / "nodes" / f"{nid}.json") or {}
        if not work_inputs(node_doc):
            apart.add(nid)
    return apart


# Statement con el que un nodo PRODUCE una tabla desde cero: `CREATE TABLE
# lib.t AS ...` de PROC SQL y `DATA lib.t;` del DATA step. Un INSERT, un
# UPDATE o un PROC APPEND escriben sobre algo que ya tiene que existir.
_KINDS_CREACION = ("sql_create", "data")
# Un DELETE FROM no lee la tabla: la modifica (ver parser.statements). Sin esta
# excepción, `CREATE TABLE TABLAS.SIFMI AS …; DELETE FROM TABLAS.SIFMI WHERE …`
# se leía a sí mismo y la tabla parecía preexistente.
_KIND_NO_ES_LECTURA = "sql_delete_from"


def created_tables(state: Path, targets: list[dict]) -> dict[str, list[str]]:
    """``node_id → tablas de librería que ESE nodo crea de cero``.

    Una tabla la crea el FLUJO —no es una base que ya exista— cuando el nodo
    que la produce la escribe con `CREATE TABLE`/`DATA lib.t` y NINGÚN nodo
    anterior (ni el suyo propio, en otro statement) la leyó. ``TABLAS.SIFMI``
    de Síntesis_M_CR18 es el caso: se arma del Excel en cada corrida, así que
    el notebook tiene que CREARLA (`to_sql(if_exists="replace")`) en vez de
    asumirla y hacerle `DELETE FROM` + append — que revienta la primera vez y
    deja al revisor creyendo que la tabla es un insumo.

    El orden importa y por eso se resuelve acá, con los targets ya ordenados
    por notebook y topo_order: la misma tabla puede ser creada en un flujo y
    ser insumo del siguiente (a `TABLAS.SIFMI` la leen dos notebooks después),
    y eso NO la vuelve preexistente — la recrea el flujo en cada corrida, que
    es exactamente lo que hacía el SAS.

    El catálogo de ``db_connections.yaml`` no sirve para decidirlo: se arma con
    los librefs que el código nombra, así que una tabla que el flujo crea
    figura ahí igual que una que existe de verdad.
    """
    from sas_migrator.core.parser.statements import parse_sas_code

    leidas: set[str] = set()
    creadas: dict[str, list[str]] = {}
    for target in targets:
        nid = str(target.get("node_id") or "")
        node_doc = load_node(state / "nodes" / f"{nid}.json") or {}
        parse = parse_sas_code(node_doc.get("code") or "")
        lee = {
            f"{r.libref}.{r.table}"
            for r in parse.inputs
            if r.statement_kind != _KIND_NO_ES_LECTURA
        }
        crea = {
            f"{r.libref}.{r.table}"
            for r in parse.outputs
            if r.statement_kind in _KINDS_CREACION
            and r.libref not in ("WORK", "&MACRO")
        }
        nuevas = sorted(t for t in crea if t not in leidas and t not in lee)
        if nuevas:
            creadas[nid] = nuevas
        leidas |= lee
    return creadas


def build(state: Path) -> dict:
    migration_state = load_artifact(state / "migration_state.json")
    flow_summary = load_artifact(state / "flow_summary.json")
    nodes_index = load_artifact(state / "nodes_index.json")

    missing = [name for name, val in (
        ("migration_state.json", migration_state),
        ("flow_summary.json", flow_summary),
        ("nodes_index.json", nodes_index),
    ) if val is None]
    if missing:
        raise FileNotFoundError(", ".join(missing))

    output_strategy = (migration_state or {}).get("output_strategy", "notebook-flow")

    # node_id -> index metadata
    idx = {n["id"]: n for n in as_list(nodes_index, "nodes")}

    # ignored nodes
    ignored = {to_node_id(x) for x in as_list(
        load_artifact(state / "ignored_nodes.yaml"),
        "ignored_nodes", "ignored", "nodes", "node_ids")}
    ignored.discard("")

    # improvements: node_id -> [M-xxx]; global_improvements for node-agnostic ones
    node_improvements: dict[str, list[str]] = {}
    global_improvements: list[str] = []
    for imp in as_list(load_artifact(state / "approved_improvements.yaml"),
                        "approved_improvements", "improvements", "approved"):
        if not isinstance(imp, dict):
            continue
        status = str(imp.get("status", "approved")).lower()
        if status not in ("approved", ""):
            continue
        imp_id = imp.get("id", "")
        affected = [to_node_id(x) for x in imp.get("affected_nodes", [])]
        affected = [a for a in affected if a]
        if not affected:
            global_improvements.append(imp_id)
        for nid in affected:
            node_improvements.setdefault(nid, []).append(imp_id)

    # file_mapping: node_id -> input files / reference csv (by role)
    node_inputs: dict[str, list[str]] = {}
    node_reference: dict[str, str] = {}
    filepath_to_node: dict[str, str] = {}
    for fm in as_list(load_artifact(state / "file_mapping.json"),
                      "file_mapping", "mappings", "files"):
        if not isinstance(fm, dict):
            continue
        nid = to_node_id(fm)
        fpath = fm.get("file_path", "")
        role = str(fm.get("role", "")).lower()
        if nid and fpath:
            filepath_to_node[fpath] = nid
            if role in ("input", "intermediate"):
                node_inputs.setdefault(nid, []).append(fpath)
            elif role == "output" and nid not in node_reference:
                node_reference[nid] = fpath

    # preprocess_playbook: step -> node (via its file_path -> file_mapping)
    node_preprocess: dict[str, list[str]] = {}
    for step in as_list(load_artifact(state / "preprocess_playbook.yaml"),
                        "preprocess_playbook", "steps", "playbook", "preprocess"):
        if not isinstance(step, dict):
            continue
        step_id = step.get("id", "")
        # A preprocess step has its OWN id (PP-xxx), so resolve its node via an
        # explicit node key or (the common case) its file_path through file_mapping.
        nid = ""
        for k in ("node_id", "node", "nodeId"):
            if step.get(k):
                nid = str(step[k])
                break
        if not nid:
            nid = filepath_to_node.get(step.get("file_path", ""), "")
        if nid and step_id:
            node_preprocess.setdefault(nid, []).append(step_id)

    # dependencies from the DAG edges (predecessors), non-ignored only
    predecessors: dict[str, list[str]] = {}
    flow_graph = load_artifact(state / "flow_graph.json")
    for e in as_list(flow_graph, "edges") if isinstance(flow_graph, dict) else []:
        s, t = e.get("source"), e.get("target")
        if s and t:
            predecessors.setdefault(t, []).append(s)

    # Variables macro por nodo: en SAS se resuelven fuera del .egp (autoexec,
    # prompts de EG, sesión). En Python no hay equivalente, así que suben a una
    # celda de parámetros del notebook en vez de quedar como literales pegados.
    # Los valores salen de las dos fuentes que hay —`run.macro_params` y lo que
    # el usuario dictó en la entrevista B4—, con la entrevista arriba: es lo
    # último que dijo. Las credenciales se filtran incluso si alguien las
    # declaró por error, que los dos archivos se commitean.
    from sas_migrator.core.config import load_project_config

    cfg = load_project_config(state.parent)
    macro_param_values = declared_macro_values(state, cfg.run.macro_params)

    # Logging por celda: decisión de la entrevista B5b (cell_logging.yaml).
    # Fallback a config solo para states legados sin el artefacto; el flujo
    # normal (entrevista o stub) siempre lo escribe.
    logging_doc = load_artifact(state / "cell_logging.yaml") or {}
    cell_logging = bool(
        (logging_doc.get("cell_logging") or {}).get(
            "enabled", cfg.translation.cell_logging
        )
    )

    # Estrategia de temporales: decisión B4d:temp-tables (o config). El plan
    # la transporta —global y por target relevante— para que traductor y
    # ensamblador no relean la entrevista.
    from sas_migrator.core.config import effective_temp_table_strategy

    temp_table_strategy = effective_temp_table_strategy(state.parent)
    placement_doc = load_artifact(state / "placement_decisions.yaml") or {}
    temp_overrides = {
        str(o.get("node_id")): str(o.get("strategy"))
        for o in placement_doc.get("temp_table_overrides", []) or []
        if o.get("node_id") and o.get("strategy")
    }
    # Decisión B4e ya resuelta: ruta del .sas7bdat → tabla de la base.
    ds_entries = dataset_files.entries(state)

    # ── assemble targets, grouped by in-scope flow ──────────────────────────
    flows = as_list(flow_summary, "flows")
    targets: list[dict] = []
    notebooks: list[str] = []
    nb_index = 0
    placement_overrides = load_placement_overrides(state)
    ambiguous_nodes: list[str] = []
    # Macro vars que van a quedar en `None` en la celda de parámetros: nadie
    # declaró su valor. Se juntan al armar los targets porque es ahí donde se
    # sabe qué nodos entran de verdad al plan. Van por grafía normalizada: el
    # `.egp` escribía `&MES` y `&Mes`, y como el ensamblador busca el valor sin
    # distinguir mayúsculas, declarar uno resuelve los dos — contarlos por
    # separado daría un supuesto más que el que anuncia el cierre.
    declared_lower = {str(k).lower() for k in macro_param_values}
    pending_macro: dict[str, str] = {}

    def make_target(nid: str, pfd_id: str, pfd_label: str, notebook_path: str) -> dict:
        meta = idx.get(nid, {})
        deps = sorted({d for d in predecessors.get(nid, []) if d not in ignored})
        placement = effective_placement({"id": nid, **meta}, placement_overrides)
        if placement == "ambiguous":
            ambiguous_nodes.append(nid)
        # output_tables: salidas calificadas no-WORK del nodo (vista v2) —
        # son las tablas que la cascada de validación compara contra
        # referencias SAS.
        node_doc = load_node(state / "nodes" / f"{nid}.json") or {}
        output_tables = sorted({
            str(o) for o in node_doc.get("outputs", [])
            if "." in str(o) and not str(o).upper().startswith("WORK.")
        })
        # Datasets del nodo (vista v2 del parser, ya calificados). Antes
        # quedaban [] "para la fase 6" — pero la fase 6 nunca los
        # resolvía: el traductor trabajaba a ciegas y los chequeos de
        # nombres declarados comparaban contra un conjunto vacío.
        input_datasets = sorted({str(i) for i in node_doc.get("inputs", [])})
        output_datasets = sorted({str(o) for o in node_doc.get("outputs", [])})
        # B4e: los `.sas7bdat` citados por ruta que el usuario declaró tablas.
        # El extractor los vio como archivos (corrió en la fase 1, antes de la
        # entrevista), así que si no se agregan acá el traductor recibe una
        # tabla que el plan no declara — y el chequeo de nombres la rechaza.
        ds_files = [e for e in ds_entries if nid in (e.get("node_ids") or [])]
        lecturas = [str(e["table"]) for e in ds_files if e.get("access") != "write"]
        escrituras = [
            str(e["table"]) for e in ds_files if e.get("access") in ("write", "both")
        ]
        input_datasets = sorted({*input_datasets, *lecturas})
        output_datasets = sorted({*output_datasets, *escrituras})
        output_tables = sorted({*output_tables, *escrituras})
        # Macro vars del código de ESTE nodo. Antes salían de
        # `analysis_evidence.json`, que es un recorte para leer (top 20
        # variables, 20 nodos de muestra): en un proyecto real `&Year` lo usan
        # 95 nodos y la muestra nombraba 20, así que 75 targets quedaban con
        # `macro_params: []` y `&Analista` no figuraba en ninguno. El traductor
        # recibía "este nodo no tiene parámetros" y resolvía el `&Year` como
        # podía —`Year = 2024`, `Year = YEAR`—, hasta que el chequeo de nombres
        # tiraba el nodo por undefined_name. Las credenciales quedan afuera:
        # su destino es os.environ, nunca la celda de parámetros.
        # Las que el propio nodo declara con `%LET` quedan afuera: su valor
        # está en el código, no en el entorno. Subirlas a la celda de
        # parámetros le pediría al proyecto un dato que el .egp ya tiene, y el
        # traductor —que sí las tiene que asignar— chocaría con el chequeo de
        # parámetros pisados.
        codigo = node_doc.get("code", "")
        node_macro_params = sorted(macro_params.macro_params_of_code(codigo))
        for v in node_macro_params:
            if v.lower() not in declared_lower:
                pending_macro.setdefault(v.lower(), v)
        target = {
            "node_id": nid,
            "node_label": meta.get("label", ""),
            "node_type": meta.get("node_type", ""),
            "pfd_id": pfd_id,
            "pfd_label": pfd_label,
            "strategy": choose_strategy(placement, cfg.translation.ambiguous_strategy),
            "placement": placement,
            "notebook_path": notebook_path,
            "input_datasets": input_datasets,
            "output_datasets": output_datasets,
            "input_dir": None,
            "input_files": node_inputs.get(nid, []),
            "output_files": [],
            "output_tables": output_tables,
            "reference_csv": node_reference.get(nid),
            "approved_improvements": node_improvements.get(nid, []),
            "preprocess_steps": node_preprocess.get(nid, []),
            "dependencies": deps,
            "macro_params": node_macro_params,
            # Opciones del PROC IMPORT leídas por el parser (hoja, rango,
            # formato): el traductor no las adivina del SAS crudo.
            "file_imports": meta.get("file_imports", []),
            "notes": "",
        }
        # Solo en los nodos que citan un .sas7bdat por ruta (misma regla
        # condicional que file_imports: presente en todos cambiaría el header
        # de TODOS los prompts). Es la traducción de la ruta a su tabla.
        if ds_files:
            target["dataset_file_tables"] = [
                {"path": str(e["path"]), "table": str(e["table"])} for e in ds_files
            ]
        # Veredicto POR BLOQUE del parser (Fase 2, recalculado tras B4b).
        # Viaja solo cuando el nodo es mixto: en uno homogéneo la strategy ya
        # dice todo, y un plan con segmentos en cada nodo duplicaría el índice.
        segs = meta.get("placement_segments") or []
        if len({s.get("placement") for s in segs if s.get("placement") != "utility"}) > 1:
            target["placement_segments"] = segs
        # Estrategia de temporales, solo donde aplica: nodo con datasets WORK
        # y estrategia con lado SQL. Presente en todos cambiaría el header de
        # TODOS los prompts de traducción (misma regla que file_imports).
        toca_work = any(
            str(d).upper().startswith("WORK.")
            for d in [*input_datasets, *output_datasets]
        )
        if toca_work and target["strategy"] in (
            "sql_pushdown", "sql_passthrough", "hybrid"
        ):
            target["temp_table_strategy"] = temp_overrides.get(
                nid, temp_table_strategy
            )
        return target

    # Consultas de inspección que sobrevivieron a la entrevista: van a un
    # notebook propio en vez de repartirse por los notebooks de sus flujos.
    # Solo las portables — una consulta que lee WORK.X depende de quien la
    # produce, y WORK muere con el notebook que lo creó.
    queries_apart = queries_notebook_nodes(state, idx, ignored, output_strategy)

    for flow in flows:
        if not flow.get("migratable_candidate", True):
            continue
        flow_nodes = [
            nid for nid in flow.get("node_ids", [])
            if nid not in ignored and nid not in queries_apart
        ]
        if not flow_nodes:
            continue

        nb_index += 1
        slug = flow.get("notebook_slug") or flow.get("pfd_id") or f"flow{nb_index}"
        # Convención única de rutas: relativas a la raíz del workspace con
        # prefijo output/ (igual que sas_python_mapping y la auditoría).
        if output_strategy == "single":
            notebook_path = "output/flow.ipynb"
        else:
            notebook_path = f"output/NB-{nb_index:02d}_{slug}.ipynb"
        if notebook_path not in notebooks:
            notebooks.append(notebook_path)

        # order this flow's nodes by their global topo_order
        flow_nodes.sort(key=lambda nid: idx.get(nid, {}).get("topo_order", 1_000_000))

        for nid in flow_nodes:
            targets.append(make_target(
                nid, flow.get("pfd_id", ""), flow.get("pfd_label", ""), notebook_path
            ))

    if queries_apart:
        # Al final y no intercalado: así la numeración NB-NN de los flujos no
        # se corre, y como no alimenta a nadie, correr último es lo correcto
        # (run_all ejecuta por orden alfabético del nombre).
        nb_index += 1
        notebook_path = f"output/NB-{nb_index:02d}_{QUERIES_NOTEBOOK_SLUG}.ipynb"
        notebooks.append(notebook_path)
        for nid in sorted(queries_apart, key=lambda n: idx.get(n, {}).get("topo_order", 1_000_000)):
            meta = idx.get(nid, {})
            targets.append(make_target(
                nid, meta.get("pfd_id", ""), meta.get("pfd_label", ""), notebook_path
            ))

    # Qué tablas de librería CREA el flujo (no las que ya existían en la base).
    # Va después de armar los targets porque el veredicto depende del ORDEN:
    # una tabla es creada si nadie la leyó antes del nodo que la produce.
    por_id = {t["node_id"]: t for t in targets}
    for nid, tablas in created_tables(state, targets).items():
        por_id[nid]["created_tables"] = tablas

    assumptions = [
        "Plan generado por build_translation_plan.py; el agente debe revisar strategy/notes y el usuario aprobar.",
        "strategy derivada del placement efectivo (clasificador + overrides de la entrevista B4b); utility → Python plano.",
        "output_tables = salidas calificadas no-WORK del nodo (vista v2); input/output_datasets = vista v2 del parser por nodo.",
    ]
    from sas_migrator.core.config import effective_default_target

    estrategia_amb = cfg.translation.ambiguous_strategy
    # El target EFECTIVO (la respuesta B4d gana sobre el config): con
    # execution_target=pandas el supuesto de costo no aplica.
    target_efectivo = effective_default_target(state.parent)
    for nid in ambiguous_nodes:
        costo = (
            " — OJO: si el libref resulta ser una base, esto baja la(s) "
            "tabla(s) del servidor enteras a memoria"
            if estrategia_amb == "pandas" and target_efectivo == "sql"
            else ""
        )
        assumptions.append(
            f"placement ambiguous sin resolver en {nid} → strategy "
            f"{estrategia_amb} (supuesto visible; resolver el prefijo en la "
            f"entrevista B4b o fijar translation.ambiguous_strategy){costo}"
        )
    # Una línea por macro var sin valor, no una que diga "hay macro vars": el
    # plan prometía "supuestos visibles" y no traía ninguno, mientras cada una
    # de estas es un `= None` distinto que aborta el notebook al ejecutarlo.
    for var in sorted(pending_macro.values(), key=str.lower):
        assumptions.append(
            f"&{var} sin valor declarado → la celda 'parameters' lo deja en None "
            "(declararlo en project_config.yaml → run.macro_params o en la entrevista B4)"
        )
    if flow_graph is None:
        assumptions.append("flow_graph.json ausente: 'dependencies' quedó vacío (correr build_indexes/extractor).")
    # De dónde salió la estrategia de temporales: decisión visible, no magia.
    origen_tmp = (
        "entrevista B4d"
        if str(placement_doc.get("temp_table_strategy") or "")
        else "default de config (translation.temp_table_strategy)"
    )
    assumptions.append(
        f"temp_table_strategy={temp_table_strategy} ({origen_tmp}): los WORK "
        "que nacen de la base "
        + (
            "se materializan como #tmp en la conexión de sesión del notebook"
            if temp_table_strategy == "session_sql"
            else "bajan a DataFrame y el SQL posterior inlinea la fuente"
        )
        + (f"; overrides por nodo: {len(temp_overrides)}" if temp_overrides else "")
    )

    return {
        "project_name": (migration_state or {}).get("project_name", ""),
        "egp_file": (migration_state or {}).get("egp_file", ""),
        "output_strategy": output_strategy,
        "generated_at": datetime.now(UTC).isoformat(),
        "targets": targets,
        # Valores declarados para las macro vars (project_config.yaml → run).
        # El plan los transporta para que el ensamblador escriba la celda de
        # parámetros sin volver a leer config.
        "macro_param_values": macro_param_values,
        # Decisión B5b: el plan la transporta para que traductor y ensamblador
        # no relean config ni la entrevista.
        "cell_logging": cell_logging,
        # Decisión B4d:temp-tables (global; los targets relevantes llevan la
        # suya, con override por nodo ya resuelto).
        "temp_table_strategy": temp_table_strategy,
        "ignored_nodes": sorted(ignored),
        "global_improvements": global_improvements,
        "assumptions": assumptions,
        "user_approved": False,
    }


# Claves que cambian sin que el plan cambie: `generated_at` es un reloj, y
# `user_approved` lo escribe la aprobación DESPUÉS de construirlo. Compararlas
# haría "distinto" a todo plan ya aprobado.
VOLATILE_KEYS = ("generated_at", "user_approved")


def _same_plan(a: dict, b: dict) -> bool:
    return {k: v for k, v in a.items() if k not in VOLATILE_KEYS} == {
        k: v for k, v in b.items() if k not in VOLATILE_KEYS
    }


def sync(state: Path) -> bool:
    """Deja ``translation_plan.json`` al día con las decisiones de la fase 4.

    Devuelve True si lo (re)escribió. Reescribirlo baja ``user_approved`` a
    false a propósito: lo que el usuario aprobó era otro plan.

    Existe porque el plan no se puede escribir ni siempre ni una sola vez. Si
    se reescribe en cada re-ejecución del nodo (el de la fase 5 se re-ejecuta
    al reanudar tras el interrupt de aprobación) borra la aprobación recién
    dada y el pipeline no avanza nunca. Si solo se escribe cuando el archivo
    falta, un ``rewind --phase 4`` que cambia exclusiones deja un plan viejo
    que contradice ``ignored_nodes.yaml``, y el gate 5 bloquea con "N nodo(s)
    fuera del alcance" sin forma de salir. Comparar contra un build fresco
    resuelve las dos: cambió → se reescribe y se vuelve a aprobar; no cambió →
    el archivo (y su aprobación) quedan intactos.
    """
    fresh = build(state)
    current = load_artifact(state / "translation_plan.json")
    if isinstance(current, dict) and _same_plan(current, fresh):
        return False
    dump_json(state / "translation_plan.json", fresh)
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="Build translation_plan.json from state")
    parser.add_argument("--state-dir", default="state", help="State directory (default: state)")
    args = parser.parse_args()

    state = Path(args.state_dir)
    try:
        plan = build(state)
    except FileNotFoundError as e:
        print(f"ERROR: faltan insumos requeridos: {e}", file=sys.stderr)
        return 1

    out = state / "translation_plan.json"
    dump_json(out, plan)

    n_nb = len({t["notebook_path"] for t in plan["targets"]})
    n_imp = sum(len(t["approved_improvements"]) for t in plan["targets"]) + len(plan["global_improvements"])
    print(f"OK translation_plan.json: {len(plan['targets'])} targets en {n_nb} notebooks, "
          f"{len(plan['ignored_nodes'])} nodos ignorados, {n_imp} mejoras asignadas -> {out}")
    print("  Revisa strategy/notes y presenta el plan al usuario para aprobación (user_approved=false).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
