"""Schema validation utilities — validate artifacts against JSON Schema, check phase gates."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import jsonschema
import yaml

SCHEMAS_DIR = Path(__file__).resolve().parents[2] / "schemas"


def load_schema(schema_name: str) -> dict:
    """Load a JSON Schema file by name (without extension)."""
    path = SCHEMAS_DIR / f"{schema_name}.schema.json"
    if not path.exists():
        raise FileNotFoundError(f"Schema not found: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def validate_artifact(data: dict | list, schema_name: str) -> list[str]:
    """Validate a dict or list against a named JSON Schema. Returns list of error messages (empty = valid).
    
    If data is a list, validates each item against the schema and returns errors for any invalid items.
    If data is a dict but looks like a wrapper (has a list under a common key), validates the list items.
    """
    schema = load_schema(schema_name)
    validator = jsonschema.Draft202012Validator(schema)

    if isinstance(data, list):
        # Validate ALL items (un elemento malformado en la posición N debe
        # fallar el gate igual que en la 1). El cap aplica solo al reporte.
        errors: list[str] = []
        for i, item in enumerate(data):
            for e in validator.iter_errors(item):
                errors.append(f"[item {i}] {e.message}")
                if len(errors) >= 20:
                    errors.append(
                        f"... (más errores omitidos del reporte; se validaron los {len(data)} items)"
                    )
                    return errors
        return errors

    # Algunos artefactos se guardan como wrappers YAML/JSON sobre listas de items.
    collection_keys_by_schema = {
        "code_smells": ("smells", "code_smells", "items"),
        "file_mapping": ("mappings", "files", "items"),
        "improvements": ("improvements", "approved", "items"),
        "lineage": ("lineage", "entries", "items"),
        "profile_report": ("profiles", "items"),
    }
    for key in collection_keys_by_schema.get(schema_name, ()):
        if key in data and isinstance(data[key], list):
            return validate_artifact(data[key], schema_name)

    return [e.message for e in validator.iter_errors(data)]


def validate_artifact_file(artifact_path: str | Path, schema_name: str) -> list[str]:
    """Validate a JSON or YAML file on disk against a named JSON Schema.

    Un artefacto ilegible (JSON truncado por un kill, YAML editado a mano con
    un typo, encoding roto) es un GATE BLOQUEADO con motivo legible — nunca
    una excepción sin manejar: el gate existe justamente para contar qué está
    mal. Contrastar con ``_load_any``, que devuelve None a propósito porque
    sus consumidores (chequeos de sustancia) tratan "ilegible" como "sin
    contenido".
    """
    path = Path(artifact_path)
    if not path.exists():
        return [f"Artifact file not found: {path}"]
    try:
        text = path.read_text(encoding="utf-8")
        if path.suffix.lower() in (".yaml", ".yml"):
            data = yaml.safe_load(text)
        else:
            data = json.loads(text)
    except (json.JSONDecodeError, yaml.YAMLError, UnicodeDecodeError, OSError) as exc:
        return [
            f"{path.name}: archivo ilegible ({exc.__class__.__name__}: {exc}) — "
            "puede haber quedado truncado por un corte; regenerá la fase o "
            "restaurá el artefacto"
        ]
    return validate_artifact(data, schema_name)


# ── Gate definitions ────────────────────────────────────────────────────────

# Maps phase number → list of (artifact_file_relative_to_state, schema_name)
GATE_REQUIREMENTS: dict[int, list[tuple[str, str]]] = {
    0: [("intake.json", "intake")],
    1: [("initial_interview.yaml", "interview")],
    2: [
        ("flow_graph.json", "flow_graph"),
        ("flow_summary.json", "flow_summary"),
        ("extraction_residue.json", "extraction_residue"),
        ("lineage.json", "lineage"),
        ("code_smells.json", "code_smells"),
        ("improvements_proposed.yaml", "improvements"),
    ],
    3: [
        ("profile_report.json", "profile_report"),
        ("file_mapping.json", "file_mapping"),
    ],
    4: [
        ("post_analysis_interview.yaml", "interview"),
        ("approved_improvements.yaml", "improvements"),
    ],
    5: [("translation_plan.json", "translation_plan")],
    6: [("sas_python_mapping.json", "sas_python_mapping")],
    7: [
        ("validation_report.json", "validation_report"),
        ("node_translation_audit.json", "node_translation_audit"),
    ],
    8: [],  # documentation — no schema gate
}


def _load_any(path: Path) -> Any:
    """Carga JSON o YAML de disco; None si no existe o es ilegible.

    La asimetría con ``validate_artifact_file`` es deliberada: los chequeos de
    sustancia usan esto para artefactos OPCIONALES (si no se puede leer, el
    chequeo que dependía de él no corre); la validación de schema, en cambio,
    reporta el archivo ilegible como error de gate.
    """
    if not path.exists():
        return None
    try:
        text = path.read_text(encoding="utf-8")
        if path.suffix.lower() in (".yaml", ".yml"):
            return yaml.safe_load(text)
        return json.loads(text)
    except Exception:
        return None


def _collect_node_ids(value: Any) -> set[str]:
    """IDs de nodo desde formas tolerantes: lista de str, lista de dicts, o
    wrapper con claves conocidas (ignored_nodes/ignored/nodes/node_ids)."""
    ids: set[str] = set()
    if isinstance(value, dict):
        for key in ("ignored_nodes", "ignored", "nodes", "node_ids"):
            if isinstance(value.get(key), list):
                return _collect_node_ids(value[key])
        return ids
    if isinstance(value, list):
        for item in value:
            if isinstance(item, str) and item.strip():
                ids.add(item.strip())
            elif isinstance(item, dict):
                node_id = str(item.get("node_id") or item.get("id") or "").strip()
                if node_id:
                    ids.add(node_id)
    return ids


def _ignored_node_ids(state_path: Path) -> set[str]:
    """Exclusiones del usuario: ignored_nodes.yaml ∪ translation_plan.ignored_nodes."""
    ignored = _collect_node_ids(_load_any(state_path / "ignored_nodes.yaml"))
    plan = _load_any(state_path / "translation_plan.json")
    if isinstance(plan, dict):
        ignored |= _collect_node_ids(plan.get("ignored_nodes", []))
    return ignored


def _phase2_completeness_errors(state_path: Path) -> list[str]:
    """Gate 2: el análisis debe cubrir el .egp completo, no solo existir."""
    errors: list[str] = []

    graph = _load_any(state_path / "flow_graph.json")
    graph_node_ids = {
        str(n.get("id", "")) for n in (graph or {}).get("nodes", []) if n.get("id")
    }

    nodes_dir = state_path / "nodes"
    node_files = {p.stem for p in nodes_dir.glob("*.json")} if nodes_dir.exists() else set()
    if not node_files:
        errors.append("state/nodes/ is empty or missing — no node files persisted")
    elif graph_node_ids != node_files:
        missing = sorted(graph_node_ids - node_files)[:10]
        extra = sorted(node_files - graph_node_ids)[:10]
        errors.append(
            "flow_graph nodes and state/nodes/ files do not match "
            f"(sin archivo: {missing or 'ninguno'}; sin nodo en el grafo: {extra or 'ninguno'})"
        )

    summary = _load_any(state_path / "flow_summary.json")
    if isinstance(summary, dict) and int(summary.get("migratable_flows", 0)) < 1:
        errors.append("flow_summary.json reports 0 migratable flows")

    residue = _load_any(state_path / "extraction_residue.json")
    if isinstance(residue, dict):
        unexplained = int(residue.get("unexplained_count", 0))
        if unexplained > 0:
            errors.append(
                f"extraction_residue.json reports {unexplained} unexplained item(s) — "
                "código o topología del .egp sin capturar (ver orphan_code_entries/"
                "unmaterialized_tasks/dropped_edges/warnings)"
            )

    progress = _load_any(state_path / "analysis_progress.json")
    if progress is None:
        errors.append(
            "Missing artifact: analysis_progress.json (correr analysis_ledger.py init "
            "y completar la revisión nodo por nodo)"
        )
    else:
        entries = progress.get("nodes", progress if isinstance(progress, list) else [])
        # El id solo obliga a cruzar con nodes_index a mano para saber QUÉ nodo
        # quedó afuera y por qué flujo hay que volver — el mismo formato que usa
        # `analysis_ledger.py status`.
        pending = []
        flujos = []
        for e in entries:
            if e.get("status") == "reviewed":
                continue
            node_id = str(e.get("node_id", ""))
            label = str(e.get("node_label") or "").strip()
            flujo = str(e.get("batch") or "").strip()
            pending.append(f"{label} ({node_id})" if label else node_id)
            if flujo and flujo not in flujos:
                flujos.append(flujo)
        if pending:
            errors.append(
                f"analysis_progress.json has {len(pending)} node(s) pending review "
                f"(ej: {pending[:5]}) — rehacer su(s) flujo(s) con "
                f"`sas-migrator rewind -p 2 -n {' -n '.join(flujos[:5]) or '<pfd_id>'}`"
            )

    errors.extend(_phase2_substance_errors(state_path))
    return errors


# Un análisis puede estar "completo" por conteo y vacío de contenido: nodos sin
# clasificar, flujos sin descripción, notas de review copiadas entre nodos y
# categorías declaradas limpias contra la evidencia. Estos chequeos existen
# porque el gate anterior pasaba en todos esos casos.
_BOILERPLATE_REVIEW_RATIO = 0.5


def _phase2_substance_errors(state_path: Path) -> list[str]:
    """Gate 2: el análisis debe tener contenido, no solo artefactos presentes."""
    errors: list[str] = []

    # ── Clasificación determinista presente en cada nodo ────────────────
    nodes_dir = state_path / "nodes"
    unclassified: list[str] = []
    if nodes_dir.exists():
        for node_path in sorted(nodes_dir.glob("*.json")):
            node = _load_any(node_path)
            if not isinstance(node, dict):
                continue
            meta = node.get("metadata") or {}
            if not isinstance(meta, dict) or not meta.get("classification"):
                unclassified.append(node_path.stem)
    if unclassified:
        errors.append(
            f"{len(unclassified)} node(s) sin metadata.classification "
            f"(ej: {unclassified[:5]}) — correr generate_analysis.py; si el .egp "
            "se re-extrajo después del análisis, hay que rehacerlo"
        )

    # ── Descripciones de negocio en los flujos migrables ────────────────
    summary = _load_any(state_path / "flow_summary.json")
    if isinstance(summary, dict):
        undescribed = [
            str(f.get("pfd_id", ""))
            for f in summary.get("flows", [])
            if isinstance(f, dict)
            and f.get("migratable_candidate")
            and not str(f.get("description") or "").strip()
        ]
        if undescribed:
            errors.append(
                f"{len(undescribed)} flujo(s) migrable(s) sin `description` en "
                f"flow_summary.json (ej: {undescribed[:5]}) — el code-analyst debe "
                "redactarla; la Fase 4 la presenta al usuario para elegir alcance"
            )

    # ── Notas de review con contenido propio, no plantilla repetida ──────
    reviews_dir = state_path / "analysis_reviews"
    if reviews_dir.exists():
        notes: list[str] = []
        for review_path in sorted(reviews_dir.glob("*.json")):
            review = _load_any(review_path)
            if not isinstance(review, dict):
                continue
            for item in review.get("reviews", []):
                if isinstance(item, dict):
                    note = str(item.get("note") or "").strip()
                    if note:
                        notes.append(note)
        if notes:
            distinct_ratio = len(set(notes)) / len(notes)
            if distinct_ratio < _BOILERPLATE_REVIEW_RATIO:
                errors.append(
                    f"analysis_reviews/: solo {len(set(notes))} nota(s) distinta(s) "
                    f"entre {len(notes)} — las revisiones son plantilla repetida, no "
                    "criterio por nodo. Cada nodo necesita propósito y riesgo propios"
                )

    # ── category_scan_summary coherente con la evidencia de smells ───────
    proposed = _load_any(state_path / "improvements_proposed.yaml")
    smells_doc = _load_any(state_path / "code_smells.json")
    if isinstance(proposed, dict) and isinstance(smells_doc, dict):
        scan = proposed.get("category_scan_summary") or {}
        smells = smells_doc.get("smells") or []
        categories_with_evidence = {
            str(s.get("category", "")).strip().lower()
            for s in smells
            if isinstance(s, dict) and s.get("category")
        }
        carded = {
            str(i.get("category", "")).strip().lower()
            for i in (proposed.get("improvements") or [])
            if isinstance(i, dict) and i.get("category")
        }
        contradictions = sorted(
            cat
            for cat, verdict in scan.items()
            if isinstance(verdict, str)
            and "no improvements" in verdict.lower()
            and str(cat).strip().lower() in categories_with_evidence
            and str(cat).strip().lower() not in carded
        )
        if contradictions:
            counts = {
                cat: sum(
                    1
                    for s in smells
                    if str(s.get("category", "")).strip().lower() == cat
                )
                for cat in contradictions
            }
            errors.append(
                "category_scan_summary declara 'No improvements found' en "
                f"categorías con evidencia en code_smells.json: {counts} — o se "
                "redacta una ficha M-xxx, o se justifica por qué los smells no "
                "ameritan mejora"
            )

    return errors


def _phase3_errors(state_path: Path) -> list[str]:
    """Gate 3: column_mapping es exigible cuando hubo archivos perfilados."""
    profile = _load_any(state_path / "profile_report.json")
    profiles = (
        profile if isinstance(profile, list) else (profile or {}).get("profiles", [])
    )
    if profiles and not (state_path / "column_mapping.yaml").exists():
        return [
            "Missing artifact: column_mapping.yaml (hay archivos perfilados; el escape "
            "solo aplica cuando profile_report.json no registra ninguno)"
        ]
    return []


def _batch_scope(state_path: Path) -> set[str] | None:
    """Nodos del lote en curso, o None si el workspace no usa lotes.

    Un gate no puede crashear: si el archivo de lotes está corrupto se degrada
    a "sin lotes" y el error lo reporta la fase, que sí puede fallar fuerte.
    """
    from sas_migrator.core import batches

    try:
        return batches.in_scope_node_ids(state_path)
    except Exception:
        return None


def _phase4_errors(state_path: Path) -> list[str]:
    """Gate 4: alcance registrado y toda mejora M-xxx con decisión explícita."""
    errors: list[str] = []

    if (state_path / "stop_requested.yaml").exists():
        # El usuario eligió «No, detener aquí» en el cierre de la entrevista.
        # Antes la opción no hacía nada; ahora el gate corta con sus
        # decisiones ya persistidas, y `resume` limpia el marcador y sigue.
        errors.append(
            "Detenido a pedido del usuario en el cierre de la entrevista. "
            "Las decisiones quedaron guardadas; `sas-migrator resume` continúa."
        )

    if not (state_path / "ignored_nodes.yaml").exists():
        errors.append(
            "Missing artifact: ignored_nodes.yaml (lista vacía si no se excluyó nada)"
        )

    from sas_migrator.core import batches

    try:
        batches.load(state_path)
    except Exception as exc:
        # El scope de las fases 6-8 sale de acá: ilegible se declara y bloquea,
        # nunca se degrada a "traducilo todo" sin avisar.
        errors.append(f"translation_batches.yaml ilegible: {exc}")

    proposed = _load_any(state_path / "improvements_proposed.yaml")
    proposed_items = (
        proposed if isinstance(proposed, list) else (proposed or {}).get("improvements", [])
    ) or []
    proposed_ids = {
        str(p.get("id", "")).strip() for p in proposed_items if isinstance(p, dict) and p.get("id")
    }

    approved = _load_any(state_path / "approved_improvements.yaml")
    approved_items = (
        approved if isinstance(approved, list) else (approved or {}).get("improvements", [])
    ) or []
    decided = {
        str(a.get("id", "")).strip(): str(a.get("status", "")).strip().lower()
        for a in approved_items
        if isinstance(a, dict) and a.get("id")
    }

    valid_status = {"approved", "rejected", "postponed"}
    undecided = sorted(
        pid for pid in proposed_ids if decided.get(pid) not in valid_status
    )
    if undecided:
        errors.append(
            f"{len(undecided)} improvement card(s) sin decisión registrada "
            f"(approved/rejected/postponed): {undecided[:10]}"
        )

    errors.extend(_phase4_api_errors(state_path))
    return errors


def _phase4_api_errors(state_path: Path) -> list[str]:
    """B4c: todo host HTTP detectado tiene decisión válida en api_connections.yaml.

    Sin ``http_evidence.json`` no se exige nada: workspaces anteriores a la
    tarjeta B4c no se bloquean retroactivamente.
    """
    evidence = _load_any(state_path / "http_evidence.json")
    # Un host que solo aparece en flujos diferidos no se preguntó todavía: la
    # tarjeta B4c se construye con el mismo criterio, y el gate no puede exigir
    # una decisión que la entrevista no ofreció.
    scope = _batch_scope(state_path)
    hosts = {
        str(h.get("host", "")).strip().lower()
        for h in (evidence or {}).get("hosts", [])
        if isinstance(h, dict)
        and h.get("host")
        and (scope is None or any(str(n) in scope for n in h.get("node_ids", [])))
    }
    if not hosts:
        return []

    doc = _load_any(state_path / "api_connections.yaml")
    conns = (doc or {}).get("connections", []) if isinstance(doc, dict) else []
    errors: list[str] = []
    decided: set[str] = set()
    for c in conns:
        if not isinstance(c, dict):
            continue
        host = str(c.get("host", "")).strip().lower()
        mode = str(c.get("mode", "")).strip().lower()
        if mode not in {"http", "sdk"}:
            errors.append(
                f"api_connections.yaml: host {host or '?'} con mode inválido "
                f"({mode or 'vacío'}; debe ser http o sdk)"
            )
            continue
        if mode == "sdk" and not str(c.get("package", "")).strip():
            errors.append(
                f"api_connections.yaml: host {host or '?'} con mode=sdk sin `package` "
                "(nombre de import del SDK)"
            )
            continue
        decided.add(host)

    for host in sorted(hosts - decided):
        errors.append(
            f"host HTTP {host} detectado en el SAS sin decisión B4c válida en "
            "api_connections.yaml"
        )
    return errors


def _phase5_errors(state_path: Path) -> list[str]:
    """Gate 5: el plan cubre exactamente los nodos no ignorados y está aprobado."""
    errors: list[str] = []

    plan = _load_any(state_path / "translation_plan.json")
    if not isinstance(plan, dict):
        return ["translation_plan.json is missing or unreadable"]

    if plan.get("user_approved") is not True:
        errors.append("translation_plan.json has user_approved != true")

    index = _load_any(state_path / "nodes_index.json")
    index_ids = {
        str(n.get("id", "")) for n in (index or {}).get("nodes", []) if n.get("id")
    }
    if not index_ids:
        errors.append("nodes_index.json is missing or has no nodes (correr build_indexes.py)")
        return errors

    ignored = _ignored_node_ids(state_path)
    plan_ids = {
        str(t.get("node_id", ""))
        for t in plan.get("targets", [])
        if isinstance(t, dict) and t.get("node_id")
    }

    expected = index_ids - ignored
    missing = sorted(expected - plan_ids)
    extra = sorted(plan_ids - expected)
    if missing:
        errors.append(
            f"translation plan does not cover {len(missing)} non-ignored node(s): {missing[:10]}"
        )
    if extra:
        errors.append(
            f"translation plan includes {len(extra)} node(s) fuera del alcance "
            f"(ignorados o inexistentes): {extra[:10]}"
        )

    return errors


REQUIRED_DOCS = ("README.md", "LINEAGE.md", "DECISIONS.md", "IMPROVEMENTS.md", "RUNBOOK.md")


def _phase8_errors(state_path: Path) -> list[str]:
    """Gate 8: la documentación requerida existe y no está vacía."""
    docs_dir = state_path.parent / "output" / "docs"
    errors: list[str] = []
    for doc in REQUIRED_DOCS:
        path = docs_dir / doc
        if not path.exists():
            errors.append(f"Missing doc: output/docs/{doc}")
        elif not path.read_text(encoding="utf-8").strip():
            errors.append(f"Doc is empty: output/docs/{doc}")
    return errors


def _extract_notebook_code(nb_data: dict) -> str:
    """Return concatenated code from all code cells in a notebook JSON payload."""
    chunks: list[str] = []
    for cell in nb_data.get("cells", []):
        if cell.get("cell_type") != "code":
            continue
        src = cell.get("source", [])
        if isinstance(src, list):
            chunks.append("".join(src))
        elif isinstance(src, str):
            chunks.append(src)
    return "\n".join(chunks)


def _phase6_generation_errors(state_path: Path) -> list[str]:
    """Validate that generated notebooks are not traceability-only placeholders."""
    errors: list[str] = []
    repo_root = state_path.parent
    output_dir = repo_root / "output"

    if not output_dir.exists():
        return ["Missing generated output directory: output/"]

    notebooks = sorted(output_dir.glob("NB-*.ipynb"))
    if not notebooks:
        flow_nb = output_dir / "flow.ipynb"
        if flow_nb.exists():
            notebooks = [flow_nb]

    if not notebooks:
        errors.append("No generated notebooks found in output/ (expected NB-*.ipynb or flow.ipynb)")
        return errors

    run_all = output_dir / "run_all.py"
    if not run_all.exists() or not run_all.read_text(encoding="utf-8").strip():
        errors.append("Missing or empty orchestrator: output/run_all.py (gen_run_all)")

    translation_signals = (
        "pd.read_sql",
        "read_sql_query(",
        ".merge(",
        ".groupby(",
        "to_sql(",
        "read_csv(",
        "read_excel(",
        "np.where(",
        "np.select(",
        "sort_values(",
    )

    for nb in notebooks:
        try:
            nb_data = json.loads(nb.read_text(encoding="utf-8"))
        except Exception as exc:  # pragma: no cover - defensive check for malformed notebooks
            errors.append(f"Notebook is not valid JSON: {nb.name} ({exc})")
            continue

        code = _extract_notebook_code(nb_data)
        if not code.strip():
            errors.append(f"Notebook has no code cells: {nb.name}")
            continue

        has_traceability_stub = (
            ("NODE_PLAN" in code and "flow_result=pd.DataFrame(NODE_PLAN)" in code)
            or ("NODE_PLAN" in code and "flow_result = pd.DataFrame(NODE_PLAN)" in code)
            or (
                "Celda de ejecucion por nodo (trazabilidad SAS->Python)" in code
                and "for spec in NODE_PLAN" in code
                and "df = pd.DataFrame({'node_id'" in code
            )
        )
        has_translation_logic = any(token in code for token in translation_signals)

        if has_traceability_stub and not has_translation_logic:
            errors.append(
                f"Notebook appears to be traceability-only placeholder without translation logic: {nb.name}"
            )

    return errors


def _load_audit_report(state_path: Path) -> tuple[dict[str, Any] | None, list[str]]:
    """Lee y valida node_translation_audit.json — SOLO lectura, nunca ejecuta.

    Antes el gate 6 CORRÍA run_audit() acá adentro: un gate que produce
    artefactos no es idempotente ni re-evaluable (re-intentarlo tras resolver
    needs_human debe ser barato y puro). La auditoría corre en la fase 6
    (graph/nodes.py) y en la iteración; los gates 6 y 7 solo evalúan el
    resultado.
    """
    audit_path = state_path / "node_translation_audit.json"
    if not audit_path.exists():
        return None, [
            "Missing artifact: node_translation_audit.json — la fase 6 corre "
            "la auditoría; si el estado viene de una versión anterior, "
            "`rewind --phase 6`"
        ]

    schema_errors = validate_artifact_file(audit_path, "node_translation_audit")
    if schema_errors:
        return None, [f"node_translation_audit.json: {e}" for e in schema_errors]

    return json.loads(audit_path.read_text(encoding="utf-8")), []


def _phase6_semantic_audit_errors(state_path: Path) -> list[str]:
    """Block phase 6 on high-severity semantic audit findings."""
    report, errors = _load_audit_report(state_path)
    if errors:
        return errors
    if report is None:  # defensive
        return ["Semantic audit returned no report"]

    summary = report.get("summary", {})
    issues = report.get("issues", [])
    high_count = int(summary.get("issues_by_severity", {}).get("high", 0))
    missing_mapping = int(summary.get("missing_mapping_count", 0))
    markdown_mapping = sum(
        1
        for issue in issues
        if issue.get("category") == "traceability"
        and "points to markdown" in str(issue.get("detail", "")).lower()
    )

    out: list[str] = []
    if missing_mapping > 0:
        out.append(f"Semantic audit found {missing_mapping} nodes without SAS->Python mapping")

    if markdown_mapping > 0:
        out.append(
            f"Semantic audit found {markdown_mapping} mapping(s) pointing to markdown instead of code cells"
        )

    if high_count > 0:
        out.append(f"Semantic audit found {high_count} high-severity issue(s)")
        shown = 0
        for issue in issues:
            if issue.get("severity") != "high":
                continue
            node_label = issue.get("node_label", "")
            node_id = issue.get("node_id", "")
            detail = issue.get("detail", "")
            out.append(f"High issue [{node_label or node_id}]: {detail}")
            shown += 1
            if shown >= 5:
                break

    return out


def _phase7_semantic_regression_errors(state_path: Path) -> list[str]:
    """Keep phase 7 blocked while high-severity semantic issues remain."""
    report, errors = _load_audit_report(state_path)
    if errors:
        return errors
    if report is None:  # defensive
        return ["Semantic audit returned no report"]

    high_count = int(report.get("summary", {}).get("issues_by_severity", {}).get("high", 0))
    issues = report.get("issues", [])
    markdown_mapping = sum(
        1
        for issue in issues
        if issue.get("category") == "traceability"
        and "points to markdown" in str(issue.get("detail", "")).lower()
    )
    if high_count > 0:
        return [f"Semantic audit still has {high_count} high-severity issue(s)"]
    if markdown_mapping > 0:
        return [
            f"Semantic audit still has {markdown_mapping} mapping(s) pointing to markdown instead of code"
        ]
    return []


def _phase7_validation_errors(state_path: Path) -> list[str]:
    """La cascada en modo full con FAIL/ERROR, o bloqueada, no deja avanzar."""
    report = _load_any(state_path / "validation_report.json")
    if not isinstance(report, dict):
        return []
    mode = report.get("validation_mode") or report.get("mode")
    errors: list[str] = []
    if mode == "blocked":
        errors.append(f"Validación bloqueada: {report.get('note', 'sin acceso a la BD')}")
    if mode == "full":
        failed = int(report.get("failed", 0) or 0)
        errs = int(report.get("errors", 0) or 0)
        if failed or errs:
            errors.append(
                f"Validación con {failed} tabla(s) FAIL y {errs} ERROR — "
                "ver diagnoses en validation_report.json"
            )
    return errors


def _phase7_execution_errors(state_path: Path) -> list[str]:
    """Un notebook que falló al ejecutarse (ejecución autorizada) bloquea."""
    report = _load_any(state_path / "execution_report.json")
    if not isinstance(report, dict):
        return []
    return [
        f"Notebook execution FAILED: {r.get('notebook')} — {str(r.get('error'))[:200]}"
        for r in report.get("results", [])
        if r.get("status") == "FAIL"
    ]


def check_iteration_gate(state_dir: str | Path, cycle: int) -> tuple[bool, list[str]]:
    """Gate del sub-grafo de iteración (Fase 9).

    Condición de cierre de ciclo: IterationEntry del ciclo registrada y
    completada, validación CORRIDA (validation_result poblado), auditoría sin
    high, validación sin FAIL y sin needs_human de fase 9 pendientes.
    """
    state_path = Path(state_dir)
    errors: list[str] = []

    log = _load_any(state_path / "iteration_log.json") or {}
    entry = next(
        (e for e in log.get("iterations", []) if e.get("cycle") == cycle), None
    )
    if entry is None:
        errors.append(f"Sin IterationEntry para el ciclo {cycle} en iteration_log.json")
    else:
        if entry.get("status") != "completed":
            errors.append(f"IterationEntry {entry.get('id')} no está completed")
        if not entry.get("validation_result"):
            errors.append(
                f"IterationEntry {entry.get('id')} sin validation_result — "
                "la validación debe CORRER para cerrar el ciclo"
            )

    errors.extend(_phase7_semantic_regression_errors(state_path))
    errors.extend(_phase7_validation_errors(state_path))

    from sas_migrator.core.utils.needs_human import unresolved

    for item in unresolved(state_path, 9):
        errors.append(f"needs_human sin resolver: {item.id} [{item.task}]: {item.reason}")

    return (len(errors) == 0, errors)


def check_gate(phase: int, state_dir: str | Path) -> tuple[bool, list[str]]:
    """Check if all required artifacts for a phase gate are valid.
    
    Returns (passed, error_messages).
    """
    state_path = Path(state_dir)
    requirements = GATE_REQUIREMENTS.get(phase, [])
    all_errors: list[str] = []

    for artifact_file, schema_name in requirements:
        artifact_path = state_path / artifact_file
        if not artifact_path.exists():
            all_errors.append(f"Missing artifact: {artifact_file}")
            continue
        errors = validate_artifact_file(artifact_path, schema_name)
        for e in errors:
            all_errors.append(f"{artifact_file}: {e}")

    # Cola needs_human (Etapa 4): trabajo LLM sin output utilizable bloquea el
    # gate de su fase hasta que un humano lo resuelva — nunca silencio.
    if phase in (2, 3, 6, 7, 8):
        from sas_migrator.core.utils.needs_human import unresolved

        for item in unresolved(state_path, phase):
            all_errors.append(
                f"needs_human sin resolver: {item.id} [{item.task}"
                + (f"/{item.node_id}" if item.node_id else "")
                + f"]: {item.reason}"
            )

    if phase == 2:
        all_errors.extend(_phase2_completeness_errors(state_path))

    if phase == 3:
        all_errors.extend(_phase3_errors(state_path))

    if phase == 4:
        all_errors.extend(_phase4_errors(state_path))

    if phase == 5:
        all_errors.extend(_phase5_errors(state_path))

    if phase == 6:
        all_errors.extend(_phase6_generation_errors(state_path))
        all_errors.extend(_phase6_semantic_audit_errors(state_path))

    if phase == 7:
        all_errors.extend(_phase7_semantic_regression_errors(state_path))
        all_errors.extend(_phase7_execution_errors(state_path))
        all_errors.extend(_phase7_validation_errors(state_path))

    if phase == 8:
        all_errors.extend(_phase8_errors(state_path))

    return (len(all_errors) == 0, all_errors)
