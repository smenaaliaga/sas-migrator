#!/usr/bin/env python3
"""Audit SAS to Python node translation coverage and semantic risks.

This script checks:
1) Structural coverage: every non-ignored node has a mapping, notebook exists,
   cell exists. Nodes excluded by the user (state/ignored_nodes.yaml or
   translation_plan.ignored_nodes) are reported but never block coverage, y lo
   mismo vale para los diferidos a un lote posterior
   (state/translation_batches.yaml) — con su propia sección, porque "no lo
   quiero" y "todavía no" no son lo mismo.
2) Traceability anchors: notebook contains node label or homolog marker.
3) Semantic heuristics for high-risk constructs (e.g. PROC HTTP). Los valores
   contra los que se compara se infieren del propio SAS — el host del URL= y la
   tabla destino del nodo — así que no hay nada que declarar por proyecto. Solo
   la política de secretos y los DataFrames a vigilar salen de
   state/audit_heuristics.yaml (opcional).

Outputs:
- state/node_translation_audit.json
- state/node_translation_audit.md

Usage:
    python .github/skills/sas-code-analysis/scripts/audit_node_translation.py --state-dir state --output-dir output
"""

from __future__ import annotations

import argparse
import json
import re
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sas_migrator.core import batches
from sas_migrator.core.http_evidence import extract_http_hosts  # noqa: F401  (re-export histórico)
from sas_migrator.core.models.validation import NodeTranslationIssueCategory as Cat
from sas_migrator.core.parser.tokenizer import mask_comments
from sas_migrator.core.utils.fsio import atomic_write_text, dump_json
from sas_migrator.core.utils.node_io import load_node
from sas_migrator.core.utils.pysource import strip_comments


@dataclass
class Issue:
    """Un hallazgo del audit. ``category`` va TIPADA a propósito.

    Con `category: str` el enum no ataja nada al escribir, y así se coló
    `"verification"` sin estar en `NodeTranslationIssueCategory`: el gate valida
    el artefacto contra el JSON Schema generado desde el enum, así que cualquier
    corrida con un veredicto `revise` rompía el gate. `Cat` es `str, Enum`, de
    modo que `asdict` + `json.dumps` siguen serializando el valor plano.
    """

    severity: str  # high, medium, low
    category: Cat
    node_id: str
    node_label: str
    notebook_path: str
    detail: str


# Reexport del único load_json del proyecto (fsio) con el contrato que la
# auditoría espera: acá los artefactos los garantizan los gates previos.
def load_json(path: Path) -> Any:
    from sas_migrator.core.utils.fsio import load_json as _load

    return _load(path, required=True)


# Lo que el proyecto declara. Los valores que se pueden LEER del SAS (hosts que
# consulta, tablas que puebla) no viven acá: se infieren nodo por nodo, para que
# las reglas de deriva corran en cualquier proyecto sin configurar nada. Acá
# queda solo lo que el SAS no dice: política de secretos y qué DataFrames vigilar.
#
# Se DERIVA de `AuditConfig`, que es el esquema: escribir los mismos valores en
# los dos lados dejaba que se separaran en silencio —cambiar el default en el
# esquema no cambiaba el de la auditoría—. De paso, el juego de claves
# overrideables pasa a ser el de la sección, sin lista que mantener.
def _defaults_del_esquema() -> dict[str, list[str]]:
    from sas_migrator.core.config import AuditConfig

    seccion = AuditConfig()
    return {name: list(getattr(seccion, name)) for name in AuditConfig.model_fields}


DEFAULT_HEURISTICS: dict[str, list[str]] = _defaults_del_esquema()


def load_heuristics(state_dir: Path) -> dict[str, list[str]]:
    # Copia por clave: el shallow copy compartía las listas con la constante de
    # módulo, así que un caller que mutara la suya cambiaba el default global.
    heuristics = {key: list(value) for key, value in DEFAULT_HEURISTICS.items()}

    # Capa 1: project_config.yaml del workspace (sección audit).
    try:
        from sas_migrator.core.config import load_project_config

        audit_cfg = load_project_config(state_dir.resolve().parent).audit
        for key in heuristics:
            values = getattr(audit_cfg, key, None)
            if values:
                heuristics[key] = [str(x) for x in values]
    except Exception:
        pass  # config opcional

    # Capa 2: state/audit_heuristics.yaml pisa lo anterior clave por clave.
    config_path = state_dir / "audit_heuristics.yaml"
    if not config_path.exists():
        return heuristics
    try:
        import yaml

        data = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        for key in heuristics:
            if isinstance(data.get(key), list):
                heuristics[key] = [str(x) for x in data[key]]
    except Exception:
        pass  # config opcional: si no se puede leer, valen las capas previas
    return heuristics


def load_ignored_nodes(state_dir: Path) -> set[str]:
    """Nodos excluidos por el usuario: ignored_nodes.yaml ∪ plan.ignored_nodes."""
    ignored: set[str] = set()

    def _collect(value: Any) -> None:
        if isinstance(value, dict):
            for key in ("ignored_nodes", "ignored", "nodes", "node_ids"):
                if isinstance(value.get(key), list):
                    _collect(value[key])
                    return
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, str) and item.strip():
                    ignored.add(item.strip())
                elif isinstance(item, dict):
                    node_id = str(item.get("node_id") or item.get("id") or "").strip()
                    if node_id:
                        ignored.add(node_id)

    yaml_path = state_dir / "ignored_nodes.yaml"
    if yaml_path.exists():
        try:
            import yaml

            _collect(yaml.safe_load(yaml_path.read_text(encoding="utf-8")))
        except Exception:
            pass  # si el YAML es ilegible, el plan sigue siendo fuente válida

    plan_path = state_dir / "translation_plan.json"
    if plan_path.exists():
        try:
            _collect(load_json(plan_path).get("ignored_nodes", []))
        except Exception:
            pass

    return ignored


def cells_text(nb: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for cell in nb.get("cells", []):
        src = cell.get("source", [])
        if isinstance(src, list):
            out.append("".join(src))
        else:
            out.append(str(src))
    return out


# ── Lo que el propio SAS declara ────────────────────────────────────────────
# El endpoint que consulta el nodo y la tabla que puebla están escritos en su
# código. Extraerlos evita que el proyecto tenga que declararlos a mano y hace
# que las reglas de deriva apliquen desde el primer nodo de cualquier migración.
# La extracción HTTP vive en core/http_evidence.py (la comparte el índice de
# fase 2); este módulo re-exporta extract_http_hosts para sus consumidores.

_DEST_TABLE_RES = (
    re.compile(r"\bPROC\s+APPEND\b[\s\S]{0,200}?\bBASE\s*=\s*([A-Za-z_][\w.]*)", flags=re.IGNORECASE),
    re.compile(r"\bINSERT\s+INTO\s+([A-Za-z_][\w.]*)", flags=re.IGNORECASE),
    re.compile(r"\bCREATE\s+TABLE\s+([A-Za-z_][\w.]*)", flags=re.IGNORECASE),
)


def extract_dest_tables(sas_code: str) -> list[str]:
    """Tablas persistentes que el nodo escribe (APPEND BASE=, INSERT, CREATE).

    ``work.*`` queda fuera: es scratch de la sesión SAS, no un destino que otro
    nodo pueda leer.
    """
    tables: list[str] = []
    for regex in _DEST_TABLE_RES:
        for name in regex.findall(sas_code):
            table = name.strip().strip(".").lower()
            if not table or table == "work" or table.startswith("work."):
                continue
            if table not in tables:
                tables.append(table)
    return tables


def py_mentions_host(py_text: str, hosts: list[str]) -> bool:
    low = py_text.lower()
    return any(host in low for host in hosts)


def py_uses_package(py_text: str, packages: list[str]) -> bool:
    """¿El Python menciona alguno de esos paquetes como identificador?"""
    low = py_text.lower()
    return any(
        re.search(rf"\b{re.escape(p.lower())}\b", low) for p in packages if p
    )


def py_reads_table(py_text: str, tables: list[str]) -> bool:
    """¿El Python hace un SELECT ... FROM sobre alguna de esas tablas?

    Se compara por nombre simple: el esquema cambia al migrar (``tablas.PIB`` en
    SAS → ``dbo.PIB`` en SQL Server) pero la tabla es la misma.
    """
    low = py_text.lower()
    for table in tables:
        bare = re.escape(table.split(".")[-1])
        if re.search(rf"""\bfrom\s+["'`\[]?(?:\w+["'`\]]?\.["'`\[]?)?{bare}\b""", low):
            return True
    return False


def _bare_table(name: str) -> str:
    """``TABLAS.dbo.BD_CTSI`` → ``bd_ctsi`` (el esquema cambia, la tabla no)."""
    return name.split(".")[-1].strip("[]\"'`").lower()


_DELETE_FROM = re.compile(r"\bdelete\s+from\s+([\w.\[\]\"'`]+)", re.IGNORECASE)
_SELECT_INTO_TMP = re.compile(
    r"\bselect\b[\s\S]{0,600}?\binto\s+(#\w+)\s+from\s+([\w.\[\]\"'`]+)", re.IGNORECASE
)
_INSERT_FROM_TMP = re.compile(
    r"\binsert\s+into\s+([\w.\[\]\"'`]+)[\s\S]{0,600}?\bfrom\s+(#\w+)", re.IGNORECASE
)


def delete_is_table_rewrite(py_text: str) -> bool:
    """¿Cada ``DELETE FROM t`` del texto reescribe ``t`` con sus propias filas?

    El idioma es ``SELECT * INTO #tmp FROM t`` → ``DELETE FROM t`` →
    ``INSERT INTO t SELECT * FROM #tmp``: la tabla termina con lo mismo que
    tenía. Es la traducción de un DATA step que se pisa a sí mismo
    (``DATA tablas.BD_CTSI (COMPRESS=YES); SET tablas.BD_CTSI; RUN;``), no la
    idempotencia por periodo que el chequeo de abajo existe para atajar. Sin
    esta excepción, S2_05_Ptmos bloqueaba el gate 6 de Síntesis_M_CR18 con dos
    HIGH por un DELETE que no borra nada.

    Exige el viaje de ida y vuelta COMPLETO y para TODAS las tablas borradas:
    un DELETE suelto en el mismo texto vuelve a marcar el nodo. Lee el código
    sin comentarios en las dos direcciones — un comentario no borra nada, y
    tampoco puede hacer pasar por reescritura a un DELETE que sí borra.
    """
    py_text = strip_comments(py_text)
    borradas = {_bare_table(t) for t in _DELETE_FROM.findall(py_text)}
    if not borradas:
        return False
    copiadas = {
        (_bare_table(origen), tmp.lower())
        for tmp, origen in _SELECT_INTO_TMP.findall(py_text)
    }
    restituidas = {
        (_bare_table(destino), tmp.lower())
        for destino, tmp in _INSERT_FROM_TMP.findall(py_text)
    }
    ida_y_vuelta = {tabla for tabla, _ in copiadas & restituidas}
    return borradas <= ida_y_vuelta


def find_features_sas(sas_code: str, heuristics: dict[str, list[str]]) -> dict[str, bool]:
    return {
        "proc_http": bool(re.search(r"\bPROC\s+HTTP\b", sas_code, flags=re.IGNORECASE)),
        "macro_user_pass": bool(re.search(r"&(user|password)\b", sas_code, flags=re.IGNORECASE)),
        "proc_import": bool(re.search(r"\bPROC\s+IMPORT\b", sas_code, flags=re.IGNORECASE)),
        # Semántica de escritura del SAS original (espejo, no invención):
        "db_append": bool(re.search(
            r"\bPROC\s+APPEND\b|\bAPPEND\s+BASE\s*=|\bINSERT\s+INTO\b",
            sas_code, flags=re.IGNORECASE,
        )),
        "db_delete": bool(re.search(r"\bDELETE\s+FROM\b", sas_code, flags=re.IGNORECASE)),
        "sql_create_table": bool(re.search(
            r"\bCREATE\s+TABLE\b", sas_code, flags=re.IGNORECASE
        )),
        "proc_compare": bool(re.search(r"\bPROC\s+COMPARE\b", sas_code, flags=re.IGNORECASE)),
        "proc_gplot": bool(re.search(r"\bPROC\s+GPLOT\b", sas_code, flags=re.IGNORECASE)),
        "proc_gchart": bool(re.search(r"\bPROC\s+GCHART\b", sas_code, flags=re.IGNORECASE)),
        "proc_template": bool(re.search(r"\bPROC\s+TEMPLATE\b", sas_code, flags=re.IGNORECASE)),
    }


def find_features_py(py_text: str, heuristics: dict[str, list[str]]) -> dict[str, bool]:
    low = py_text.lower()
    # La semántica de ESCRITURA se lee sobre el código sin comentarios: un
    # comentario que explica por qué NO se hace un DELETE FROM no es un DELETE
    # FROM. Mismo criterio que el chequeo estático con los patrones prohibidos.
    # Las demás señales son marcadores a propósito (una nota que dice "homólogo
    # SAS" cuenta), y siguen leyendo el texto crudo.
    sql = strip_comments(py_text).lower()
    return {
        "requests_like": ("requests." in low) or ("httpx." in low) or ("urllib" in low),
        "env_secret": any(marker in low for marker in heuristics["env_secret_markers"]),
        "read_file": ("read_excel(" in low) or ("read_csv(" in low),
        "delete_from": "delete from" in sql,
        "append_write": ('if_exists="append"' in sql) or ("if_exists='append'" in sql)
        or ("insert into" in sql),
        "select_into": bool(re.search(r"\bselect\b[\s\S]*\binto\s+[\w.\[\]]+", sql)),
        "compare_like": (
            ("compare" in low)
            or ("assert" in low)
            or ("mismatch" in low)
            or ("diff" in low)
            or ("brecha" in low)
        ),
        "plot_like": (
            ("matplotlib" in low)
            or ("plt." in low)
            or ("plot(" in low)
            or ("bar(" in low)
            or ("lineplot" in low)
            or ("scatter" in low)
        ),
        "homolog_marker": ("homologo sas" in low) or ("homologo" in low),
    }


def _issue_list_to_md(issues: list[Issue]) -> str:
    lines: list[str] = []
    if issues:
        lines.append("## Top issues (first 30)")
        lines.append("")
        for i in issues[:30]:
            lines.append(
                f"- [{i.severity.upper()}] {i.node_id} ({i.node_label}) @ {i.notebook_path}: {i.detail}"
            )
    else:
        lines.append("No issues found.")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Audit node translation coverage")
    parser.add_argument("--state-dir", default="state")
    parser.add_argument("--output-dir", default="output")
    args = parser.parse_args()

    root = Path.cwd()
    return run_audit((root / args.state_dir).resolve(), (root / args.output_dir).resolve())


# ── Reglas placement-aware (Etapa 4) ────────────────────────────────────────

_DATA_IO_TOKENS = ("read_sql", "read_csv", "read_excel", "to_sql")


def _placement_issues(
    placement: str | None, nid: str, node_label: str, nb_rel: str, mapped_text: str
) -> list[Issue]:
    """La traducción debe respetar DÓNDE corre el cómputo (placement).

    Heurísticas sobre la(s) celda(s) mapeadas del nodo:
    - sql_pushdown: full-table read (read_sql sin WHERE) + pandas pesado = high;
    - hybrid: el extract debe filtrar en el WHERE = medium;
    - utility: no debería tener I/O de datos = low.
    """
    text = mapped_text or ""
    low = text.lower()
    if not placement or not text:
        return []

    def issue(severity: str, detail: str) -> Issue:
        return Issue(severity, Cat.PLACEMENT, nid, node_label, nb_rel, detail)

    has_read_sql = "read_sql" in low
    has_where = "where" in low
    if placement == "sql_pushdown":
        if has_read_sql and not has_where and (".groupby(" in text or ".merge(" in text):
            return [issue(
                "high",
                "sql_pushdown: full-table read (read_sql sin WHERE) con groupby/merge "
                "pesado en pandas — el cómputo debe ir en el SQL",
            )]
    elif placement == "hybrid":
        if has_read_sql and not has_where:
            return [issue(
                "medium",
                "hybrid: read_sql sin WHERE — el extract debe filtrar al mínimo en el SQL",
            )]
    elif placement == "utility":
        if any(tok in low for tok in _DATA_IO_TOKENS):
            return [issue(
                "low",
                "utility: nodo utilitario con I/O de datos — revisar si el placement "
                "es correcto",
            )]
    return []


# Referencia a una tabla temporal del server dentro del texto mapeado, y el
# patrón exacto del bug de NB-02 (to_sql('#...', engine)). Texto, no AST: la
# auditoría corre sobre celdas ya emitidas — incluso degradadas — y es la
# segunda red detrás del chequeo estático del ensamblador.
_TMP_SQL_REF = re.compile(r"(?i)\b(?:from|join|into|update|table|exists)\s+#")
_TMP_TO_SQL_ENGINE = re.compile(r"to_sql\(\s*['\"]#[^'\"]*['\"]\s*,\s*engine\b")


def _temp_table_issues(
    strategy: str, nid: str, node_label: str, nb_rel: str, mapped_text: str
) -> list[Issue]:
    """La traducción debe respetar la estrategia de temporales del plan
    (decisión B4d:temp-tables, override por nodo ya resuelto en el target).

    - dataframe: cualquier `#`/work_conn = high (el plan dijo memoria);
    - session_sql: `to_sql('#...', engine)` = high (la #tmp muere al devolver
      la conexión al pool); `#` sin work_conn a la vista = medium (puede ser
      un `with engine.begin()` autocontenido — funciona, pero el scope no se
      puede verificar por texto);
    - siempre: el código generado no gestiona conexiones (engine.connect() o
      re-asignar work_conn dentro de un nodo) = medium.
    """
    text = mapped_text or ""
    if not strategy or not text:
        return []

    def issue(severity: str, detail: str) -> Issue:
        return Issue(severity, Cat.PLACEMENT, nid, node_label, nb_rel, detail)

    issues: list[Issue] = []
    usa_tmp = bool(_TMP_SQL_REF.search(text)) or "to_sql('#" in text or 'to_sql("#' in text
    if strategy == "dataframe":
        if usa_tmp or "work_conn" in text:
            return [issue(
                "high",
                "temp_table_strategy=dataframe: el nodo usa temporales del "
                "server ('#' o work_conn) — el plan dijo DataFrames en memoria",
            )]
        return []
    if _TMP_TO_SQL_ENGINE.search(text):
        issues.append(issue(
            "high",
            "session_sql: to_sql('#...', engine) — la #tmp muere al devolver "
            "la conexión al pool y el SELECT siguiente da 'Invalid object "
            "name'; va por work_conn",
        ))
    elif usa_tmp and "work_conn" not in text:
        issues.append(issue(
            "medium",
            "session_sql: el nodo toca tablas '#' sin work_conn a la vista — "
            "revisar el scope de conexión (una #tmp no sobrevive el cambio "
            "de conexión del pool)",
        ))
    if "engine.connect(" in text or re.search(r"\bwork_conn\s*=[^=]", text):
        issues.append(issue(
            "medium",
            "el código generado no gestiona conexiones: engine y work_conn "
            "los define la celda de configuración del notebook",
        ))
    return issues


def run_audit(state_dir: Path, output_dir: Path, *, quiet: bool = False) -> int:
    """Corre la auditoría in-process (invocable desde check_gate sin subprocess)."""
    state_dir = Path(state_dir).resolve()
    _output_dir = Path(output_dir).resolve()
    # Los notebook_path del mapping son relativos a la raíz del workspace.
    root = state_dir.parent

    nodes_index = load_json(state_dir / "nodes_index.json")
    mapping_doc = load_json(state_dir / "sas_python_mapping.json")
    heuristics = load_heuristics(state_dir)
    ignored = load_ignored_nodes(state_dir)

    # Decisiones B4c: host → package SDK. Un host migrado por SDK no exige
    # aparecer en el Python; a cambio se exige que el paquete se use (medium).
    from sas_migrator.core.api.connections import sdk_by_host

    sdk_map = sdk_by_host(state_dir)

    # Placement efectivo (clasificador + overrides de la entrevista B4b).
    from sas_migrator.core.planning import load_placement_overrides

    placement_overrides = load_placement_overrides(state_dir)

    # Estrategia de temporales por nodo, desde el plan (decisión B4d con el
    # override ya resuelto en cada target relevante; "" = no aplica al nodo).
    temp_by_node: dict[str, str] = {}
    plan_path = state_dir / "translation_plan.json"
    if plan_path.exists():
        try:
            for t in load_json(plan_path).get("targets", []):
                estrategia = str(t.get("temp_table_strategy") or "")
                if estrategia:
                    temp_by_node[str(t.get("node_id"))] = estrategia
        except Exception:
            pass  # sin plan legible no hay estrategia que auditar

    nodes = nodes_index.get("nodes", [])
    mappings = mapping_doc.get("mappings", mapping_doc if isinstance(mapping_doc, list) else [])

    node_by_id = {n.get("id"): n for n in nodes}
    map_by_id = {m.get("node_id"): m for m in mappings}

    issues: list[Issue] = []

    # Los nodos ignorados por el usuario (entrevista B2) no exigen mapping,
    # pero se listan en el reporte para auditoría humana. Los diferidos a un
    # lote posterior tampoco lo exigen — y son otra cosa: el usuario los quiere
    # migrados, solo que todavía no. Cada grupo con su nombre; ninguno en
    # silencio.
    ignored_present = sorted(ignored & set(node_by_id))
    deferred_present = sorted(
        (batches.out_of_scope_node_ids(state_dir) & set(node_by_id)) - ignored
    )
    fuera = ignored | set(deferred_present)
    missing_mapping = sorted(
        [nid for nid in node_by_id if nid not in map_by_id and nid not in fuera]
    )
    extra_mapping = sorted([nid for nid in map_by_id if nid not in node_by_id])

    for nid in missing_mapping:
        n = node_by_id[nid]
        issues.append(
            Issue(
                severity="high",
                category=Cat.COVERAGE,
                node_id=nid,
                node_label=n.get("label", ""),
                notebook_path="",
                detail="Node exists in nodes_index but has no entry in sas_python_mapping",
            )
        )

    for nid in extra_mapping:
        m = map_by_id[nid]
        issues.append(
            Issue(
                severity="medium",
                category=Cat.COVERAGE,
                node_id=nid,
                node_label=m.get("node_label", ""),
                notebook_path=m.get("notebook_path", ""),
                detail="Mapping exists but node_id is not present in nodes_index",
            )
        )

    # Nodos degradados: el ensamblador ya no descarta al que falla un chequeo
    # estático, lo emite marcado. Al darle mapping desaparece su `high` de
    # missing_mapping —la "doble señal" de ADR-0006 §2—, así que la señal de
    # bloqueo se reemplaza acá, explícita. Sin esto el gate dejaría de bloquear
    # y el cambio sería silencio: justo lo contrario del objetivo.
    for nid, m in map_by_id.items():
        if not m.get("degraded"):
            continue
        issues.append(
            Issue(
                severity="high",
                category=Cat.DEGRADED,
                node_id=nid,
                node_label=m.get("node_label", ""),
                notebook_path=m.get("notebook_path", ""),
                detail=(
                    "nodo emitido en el notebook pero marcado como degradado — "
                    f"{m.get('degraded_reason') or 'sin motivo registrado'}"
                ),
            )
        )

    # Veredictos del verificador LLM (fase 6). `revise` que quedó sin resolver
    # es señal para el revisor humano — medium a propósito: el verificador es
    # una red extra, no un gate; un falso positivo suyo no puede frenar todo.
    review_path = state_dir / "translation_review.json"
    if review_path.exists():
        try:
            review_doc = load_json(review_path)
        except (json.JSONDecodeError, UnicodeDecodeError):
            review_doc = {}
        for r in review_doc.get("reviews", []):
            if not isinstance(r, dict) or r.get("verdict") != "revise":
                continue
            rid = str(r.get("node_id", ""))
            m = map_by_id.get(rid, {})
            detalle = "; ".join(
                str(i.get("detail", "")) for i in r.get("issues", [])[:3]
            )
            issues.append(
                Issue(
                    severity="medium",
                    category=Cat.VERIFICATION,
                    node_id=rid,
                    node_label=m.get("node_label", ""),
                    notebook_path=m.get("notebook_path", ""),
                    detail=f"verificador LLM pidió revisión: {detalle or 'sin detalle'}",
                )
            )

    # Cache: un mismo notebook contiene decenas de mappings — parsearlo una vez.
    nb_cache: dict[str, dict[str, Any]] = {}

    def _load_notebook(path: Path) -> dict[str, Any]:
        key = str(path)
        if key not in nb_cache:
            nb_cache[key] = load_json(path)
        return nb_cache[key]

    # Cache del código SAS por nodo: se lee en el pre-pass y se reusa en el loop.
    # Se cachea YA enmascarado — todo consumidor de acá son reglas de deriva por
    # regex, y un `/* PROC HTTP ... */` comentado no es una fuente que el Python
    # esté obligado a respetar. `mask_comments` deja los strings, así que las
    # URLs y las rutas siguen legibles.
    sas_by_id: dict[str, str] = {}

    def _sas_code(node_id: str) -> str:
        if node_id not in sas_by_id:
            node_file = state_dir / "nodes" / f"{node_id}.json"
            try:
                raw = str((load_node(node_file) or {}).get("code", ""))
            except Exception:
                raw = ""
            sas_by_id[node_id] = mask_comments(raw)
        return sas_by_id[node_id]

    # Pre-pass: qué tablas puebla el flujo a partir de una llamada HTTP. Se mira
    # el proyecto entero porque el nodo que llama a la API y el que escribe el
    # resultado no siempre son el mismo; leer cualquiera de esas tablas en vez de
    # llamar a la API es la deriva que interesa detectar.
    http_dest_tables: list[str] = []
    for nid in map_by_id:
        code = _sas_code(nid)
        if not re.search(r"\bPROC\s+HTTP\b", code, flags=re.IGNORECASE):
            continue
        for table in extract_dest_tables(code):
            if table not in http_dest_tables:
                http_dest_tables.append(table)

    for nid, m in map_by_id.items():
        node = node_by_id.get(nid)
        nb_rel = m.get("notebook_path", "")
        nb_path = (root / nb_rel).resolve() if nb_rel else None
        node_label = m.get("node_label", node.get("label", "") if node else "")

        if not nb_path or not nb_path.exists():
            issues.append(
                Issue(
                    severity="high",
                    category=Cat.COVERAGE,
                    node_id=nid,
                    node_label=node_label,
                    notebook_path=nb_rel,
                    detail="Mapped notebook file does not exist",
                )
            )
            continue

        nb = _load_notebook(nb_path)
        all_cells = cells_text(nb)
        all_text = "\n".join(all_cells)
        # Las heurísticas semánticas buscan PATRONES DE PYTHON: correrlas sobre
        # el markdown es leer prosa como si fuera código. Desde que la celda de
        # cada nodo lleva su etiqueta de confianza y el construct SAS de origen
        # ("PROC COMPARE — …"), un banner alcanzaba para dar por cubierto un
        # chequeo que el código no cubre. `all_text` queda solo para el ancla de
        # trazabilidad, que justamente vive en el markdown.
        code_text = "\n".join(
            text
            for text, cell in zip(all_cells, nb.get("cells", []), strict=False)
            if cell.get("cell_type") == "code"
        )

        cidx = m.get("cell_index")
        mapped_text = ""
        mapped_cell_type = ""
        if isinstance(cidx, int) and 0 <= cidx < len(all_cells):
            mapped_text = all_cells[cidx]
            mapped_cell_type = nb.get("cells", [])[cidx].get("cell_type", "")
            # Many mappings currently point to the markdown header; use the next
            # code cell as effective translation anchor for semantic checks.
            if mapped_cell_type != "code" and (cidx + 1) < len(all_cells):
                next_type = nb.get("cells", [])[cidx + 1].get("cell_type", "")
                if next_type == "code":
                    mapped_text = all_cells[cidx + 1]
                    issues.append(
                        Issue(
                            severity="low",
                            category=Cat.TRACEABILITY,
                            node_id=nid,
                            node_label=node_label,
                            notebook_path=nb_rel,
                            detail=(
                                f"cell_index={cidx} points to {mapped_cell_type}; "
                                f"effective code appears at cell_index={cidx+1}"
                            ),
                        )
                    )
        else:
            issues.append(
                Issue(
                    severity="high",
                    category=Cat.TRACEABILITY,
                    node_id=nid,
                    node_label=node_label,
                    notebook_path=nb_rel,
                    detail=f"Invalid cell_index={cidx} (cells={len(all_cells)})",
                )
            )

        if node_label and (f"## {node_label}" not in all_text) and (f'Program "{node_label}"' not in all_text):
            issues.append(
                Issue(
                    severity="low",
                    category=Cat.TRACEABILITY,
                    node_id=nid,
                    node_label=node_label,
                    notebook_path=nb_rel,
                    detail="Node label/homolog marker not found in notebook markdown",
                )
            )

        placement = placement_overrides.get(nid) or (
            node.get("placement") if node else None
        )
        issues.extend(_placement_issues(placement, nid, node_label, nb_rel, mapped_text))
        issues.extend(_temp_table_issues(
            temp_by_node.get(nid, ""), nid, node_label, nb_rel, mapped_text
        ))

        node_file = state_dir / "nodes" / f"{nid}.json"
        if not node_file.exists():
            issues.append(
                Issue(
                    severity="high",
                    category=Cat.COVERAGE,
                    node_id=nid,
                    node_label=node_label,
                    notebook_path=nb_rel,
                    detail="Node file missing in state/nodes",
                )
            )
            continue

        sas_code = _sas_code(nid)
        sas_f = find_features_sas(sas_code, heuristics)
        py_f_cell = find_features_py(mapped_text, heuristics)
        py_f_nb = find_features_py(code_text, heuristics)

        # Decisión B4c del nodo: paquetes SDK de los hosts que este SAS consulta.
        # Sin host literal (URL por macro) valen todos los SDK declarados.
        sas_hosts = extract_http_hosts(sas_code)
        node_sdk_pkgs = [sdk_map[h] for h in sas_hosts if h in sdk_map] or (
            sorted(set(sdk_map.values())) if sas_f["proc_http"] and not sas_hosts else []
        )
        py_has_http = py_f_cell["requests_like"] or py_f_nb["requests_like"]
        py_has_sdk = py_uses_package(mapped_text, node_sdk_pkgs) or py_uses_package(
            code_text, node_sdk_pkgs
        )

        if sas_f["proc_http"] and not (py_has_http or py_has_sdk):
            issues.append(
                Issue(
                    severity="high",
                    category=Cat.SEMANTIC,
                    node_id=nid,
                    node_label=node_label,
                    notebook_path=nb_rel,
                    detail=(
                        "SAS node uses PROC HTTP, but Python translation has no "
                        "requests/httpx/urllib pattern (ni el SDK declarado en B4c)"
                    ),
                )
            )

        # El SAS pega a un host y el Python sí hace HTTP, pero a otro lado: el
        # traductor cambió el endpoint. El host sale del URL= del propio nodo.
        # Los hosts con mode=sdk (B4c) no exigen mención: el SDK encapsula la URL.
        expected_hosts = [h for h in sas_hosts if h not in sdk_map]
        if (
            expected_hosts
            and py_has_http
            and not (
                py_mentions_host(mapped_text, expected_hosts)
                or py_mentions_host(code_text, expected_hosts)
            )
        ):
            issues.append(
                Issue(
                    severity="high",
                    category=Cat.SEMANTIC,
                    node_id=nid,
                    node_label=node_label,
                    notebook_path=nb_rel,
                    detail=(
                        f"SAS node calls {', '.join(expected_hosts)} (URL= del PROC HTTP) "
                        "but the Python HTTP call does not mention it — endpoint "
                        "may have been changed or invented"
                    ),
                )
            )

        # Regla compensatoria de la exención SDK: el usuario declaró mode=sdk
        # para un host de este nodo pero el paquete no aparece en la traducción.
        # Medium a propósito: es una decisión visible, no un bloqueo.
        for host in sas_hosts:
            pkg = sdk_map.get(host)
            if pkg and not (
                py_uses_package(mapped_text, [pkg]) or py_uses_package(code_text, [pkg])
            ):
                issues.append(
                    Issue(
                        severity="medium",
                        category=Cat.SEMANTIC,
                        node_id=nid,
                        node_label=node_label,
                        notebook_path=nb_rel,
                        detail=(
                            f"B4c declara mode=sdk para {host} pero el paquete "
                            f"`{pkg}` no aparece en la traducción del nodo"
                        ),
                    )
                )

        # El nodo llamaba a la API y la traducción lee la tabla que esa misma
        # API debía poblar: corre sin fallar y entrega datos de la corrida previa.
        if (
            sas_f["proc_http"]
            and http_dest_tables
            and not (py_has_http or py_has_sdk)
            and (
                py_reads_table(mapped_text, http_dest_tables)
                or py_reads_table(code_text, http_dest_tables)
            )
        ):
            issues.append(
                Issue(
                    severity="high",
                    category=Cat.SEMANTIC,
                    node_id=nid,
                    node_label=node_label,
                    notebook_path=nb_rel,
                    detail=(
                        "PROC HTTP appears to be replaced by a SQL read of "
                        f"{', '.join(http_dest_tables)} — the table the HTTP flow "
                        "itself populates — semantic drift"
                    ),
                )
            )

        # Semántica de escritura: la traducción replica la del SAS — no inventa.
        # La reescritura en sitio (copia a #tmp → DELETE → re-INSERT) no cuenta:
        # la tabla queda con las mismas filas, ver `delete_is_table_rewrite`.
        if (
            sas_f["db_append"]
            and not sas_f["db_delete"]
            and py_f_cell["delete_from"]
            and not delete_is_table_rewrite(mapped_text)
        ):
            issues.append(
                Issue(
                    severity="high",
                    category=Cat.SEMANTIC,
                    node_id=nid,
                    node_label=node_label,
                    notebook_path=nb_rel,
                    detail=(
                        "El SAS original ACUMULA (PROC APPEND/INSERT INTO sin DELETE) "
                        "pero la traducción agrega DELETE FROM — cambia la semántica de "
                        "escritura. Idempotencia por periodo es una mejora M-xxx que "
                        "aprueba el usuario, no una decisión del traductor."
                    ),
                )
            )
        if (
            sas_f["sql_create_table"]
            and not sas_f["db_append"]
            and py_f_cell["append_write"]
            and not py_f_cell["delete_from"]
            and not py_f_cell["select_into"]
        ):
            issues.append(
                Issue(
                    severity="medium",
                    category=Cat.SEMANTIC,
                    node_id=nid,
                    node_label=node_label,
                    notebook_path=nb_rel,
                    detail=(
                        "El SAS original REEMPLAZA la tabla (CREATE TABLE) pero la "
                        "traducción hace append sin DELETE previo — re-ejecutar "
                        "duplicaría filas que SAS no duplicaba."
                    ),
                )
            )

        if sas_f["macro_user_pass"] and not (py_f_cell["env_secret"] or py_f_nb["env_secret"]):
            issues.append(
                Issue(
                    severity="medium",
                    category=Cat.SECURITY,
                    node_id=nid,
                    node_label=node_label,
                    notebook_path=nb_rel,
                    detail=(
                        "SAS uses &user/&password but Python translation has no "
                        "env-secret handling pattern"
                    ),
                )
            )

        if sas_f["proc_import"] and not (py_f_cell["read_file"] or py_f_nb["read_file"]):
            issues.append(
                Issue(
                    severity="medium",
                    category=Cat.SEMANTIC,
                    node_id=nid,
                    node_label=node_label,
                    notebook_path=nb_rel,
                    detail="SAS PROC IMPORT found but Python translation has no read_excel/read_csv pattern",
                )
            )

        if (sas_f["proc_gplot"] or sas_f["proc_gchart"]) and not (
            py_f_cell["plot_like"] or py_f_nb["plot_like"]
        ):
            issues.append(
                Issue(
                    severity="medium",
                    category=Cat.SEMANTIC,
                    node_id=nid,
                    node_label=node_label,
                    notebook_path=nb_rel,
                    detail="SAS graph PROC (GPLOT/GCHART) found but Python translation has no plotting pattern",
                )
            )

        if sas_f["proc_compare"] and not (py_f_cell["compare_like"] or py_f_nb["compare_like"]):
            issues.append(
                Issue(
                    severity="medium",
                    category=Cat.SEMANTIC,
                    node_id=nid,
                    node_label=node_label,
                    notebook_path=nb_rel,
                    detail="SAS PROC COMPARE found but Python translation has no compare/diff pattern",
                )
            )

        # Runtime safety check: dataframe is mutated but never initialized.
        for df_name in heuristics["runtime_df_checks"]:
            if (df_name in mapped_text) and (f"{df_name}[" in mapped_text or f"{df_name}." in mapped_text):
                has_define = bool(re.search(rf"\b{re.escape(df_name)}\s*=", code_text))
                if not has_define:
                    issues.append(
                        Issue(
                            severity="high",
                            category=Cat.RUNTIME,
                            node_id=nid,
                            node_label=node_label,
                            notebook_path=nb_rel,
                            detail=(
                                f"{df_name} is referenced/mutated but not initialized in notebook "
                                "(risk of NameError at execution)"
                            ),
                        )
                    )

    sev_counts = {"high": 0, "medium": 0, "low": 0}
    for i in issues:
        sev_counts[i.severity] = sev_counts.get(i.severity, 0) + 1

    report = {
        "generated_at": datetime.now(UTC).isoformat(),
        "summary": {
            "nodes_total": len(node_by_id),
            "nodes_in_scope": len(node_by_id) - len(ignored_present) - len(deferred_present),
            "ignored_count": len(ignored_present),
            "deferred_count": len(deferred_present),
            "mappings_total": len(map_by_id),
            "missing_mapping_count": len(missing_mapping),
            "extra_mapping_count": len(extra_mapping),
            "issues_total": len(issues),
            "issues_by_severity": sev_counts,
        },
        "ignored_nodes": ignored_present,
        "deferred_nodes": deferred_present,
        "issues": [asdict(i) for i in issues],
    }

    out_json = state_dir / "node_translation_audit.json"
    out_md = state_dir / "node_translation_audit.md"
    dump_json(out_json, report)

    lines: list[str] = []
    lines.append("# Node Translation Audit")
    lines.append("")
    lines.append(f"Generated at: {report['generated_at']}")
    lines.append("")
    s = report["summary"]
    lines.append(f"- Nodes total: {s['nodes_total']}")
    lines.append(
        f"- Nodes in scope: {s['nodes_in_scope']} (ignored by user: {s['ignored_count']}, "
        f"deferred to a later batch: {s['deferred_count']})"
    )
    lines.append(f"- Mappings total: {s['mappings_total']}")
    lines.append(f"- Missing mapping: {s['missing_mapping_count']}")
    lines.append(f"- Extra mapping: {s['extra_mapping_count']}")
    lines.append(f"- Issues total: {s['issues_total']}")
    lines.append(
        f"- High: {s['issues_by_severity']['high']} | Medium: {s['issues_by_severity']['medium']} | Low: {s['issues_by_severity']['low']}"
    )
    lines.append("")
    if ignored_present:
        lines.append("## Ignored nodes (user decision, excluded from coverage)")
        lines.append("")
        for nid in ignored_present:
            label = node_by_id.get(nid, {}).get("label", "")
            lines.append(f"- {nid} ({label})")
        lines.append("")
    if deferred_present:
        # No es lo mismo que ignorado: estos nodos SE VAN a migrar, en otro
        # lote. Sin esta sección, "falta el 60% de los nodos" se leería como
        # una migración incompleta en vez de una en curso.
        lines.append("## Deferred nodes (flujos que este lote no traduce todavía)")
        lines.append("")
        for nid in deferred_present:
            n = node_by_id.get(nid, {})
            flujo = n.get("pfd_label") or n.get("pfd_id") or "?"
            lines.append(f"- {nid} ({n.get('label', '')}) — flujo {flujo}")
        lines.append("")
    lines.append(_issue_list_to_md(issues))

    atomic_write_text(out_md, "\n".join(lines) + "\n")

    # Interfaz de MÁQUINA del script; dentro del grafo el resumen legible
    # ya está en node_translation_audit.md.
    if not quiet:
        print(json.dumps(report["summary"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
