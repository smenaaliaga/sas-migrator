"""Runners LLM por fase — la rama no-stub de los nodos del grafo.

Cada runner es función de (state_dir, workspace): lee artefactos de state/,
llama al caller estructurado y escribe los MISMOS artefactos que el stub, con
los mismos contratos que exigen los gates. Un NeedsHuman se registra en
state/needs_human.yaml (el gate de la fase bloquea) y el runner sigue con el
resto — nunca silencio, nunca un crash por contenido.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from pydantic import ValidationError

from sas_migrator.core import batches
from sas_migrator.core.assembly.notebook import DATA_ROOT_DEFAULT
from sas_migrator.core.models.translation import Confidence, NodeTranslation
from sas_migrator.core.utils import fsio
from sas_migrator.core.utils.fsio import dump_json as _dump_json
from sas_migrator.core.utils.needs_human import record as record_needs_human
from sas_migrator.core.utils.needs_human import resolve_fixed as resolve_needs_human
from sas_migrator.core.utils.node_io import load_node
from sas_migrator.llm import prompt_builder, runtime
from sas_migrator.llm.contracts import (
    DiagnosesOut,
    DocOut,
    FileMappingBatch,
    ImprovementsOut,
    PfdAnalysisOut,
)
from sas_migrator.llm.errors import NeedsHuman

# Techo de código SAS por llamada de traducción. Un nodo más grande NO se corta
# — se parte por frontera de PROC/DATA (ver `split_sas_blocks`) y, si ni así
# entra, va a needs_human. Truncar en silencio produce traducciones que parecen
# completas y cubren una fracción del nodo.
#
# El techo NO lo fija la ventana de contexto (los modelos actuales entran de
# sobra) sino la RESISTENCIA de salida: medido en producción, un nodo de 144k
# chars entra entero en el prompt y el modelo devuelve 2.826 tokens — traduce
# los primeros pasos con fidelidad y cierra con algo plausible. No trunca:
# abrevia, y eso ningún stop_reason lo reporta. Con 120k solo se partía 1 nodo
# de 84; con 40k se parten los 9 que colapsaban, y cada tramo es una tarea que
# el modelo sí termina. El costo es más llamadas (el system va cacheado).
#
# Piso práctico: `split_sas_blocks` devuelve [] si UN bloque PROC/DATA supera
# el techo, y el nodo cae a needs_human(node_code_too_large). Antes de bajarlo
# más, medir el bloque individual más grande del proyecto.
MAX_CODE_CHARS = 40_000

# Reintentos de traducción por fallo de chequeo estático. El modelo recibe el
# motivo exacto del rechazo, así que un segundo intento tiene información nueva
# —no es la misma tirada otra vez—. Pasado el techo va a needs_human: insistir
# más gasta tokens en un nodo que el modelo no está resolviendo.
MAX_TRANSLATION_RETRIES = 2

# En el prompt de ANÁLISIS entran todos los nodos de un PFD a la vez, y el
# objetivo es revisar (clasificar, detectar mejoras), no reproducir el código.
# El extracto por nodo y el techo del PFD entero se configuran por proyecto
# (llm.analysis_excerpt_chars / llm.analysis_total_chars); el piso por nodo
# no — debajo de él ya no queda código que analizar.
ANALYSIS_EXCERPT_MIN = 2_000


def _load_json(path: Path):
    # required=True: acá los artefactos los garantizan los gates previos — un
    # faltante es un bug de secuencia, no un estado tolerable.
    return fsio.load_json(path, required=True)


def _seeded_improvements(state_dir: Path) -> list[dict]:
    """Fichas M-xxx escritas a mano en ``state/improvements_seed.yaml``.

    La fase 2 sobrescribe improvements_proposed.yaml, así que una ficha que el
    LLM no puede derivar de la evidencia (una decisión de arquitectura, p. ej.
    usar un SDK oficial en vez de la llamada HTTP cruda) necesita esta puerta.
    Se validan contra Improvement como cualquier otra y entran siempre como
    ``proposed``: sembrar una ficha NO la aprueba, solo garantiza que la
    entrevista B5 te la pregunte.
    """
    path = state_dir / "improvements_seed.yaml"
    if not path.exists():
        return []
    from sas_migrator.core.models.analysis import Improvement

    doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    seeded = []
    for raw in doc.get("improvements", []):
        if not isinstance(raw, dict):
            continue
        data = json.loads(Improvement.model_validate({**raw, "status": "proposed"}).model_dump_json())
        seeded.append(data)
    return seeded


def _node_code(state_dir: Path, node_id: str) -> str:
    """Código SAS COMPLETO del nodo. Nunca recorta: la decisión de qué hacer
    con un nodo que no entra en un prompt es de quien arma ese prompt."""
    path = state_dir / "nodes" / f"{node_id}.json"
    if not path.exists():
        return ""
    return str((load_node(path, required=True) or {}).get("code") or "")


def _user_note(state_dir: Path, node_id: str) -> str | None:
    """Descripción manual del nodo escrita en la entrevista (translation_notes).

    Para una tarea nativa de EG o un nodo sin código, es la ÚNICA información
    que existe — se escribía en nodes/<id>.json y ningún consumidor la leía:
    el traductor recibía "(sin código)" y la promesa de la tarjeta («lo
    traducimos con tu descripción») era mentira.
    """
    path = state_dir / "nodes" / f"{node_id}.json"
    if not path.exists():
        return None
    note = str((load_node(path) or {}).get("translation_notes") or "").strip()
    return note or None


def _node_excerpt(state_dir: Path, node_id: str, limit: int) -> str:
    """Extracto para prompts de revisión, con el recorte declarado en el texto.

    Un modelo que recibe código cortado sin avisar cree estar viendo el nodo
    entero; si lo sabe, puede decirlo en su review.
    """
    code = _node_code(state_dir, node_id)
    if len(code) <= limit:
        return code
    faltan = len(code) - limit
    return (
        f"{code[:limit]}\n"
        f"/* ⚠ EXTRACTO: se omitieron {faltan} caracteres ({len(code)} en total). "
        f"No concluyas que el nodo termina acá. */"
    )


# Frontera de bloque SAS: el inicio de un PROC/DATA de primer nivel. Cortar en
# cualquier otro lado parte una sentencia al medio.
_SAS_BLOCK_START = re.compile(r"^[ \t]*(?:PROC|DATA)\b", re.IGNORECASE | re.MULTILINE)


def split_sas_blocks(code: str, limit: int) -> list[str]:
    """Parte el código en trozos de ``<= limit`` cortando SOLO entre bloques.

    Las fronteras se buscan sobre ``mask_noncode(code)`` (misma longitud, con
    comentarios y strings blanqueados): un ``/* proc sort viejo */`` o un
    ``'PROC'`` dentro de un string no son bloques — cortar ahí partía una
    sentencia al medio. Devuelve ``[]`` si un bloque individual ya excede el
    techo: sin corte honesto posible, el nodo va a needs_human, no se traduce
    a medias.
    """
    if len(code) <= limit:
        return [code] if code else []

    from sas_migrator.core.parser.tokenizer import mask_noncode

    cortes = [m.start() for m in _SAS_BLOCK_START.finditer(mask_noncode(code))]
    if not cortes or cortes[0] > limit:
        return []  # ni el preámbulo entra: sin frontera utilizable
    bloques = [
        code[ini:fin]
        for ini, fin in zip([0, *cortes], [*cortes, len(code)], strict=True)
        if ini < fin
    ]
    if any(len(b) > limit for b in bloques):
        return []  # un solo PROC/DATA más grande que el techo

    trozos: list[str] = []
    actual = ""
    for bloque in bloques:
        if actual and len(actual) + len(bloque) > limit:
            trozos.append(actual)
            actual = bloque
        else:
            actual += bloque
    if actual:
        trozos.append(actual)
    return trozos


# ── Pool con progreso, compartido por las fases que llaman al LLM en lote ───

def _correr_con_progreso(
    items: list,
    trabajo,
    *,
    etiqueta,
    max_workers: int,
) -> list[tuple]:
    """Aplica ``trabajo`` a cada item, en paralelo, anunciando progreso.

    Una fase de N llamadas al LLM sin señal de vida es una caja negra de
    minutos: el usuario no distingue "trabajando" de "colgado". Se anuncia el
    ARRANQUE además del cierre porque un item grande son varios minutos, y
    avisar solo al terminar deja la consola muda todo ese rato. El número es la
    posición FIJA del item, así que las dos líneas de un mismo item se aparean
    aunque en paralelo salgan intercaladas con las de otros.

    Va a stderr para no ensuciar el JSON de resumen que va a stdout.

    Con ``max_workers > 1`` el PRIMER item va solo: escribe el prompt cache que
    el resto lee, y N requests simultáneos no pueden leer lo que otro todavía
    está escribiendo.

    Devuelve ``[(item, resultado), …]`` en orden de completado. Un resultado
    ``None`` se reporta como fallo — se asume que ``trabajo`` ya registró el
    needs_human correspondiente.

    Vive acá y no en cada fase para que el formato no pueda divergir: dos
    implementaciones del mismo progreso terminan imprimiendo distinto.
    """
    import sys
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor, as_completed

    total = len(items)
    done = 0
    log_lock = threading.Lock()
    resultados: list[tuple] = []

    def _uno(indice: int, item):
        nonlocal done
        with log_lock:
            print(f"  → [{indice}/{total}] {etiqueta(item)} …", file=sys.stderr, flush=True)
        inicio = time.monotonic()
        resultado = trabajo(item)
        segundos = time.monotonic() - inicio
        with log_lock:
            done += 1
            marca = "ok" if resultado is not None else "FALLÓ (needs_human)"
            print(
                f"  ✔ [{indice}/{total}] {etiqueta(item)}: {marca}"
                f" · {segundos:.0f}s · {done}/{total} listos",
                file=sys.stderr, flush=True,
            )
        return item, resultado

    if max_workers <= 1 or total <= 1:
        return [_uno(i, item) for i, item in enumerate(items, start=1)]

    # El primero calienta el cache; el resto va por pool.
    resultados.append(_uno(1, items[0]))
    executor = ThreadPoolExecutor(max_workers=max_workers)
    try:
        futures = [
            executor.submit(_uno, i, item)
            for i, item in enumerate(items[1:], start=2)
        ]
        for future in as_completed(futures):
            resultados.append(future.result())
    except BaseException:
        # Ctrl-C (o un crash): cancelar lo no arrancado y salir. Lo que cada
        # trabajo ya persistió queda — retomar no lo repite.
        executor.shutdown(wait=False, cancel_futures=True)
        raise
    executor.shutdown(wait=True)
    return resultados


# ── Fase 2: análisis (map por PFD + reduce de mejoras) ──────────────────────

def run_analysis(state_dir: Path, workspace: Path) -> dict:
    state_dir = Path(state_dir)
    caller = runtime.get_caller(workspace)
    index = _load_json(state_dir / "nodes_index.json")
    nodes = index.get("nodes", [])

    by_pfd: dict[str, list[dict]] = {}
    for n in nodes:
        by_pfd.setdefault(str(n.get("pfd_id") or "sin_pfd"), []).append(n)

    reviews_dir = state_dir / "analysis_reviews"
    reviews_dir.mkdir(exist_ok=True)
    summary_path = state_dir / "flow_summary.json"
    summary = _load_json(summary_path)
    flows_by_pfd = {f.get("pfd_id"): f for f in summary.get("flows", [])}

    import threading

    from sas_migrator.core.config import load_project_config

    cfg_llm = load_project_config(workspace).llm
    max_workers = max(1, int(cfg_llm.max_workers))
    excerpt_chars = int(cfg_llm.analysis_excerpt_chars)
    total_chars = int(cfg_llm.analysis_total_chars)
    summary_lock = threading.Lock()  # flow_summary es UN dict compartido

    def _label(pfd_id: str) -> str:
        # El pfd_id (ProcessFlowContainer-2o1NZYl9FKnoVXKH) es ilegible: el
        # nombre que el usuario le puso al flujo en EG dice de qué se trata.
        return str(by_pfd[pfd_id][0].get("pfd_label") or pfd_id)

    def _etiqueta(pfd_id: str) -> str:
        return f"{_label(pfd_id)} ({len(by_pfd[pfd_id])} nodos)"

    def _flujo_completo(pfd_id: str) -> bool:
        """¿El archivo en disco ya tiene nota para TODOS los nodos del flujo?

        Y su descripción de negocio, cuando el gate 2 la exige: las reviews se
        escriben por flujo pero el summary se persiste al final de la fase, así
        que un Ctrl-C entremedio deja reviews sin descripción — retomar ese
        flujo sin pedirla lo dejaría bloqueando para siempre.
        """
        flow = flows_by_pfd.get(pfd_id) or {}
        if flow.get("migratable_candidate") and not str(flow.get("description") or "").strip():
            return False
        try:
            doc = fsio.load_json(reviews_dir / f"{pfd_id}.json") or {}
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return False  # ilegible = no ganado; se vuelve a pedir
        con_nota = {
            str(r.get("node_id") or "").strip()
            for r in doc.get("reviews", [])
            if str(r.get("note") or "").strip()
        }
        return all(str(n["id"]) in con_nota for n in by_pfd[pfd_id])

    def _prompt_flujo(pfd_id: str, pfd_nodes: list[dict], aviso: str = "") -> str:
        head = prompt_builder.header_line(
            {"pfd_id": pfd_id, "node_ids": [str(n["id"]) for n in pfd_nodes]}
        )
        # Cap del PFD entero: N nodos × extracto no puede pasar el techo total.
        limite = excerpt_chars
        aviso_reparto = ""
        if limite * len(pfd_nodes) > total_chars:
            limite = max(ANALYSIS_EXCERPT_MIN, total_chars // len(pfd_nodes))
            aviso_reparto = (
                f"\n⚠ PFD grande ({len(pfd_nodes)} nodos): el extracto por nodo "
                f"se acotó a {limite} caracteres para que el flujo entero entre "
                "en un prompt. Los recortes se anuncian dentro de cada nodo.\n"
            )
        body = "\n\n".join(
            f"### {n['id']} — {n.get('label', '')} ({n.get('node_type', '?')})\n"
            "```sas\n"
            f"{_node_excerpt(state_dir, str(n['id']), limite)}\n```"
            for n in pfd_nodes
        )
        return f"{head}\n{aviso}\n{aviso_reparto}{body}"

    def _do_pfd(pfd_id: str) -> bool | None:
        pfd_nodes = by_pfd[pfd_id]
        expected_ids = [str(n["id"]) for n in pfd_nodes]
        por_id = {str(n["id"]): n for n in pfd_nodes}
        notas: dict[str, str] = {}
        descripcion = ""

        def _pedir(nodes: list[dict], aviso: str = "") -> PfdAnalysisOut:
            return caller.call(
                task="analysis_reviews",
                system_blocks=prompt_builder.build_analysis_system(),
                user_content=_prompt_flujo(pfd_id, nodes, aviso),
                output_model=PfdAnalysisOut,
            )

        def _cosechar(out: PfdAnalysisOut) -> None:
            nonlocal descripcion
            for r in out.reviews:
                if r.node_id in por_id and str(r.note or "").strip():
                    notas[r.node_id] = r.note
            if not descripcion:
                descripcion = out.flow_description

        try:
            _cosechar(_pedir(pfd_nodes))
            faltantes = [nid for nid in expected_ids if nid not in notas]
            if faltantes:
                # El modelo devolvió menos notas que nodos. Pedir el flujo
                # entero de nuevo repetiría el mismo salto y tiraría lo bueno:
                # el reintento va SOLO con los omitidos, que además reciben el
                # extracto completo por ser pocos. Sin esto el flujo se daba por
                # "ok" con un nodo sin revisar y el gate 2 —que cuenta nodos, no
                # flujos— bloqueaba la corrida al final de la fase.
                _cosechar(
                    _pedir(
                        [por_id[nid] for nid in faltantes],
                        aviso=(
                            "\n⚠ REINTENTO: la respuesta anterior de este flujo "
                            f"omitió {len(faltantes)} nodo(s). Devuelve una nota "
                            "para CADA node_id de esta lista, sin excepción.\n"
                        ),
                    )
                )
        except NeedsHuman as exc:
            record_needs_human(
                state_dir, phase=2, task="analysis_reviews", node_id=None,
                reason=exc.reason, detail=f"PFD {pfd_id}: {exc.detail}",
                attempts=exc.attempts,
            )
            return None
        except Exception as exc:
            # Mismo aislamiento que la traducción: un APIError en un flujo no
            # cancela el análisis de los demás.
            if not _is_api_error(exc):
                raise
            record_needs_human(
                state_dir, phase=2, task="analysis_reviews", node_id=None,
                reason="api_error",
                detail=f"PFD {pfd_id}: {type(exc).__name__}: {exc}",
            )
            return None

        # Un archivo por flujo: independientes, sin lock. El nombre del archivo
        # es el pfd_id (ancla estable), así que el label va DENTRO: sin él hay
        # que cruzar con nodes_index.json para saber de qué flujo se trata.
        # Se escribe aunque falte alguno: lo que el modelo sí revisó está pago,
        # y la corrida siguiente lo retoma.
        _dump_json(
            reviews_dir / f"{pfd_id}.json",
            {
                "pfd_id": pfd_id,
                "pfd_label": _label(pfd_id),
                "reviews": [
                    {"node_id": nid, "note": notas[nid]}
                    for nid in expected_ids
                    if nid in notas
                ],
            },
        )
        faltantes = [nid for nid in expected_ids if nid not in notas]
        if faltantes:
            record_needs_human(
                state_dir, phase=2, task="analysis_reviews", node_id=faltantes[0],
                reason="incomplete_coverage",
                detail=(
                    f"PFD {pfd_id} ({_label(pfd_id)}): el analista no devolvió "
                    f"nota para {len(faltantes)} de {len(expected_ids)} nodos "
                    f"tras el reintento: {', '.join(faltantes)}"
                ),
                attempts=2,
            )
            return None
        with summary_lock:
            flow = flows_by_pfd.get(pfd_id)
            if flow is not None and not str(flow.get("description") or "").strip():
                flow["description"] = descripcion
        return True

    # Un flujo por llamada (no un nodo), así que son pocas y grandes: 84 nodos
    # de un proyecto real son 17 llamadas. El orden de completado varía con el
    # pool, pero cada flujo escribe su propio archivo y el summary se persiste
    # al final — el resultado en disco es el mismo con cualquier max_workers.
    # El anuncio de con qué corre cada tarea va ANTES del bloque de progreso:
    # dentro del primer item se leía como propiedad de ese item, no de la fase.
    caller.anunciar_config("analysis_reviews", "improvements")
    # Retomar como la fase 6: un flujo cuyo archivo ya cubre TODOS sus nodos es
    # artefacto GANADO (core/reset.py) y no se vuelve a pedir. Sin esto, volver
    # por UN flujo incompleto costaba las 17 llamadas del proyecto entero.
    # Para rehacer uno igual: `sas-migrator rewind -p 2 -n <pfd_id>`.
    retomados = [p for p in sorted(by_pfd) if _flujo_completo(p)]
    pendientes = [p for p in sorted(by_pfd) if p not in set(retomados)]
    if retomados:
        import sys

        print(
            f"  ↩ {len(retomados)}/{len(by_pfd)} flujos ya analizados: se retoman "
            "de state/analysis_reviews/",
            file=sys.stderr, flush=True,
        )
    resultados = _correr_con_progreso(
        pendientes, _do_pfd, etiqueta=_etiqueta, max_workers=max_workers
    )
    pfds_ok = len(retomados) + sum(1 for _, ok in resultados if ok)

    _dump_json(summary_path, summary)

    # Reduce: fichas M-xxx desde la evidencia (más las sembradas a mano).
    evidence = _load_json(state_dir / "analysis_evidence.json")
    smells = _load_json(state_dir / "code_smells.json")
    smell_cats = sorted(
        {str(s.get("category", "")).strip() for s in smells.get("smells", []) if s.get("category")}
    )
    head = prompt_builder.header_line({"smell_categories": smell_cats})
    user = (
        f"{head}\n\n## analysis_evidence.json\n```json\n"
        + prompt_builder.json_excerpt(evidence, 40_000)
        + "\n```\n\n## code_smells.json (resumen)\n```json\n"
        + json.dumps(smells.get("summary", {}), ensure_ascii=False)
        + "\n```\n"
    )
    try:
        out = caller.call(
            task="improvements",
            system_blocks=prompt_builder.build_improvements_system(),
            user_content=user,
            output_model=ImprovementsOut,
        )
        improvements = list(_seeded_improvements(state_dir))
        seen = {str(i.get("id")) for i in improvements}
        for imp in out.improvements:
            data = json.loads(imp.model_dump_json())
            data["status"] = "proposed"  # la decisión es del usuario, siempre
            if str(data.get("id")) in seen:  # una semilla con el mismo id manda
                continue
            improvements.append(data)
        doc = {
            "improvements": improvements,
            "category_scan_summary": {v.category: v.verdict for v in out.category_scan},
        }
        fsio.dump_yaml(state_dir / "improvements_proposed.yaml", doc)
    except NeedsHuman as exc:
        record_needs_human(
            state_dir, phase=2, task="improvements", reason=exc.reason,
            detail=exc.detail, attempts=exc.attempts,
        )

    return {"pfds_ok": pfds_ok, "pfds_total": len(by_pfd)}


# ── Fase 3: matching archivo↔nodo ───────────────────────────────────────────

def run_matching(state_dir: Path, workspace: Path) -> dict:
    state_dir = Path(state_dir)
    profiles_path = state_dir / "profile_report.json"
    profiles = []
    if profiles_path.exists():
        doc = _load_json(profiles_path)
        profiles = doc if isinstance(doc, list) else doc.get("profiles", [])

    if not profiles:
        _dump_json(state_dir / "file_mapping.json", {"mappings": []})
        return {"mappings": 0, "llm": False}

    index = _load_json(state_dir / "nodes_index.json")
    node_summaries = [
        {
            "id": n["id"],
            "label": n.get("label", ""),
            "node_type": n.get("node_type", ""),
            "placement": n.get("placement"),
            "flags": n.get("flags", {}),
        }
        for n in index.get("nodes", [])
    ]
    head = prompt_builder.header_line(
        {"files": [str(p.get("file_path", "")) for p in profiles]}
    )
    user = (
        f"{head}\n\n## Perfiles\n```json\n"
        + prompt_builder.json_excerpt(profiles, 40_000)
        + "\n```\n\n## Nodos\n```json\n"
        + prompt_builder.json_excerpt(node_summaries, 40_000)
        + "\n```\n"
    )
    caller = runtime.get_caller(workspace)
    try:
        out = caller.call(
            task="matching",
            system_blocks=prompt_builder.build_matching_system(),
            user_content=user,
            output_model=FileMappingBatch,
        )
        mappings = [json.loads(m.model_dump_json()) for m in out.mappings]
    except NeedsHuman as exc:
        record_needs_human(
            state_dir, phase=3, task="matching", reason=exc.reason,
            detail=exc.detail, attempts=exc.attempts,
        )
        # Fallback honesto: todo pendiente de confirmación humana.
        mappings = [
            {
                "file_path": str(p.get("file_path", "")),
                "node_id": None,
                "role": "unknown",
                "confidence": 0.0,
                "reasons": ["matching LLM falló — confirmar a mano (needs_human)"],
                "needs_confirmation": True,
            }
            for p in profiles
        ]
    _dump_json(state_dir / "file_mapping.json", {"mappings": mappings})
    if profiles and not (state_dir / "column_mapping.yaml").exists():
        fsio.dump_yaml(state_dir / "column_mapping.yaml", {"mappings": []})
    return {"mappings": len(mappings), "llm": True}


# ── Fase 6: traducción por nodo + ensamblado ────────────────────────────────

def merge_translations(partes: list[NodeTranslation]) -> NodeTranslation:
    """Fusiona las traducciones de las partes de un nodo en una sola.

    Las celdas se concatenan en orden (el orden de ejecución del SAS original);
    los imports se deduplican conservando la primera aparición. La confianza es
    la MÍNIMA de las partes: un nodo partido no es más confiable que su tramo
    más dudoso.
    """
    if len(partes) == 1:
        return partes[0]

    base = partes[0]
    imports: list[str] = []
    for parte in partes:
        for linea in parte.imports:
            if linea not in imports:
                imports.append(linea)

    orden = [Confidence.LOW, Confidence.MEDIUM, Confidence.HIGH]
    peor = min(partes, key=lambda p: orden.index(p.confidence)).confidence

    warnings = [
        f"NODO PARTIDO: se tradujo en {len(partes)} partes por tamaño; el corte "
        "se hizo entre bloques PROC/DATA. Revisar que las variables compartidas "
        "entre partes se sigan llamando igual."
    ]
    for i, parte in enumerate(partes, start=1):
        warnings.extend(f"[parte {i}/{len(partes)}] {w}" for w in parte.warnings)

    # Trazabilidad de TODOS los tramos, no solo del primero: el mapping y la
    # auditoría leen esto — quedarse con la parte 1 escondía qué más hace el nodo.
    def _unicos(valores: list[str]) -> list[str]:
        vistos: list[str] = []
        for v in valores:
            v = v.strip()
            if v and v not in vistos:
                vistos.append(v)
        return vistos

    from sas_migrator.core.models.translation import Traceability

    construct = " + ".join(_unicos([p.traceability.sas_construct for p in partes]))
    regla = " / ".join(_unicos([p.traceability.business_rule for p in partes]))

    return base.model_copy(update={
        "imports": imports,
        "cells": [c for parte in partes for c in parte.cells],
        "confidence": peor,
        "warnings": warnings,
        "traceability": Traceability(sas_construct=construct, business_rule=regla),
    })


def _review_notes(state_dir: Path) -> dict[str, str]:
    """node_id → nota del analista (fase 2), desde state/analysis_reviews/*.json.

    El criterio del code-analyst se pagaba en la fase 2 y después nadie se lo
    daba al traductor: la nota que dice "ojo: este nodo depende del período
    cargado" moría en un archivo que solo leía la entrevista.
    """
    notes: dict[str, str] = {}
    reviews_dir = state_dir / "analysis_reviews"
    if not reviews_dir.exists():
        return notes
    for path in sorted(reviews_dir.glob("*.json")):
        try:
            doc = fsio.load_json(path) or {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue  # una review ilegible no puede frenar la traducción
        for r in doc.get("reviews", []):
            nid = str(r.get("node_id") or "")
            note = str(r.get("note") or "").strip()
            if nid and note:
                notes[nid] = note
    return notes


# Dependencias listadas en el contexto de un nodo. Más allá de este techo el
# prompt crece sin que el modelo pueda usarlas todas; el recorte se anuncia.
# Configurable por proyecto: translation.max_deps_in_context.
MAX_DEPS_IN_CONTEXT = 12


def _deps_context(
    target: dict,
    targets_by_id: dict[str, dict],
    cap: int = MAX_DEPS_IN_CONTEXT,
    dep_variables: Callable[[str], set[str]] | None = None,
) -> dict | None:
    """Qué DataFrames/tablas deja cada dependencia del nodo (cap declarado).

    El cap existe porque el prompt no puede crecer sin techo, pero cortar por
    el orden del plan —``sorted()`` sobre ids aleatorios de EG— elegía las 12
    dependencias por accidente alfabético. En un lote real de 28 nodos, 6
    perdieron así al ÚNICO productor de un dataset que consumían, y el modelo
    terminó adivinando el nombre del DataFrame (``comparar_programa`` por
    ``compara_programa``, que voló el ensamblado por ``undefined_name``) o
    inventando una tabla en la BD para leerlo.

    Ahora entran PRIMERO las dependencias que producen algo de
    ``input_datasets``; el resto rellena hasta el cap. Dentro de cada grupo se
    conserva el orden del plan, así que el prompt sigue siendo determinista.

    ``dep_variables``: los nombres que las celdas ya traducidas de una
    dependencia dejan ligados. Confirma el nombre REAL de la variable en vez de
    que el modelo derive el snake_case de memoria.
    """
    deps = [str(d) for d in (target.get("dependencies") or []) if d in targets_by_id]
    consumidos = {str(d).upper() for d in (target.get("input_datasets") or [])}

    def deja_algo_que_consumo(dep_target: dict) -> set[str]:
        deja = {str(o).upper() for o in (dep_target.get("output_datasets") or [])}
        deja |= {str(o).upper() for o in (dep_target.get("output_tables") or [])}
        return deja & consumidos

    directas = [d for d in deps if deja_algo_que_consumo(targets_by_id[d])]
    resto = [d for d in deps if d not in set(directas)]
    elegidas = (directas + resto)[:cap]

    ctx: dict[str, object] = {}
    for dep in elegidas:
        dep_target = targets_by_id[dep]
        entrada: dict[str, object] = {
            "label": dep_target.get("node_label", ""),
            "deja_datasets": dep_target.get("output_datasets", []),
            "deja_tablas_bd": dep_target.get("output_tables", []),
        }
        aporta = sorted(deja_algo_que_consumo(dep_target))
        if aporta:
            entrada["produce_lo_que_este_nodo_consume"] = aporta
        if dep_variables is not None:
            ligados = dep_variables(dep)
            en_memoria = {
                str(ds): _dataset_variable(ds)
                for ds in (dep_target.get("output_datasets") or [])
                if _dataset_variable(ds) in ligados
            }
            if en_memoria:
                # El nombre REAL con el que quedó en el notebook, no el que el
                # modelo deduciría del dataset SAS.
                entrada["en_memoria"] = en_memoria
        ctx[dep] = entrada
    omitidas = len(deps) - len(elegidas)
    if omitidas > 0:
        detalle = (
            "todas producen datasets que este nodo consume: subí "
            "translation.max_deps_in_context"
            if len(directas) > cap
            else "ninguna produce un dataset que este nodo consuma"
        )
        ctx["_omitidas"] = f"{omitidas} dependencias más no listadas ({detalle})"
    return ctx or None


def _dataset_variable(dataset: str) -> str:
    """Nombre Python del dataset según el contrato: ``WORK.VENTAS`` → ``ventas``."""
    return str(dataset).split(".")[-1].lower()


def _dep_bound_names(trans_dir: Path, dep_id: str) -> set[str]:
    """Nombres que la traducción YA persistida de ``dep_id`` deja definidos.

    Se relee del disco en cada nodo a propósito: con ``llm.max_workers`` > 1 una
    dependencia puede terminar mientras este nodo espera turno, y el dict en
    memoria del caller recién se completa al final de la fase.
    """
    from sas_migrator.core.validation.symbols import undefined_in_cells

    path = trans_dir / f"{dep_id}.json"
    if not path.exists():
        return set()
    try:
        nt = NodeTranslation.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValidationError):
        return set()  # una traducción ilegible no puede frenar al consumidor
    return undefined_in_cells(list(nt.cells), set())[1]


def _approved_improvements(state_dir: Path) -> list[dict]:
    """Catálogo de mejoras M-xxx APROBADAS, para el bloque system del proyecto."""
    doc = fsio.load_yaml(state_dir / "approved_improvements.yaml") or {}
    out = []
    for item in doc.get("improvements", []):
        if not isinstance(item, dict):
            continue
        if str(item.get("status", "")).lower() != "approved":
            continue
        out.append({
            "id": item.get("id", ""),
            "title": item.get("title", ""),
            "description": item.get("description", ""),
            "affected_nodes": item.get("affected_nodes", []),
        })
    return out


@dataclass
class TranslationSetup:
    """Insumos compartidos de la fase de traducción (y la re-traducción de F9)."""

    system: list[str]
    db_aliases: list[str]
    allowed: list[str]
    verify_mode: str  # off | low | all
    max_workers: int = 1
    cell_logging: bool = False  # decisión B5b, viaja en el plan
    db_url: str = ""  # cadena de conexión por defecto del proyecto (§2c)
    max_calls_per_node: int = 10  # tope de llamadas LLM por nodo (0 = sin tope)
    escalation_model: str = ""  # modelo del intento extra tras agotar reintentos
    max_code_chars: int = MAX_CODE_CHARS  # translation.max_code_chars
    max_retries: int = MAX_TRANSLATION_RETRIES  # translation.max_retries
    max_deps: int = MAX_DEPS_IN_CONTEXT  # translation.max_deps_in_context
    # alias de BD → tablas que existen, para el chequeo de tablas inventadas
    known_tables: dict[str, set[str]] = field(default_factory=dict)
    # decisión B4d:temp-tables GLOBAL del plan — fallback del chequeo de
    # temporales para nodos cuyo target no trae el campo (no tocan WORK)
    temp_table_strategy: str = ""
    # translation.data_root — raíz relativa a la que el autofix manda las
    # rutas absolutas que el traductor copió del SAS
    data_root: str = DATA_ROOT_DEFAULT


class _NodeBudget:
    """Proxy del caller que corta las llamadas de UN nodo al llegar al tope.

    Sin él, el peor caso por nodo era ~20 llamadas de 128k tokens de salida
    (3 intentos × 3 reintentos de validación, más verify, más el ciclo de
    revise) sin ningún techo salvo el presupuesto GLOBAL de la corrida — que
    corta la corrida entera, no el nodo que la está quemando. Al agotarse, el
    nodo cae a ``needs_human(node_budget_exhausted)`` y los demás siguen.
    """

    def __init__(self, caller, node_id: str, limit: int) -> None:
        self._caller = caller
        self._node_id = node_id
        self._limit = max(0, int(limit))
        self.calls = 0

    def call(self, **kwargs):
        if self._limit and self.calls >= self._limit:
            raise NeedsHuman(
                task=str(kwargs.get("task", "translation")),
                reason="node_budget_exhausted",
                attempts=self.calls,
                detail=(
                    f"el nodo {self._node_id} ya consumió {self.calls} llamadas "
                    f"(tope llm.max_calls_per_node={self._limit}). Revisarlo a "
                    "mano o subir el tope."
                ),
            )
        self.calls += 1
        return self._caller.call(**kwargs)

    def __getattr__(self, name):
        return getattr(self._caller, name)


def _plan_needs_db(plan: dict) -> bool:
    """¿El plan mandó a algún nodo a empujar SQL a la base?

    Red de seguridad independiente de la entrevista: si el plan aprobado dice
    que un nodo hace pushdown, el notebook TIENE que definir ``engine`` venga de
    donde venga la decisión de conectar. Antes eso colgaba de un solo booleano
    (``db_connections.yaml`` existe o no), y una respuesta ambigua en B4b dejaba
    58 nodos ``hybrid`` sin engine.
    """
    return any(
        str(t.get("strategy")) in {"sql_passthrough", "sql_pushdown", "hybrid"}
        for t in plan.get("targets", [])
    )


def _default_db_url(cfg, conns: list[dict]) -> str:
    """Cadena de conexión canónica para el notebook, o "" si no hay con qué.

    El notebook la usa solo si nadie exportó ``SASMIG_DB_URL``. Sale de
    ``core/db/engine.connection_string`` —la única construcción del sistema—,
    que resuelve servidor conexión → ``db.default_server`` → ValueError
    explícito, y autentica con ActiveDirectoryIntegrated (sin credenciales en el
    código, ADR-0007). Sin servidor configurado devuelve "" y el notebook
    conserva el error explícito de siempre.
    """
    from sas_migrator.core.db.engine import connection_string

    if cfg.db.connection_url:
        return str(cfg.db.connection_url)
    try:
        return connection_string(conns[0] if conns else {"alias": "(default)"}, cfg)
    except ValueError:
        return ""


def _translation_context(state_dir: Path, plan: dict) -> TranslationSetup:
    from sas_migrator.core.api.connections import load_api_connections, sdk_packages
    from sas_migrator.core.config import load_project_config
    from sas_migrator.core.db.connections import load_connections

    conns = load_connections(state_dir)
    db_aliases = [str(c["alias"]) for c in conns if c.get("alias")]
    cfg = load_project_config(state_dir.parent)
    tcfg = cfg.translation
    # Los SDK elegidos en B4c entran a la allowlist: el chequeo estático
    # unresolvable_import los acepta y requirements.txt los documenta si se usan.
    allowed = sorted(set(tcfg.allowed_imports) | set(sdk_packages(state_dir)))
    cell_logging = bool(plan.get("cell_logging"))
    # Librefs que el usuario marcó como libros Excel en B4b: para el placement
    # son "no BD" como cualquier ruta, pero el traductor necesita saber que se
    # leen con pd.read_excel y no inventarles una conexión.
    from sas_migrator.core.planning import load_artifact

    decisions = load_artifact(state_dir / "placement_decisions.yaml") or {}
    from sas_migrator.core.interview.initial import business_context

    context_block = prompt_builder.build_project_context(
        connections=conns,
        improvements=_approved_improvements(state_dir),
        macro_param_values=plan.get("macro_param_values") or {},
        allowed_imports=allowed,
        api_connections=load_api_connections(state_dir),
        excel_prefixes=[str(p) for p in decisions.get("excel_prefixes", [])],
        cell_logging=cell_logging,
        business_context=business_context(state_dir) or None,
        data_root=str(tcfg.data_root).strip("/\\ ") or DATA_ROOT_DEFAULT,
    )
    return TranslationSetup(
        system=prompt_builder.build_translation_system(
            context_block, cell_logging=cell_logging
        ),
        db_aliases=db_aliases,
        allowed=allowed,
        verify_mode=tcfg.verify,
        max_workers=max(1, int(cfg.llm.max_workers)),
        cell_logging=cell_logging,
        db_url=_default_db_url(cfg, conns),
        max_calls_per_node=max(0, int(cfg.llm.max_calls_per_node)),
        escalation_model=str(cfg.llm.escalation_by_task.get("translation") or ""),
        max_code_chars=int(tcfg.max_code_chars),
        max_retries=max(0, int(tcfg.max_retries)),
        max_deps=max(0, int(tcfg.max_deps_in_context)),
        known_tables=_known_tables(conns, plan),
        temp_table_strategy=str(plan.get("temp_table_strategy") or ""),
        data_root=str(tcfg.data_root).strip("/\\ ") or DATA_ROOT_DEFAULT,
    )


def _known_tables(conns: list[dict], plan: dict) -> dict[str, set[str]]:
    """Alias de BD → tablas que existen de verdad, para el chequeo estático.

    Dos fuentes, ambas confiables: el catálogo que la entrevista dejó en
    ``db_connections.yaml`` y las tablas que el plan aprobado declara como
    ``output_tables`` (un flujo que CREA una tabla nueva no la tiene en el
    catálogo, y marcarla como inventada sería un falso positivo caro).

    Un alias sin tablas declaradas queda FUERA: no se sabe nada de él, y ante
    la duda el chequeo se calla.
    """
    catalogo: dict[str, set[str]] = {}
    for conn in conns:
        alias = str(conn.get("alias") or "").upper()
        tablas = {str(t).upper() for t in (conn.get("tables") or [])}
        if alias and tablas:
            catalogo.setdefault(alias, set()).update(tablas)
    for target in plan.get("targets", []):
        for ref in target.get("output_tables") or []:
            partes = str(ref).upper().split(".")
            if len(partes) >= 2 and partes[0] in catalogo:
                catalogo[partes[0]].add(partes[-1])
    return catalogo


def _translate_node(
    caller, *, system: list[str], target: dict, code: str, db_aliases: list[str],
    iteration_note: str | None = None,
    review_note: str | None = None,
    dependencies_context: dict | None = None,
    model: str | None = None,
    max_code_chars: int = MAX_CODE_CHARS,
    user_note: str | None = None,
) -> tuple[NodeTranslation, list[tuple[str, NodeTranslation]]]:
    """Traduce un nodo, partiéndolo por bloques si no entra en un prompt.

    Devuelve ``(merged, tramos)`` donde ``tramos`` son los pares
    ``(sas_del_tramo, traducción_del_tramo)`` en orden — el verificador los
    necesita para revisar un nodo partido con el mismo techo de prompt que
    tuvo el traductor, en vez de recibir el nodo entero de una.

    Lanza ``NeedsHuman`` si el código no admite un corte honesto: mejor bloquear
    el gate que entregar un notebook que cubre parte del nodo sin decirlo.
    """
    trozos = (
        [code] if len(code) <= max_code_chars
        else split_sas_blocks(code, max_code_chars)
    )
    if not trozos:
        raise NeedsHuman(
            task="translation",
            reason="node_code_too_large",
            attempts=0,
            detail=(
                f"{len(code)} caracteres de SAS y ningún corte posible en frontera "
                f"PROC/DATA bajo {max_code_chars}: hay un bloque indivisible más "
                "grande que el techo. Partir el nodo a mano en el .egp o subir "
                "translation.max_code_chars en project_config.yaml."
            ),
        )

    partes: list[NodeTranslation] = []
    for i, trozo in enumerate(trozos, start=1):
        nota = iteration_note
        if len(trozos) > 1:
            # El modelo debe saber que ve un tramo: si no, "completa" el código
            # que no ve, o declara terminado un nodo que sigue.
            aviso = (
                f"Este es el tramo {i} de {len(trozos)} del nodo, cortado entre "
                "bloques PROC/DATA. Traduce SOLO este tramo; los DataFrames que "
                "vengan de tramos anteriores ya existen en el notebook y los "
                "posteriores continúan después. No agregues imports repetidos ni "
                "recrees tablas de otros tramos."
            )
            nota = f"{aviso}\n\n{nota}" if nota else aviso
        partes.append(caller.call(
            task="translation",
            system_blocks=system,
            user_content=prompt_builder.build_translation_user(
                target, trozo, db_aliases, iteration_note=nota,
                review_note=review_note,
                dependencies_context=dependencies_context,
                user_note=user_note,
            ),
            output_model=NodeTranslation,
            model=model,
        ))
    return merge_translations(partes), list(zip(trozos, partes, strict=True))


def _macro_params_by_id(plan: dict) -> dict[str, list[str]]:
    return {
        str(t.get("node_id")): [str(v) for v in (t.get("macro_params") or [])]
        for t in plan.get("targets", [])
    }


def _temp_strategy_by_id(plan: dict) -> dict[str, str]:
    """node_id → estrategia de temporales EFECTIVA (target o global del plan).

    El global cubre también los nodos sin el campo (no tocan WORK): una
    traducción que igual usa `#` con `engine` es el bug de conexión, tenga o
    no datasets WORK declarados.
    """
    global_ = str(plan.get("temp_table_strategy") or "")
    return {
        str(t.get("node_id")): str(t.get("temp_table_strategy") or global_)
        for t in plan.get("targets", [])
    }


def _dataset_files_by_id(plan: dict) -> dict[str, list[dict]]:
    """node_id → los `.sas7bdat` del nodo que HOY son tablas (decisión B4e)."""
    return {
        str(t.get("node_id")): list(t.get("dataset_file_tables") or [])
        for t in plan.get("targets", [])
        if t.get("dataset_file_tables")
    }


def _created_tables_by_id(plan: dict) -> dict[str, list[str]]:
    """node_id → tablas de librería que ESE nodo crea de cero (plan)."""
    return {
        str(t.get("node_id")): [str(x) for x in (t.get("created_tables") or [])]
        for t in plan.get("targets", [])
        if t.get("created_tables")
    }


def _load_valid_translations(
    trans_dir: Path,
    allowed_imports: list[str] | None = None,
    macro_params_by_id: dict[str, list[str]] | None = None,
    known_tables: dict[str, set[str]] | None = None,
    temp_strategy_by_id: dict[str, str] | None = None,
    data_root: str = DATA_ROOT_DEFAULT,
    dataset_files_by_id: dict[str, list[dict]] | None = None,
    created_by_id: dict[str, list[str]] | None = None,
) -> tuple[dict[str, NodeTranslation], dict[str, str]]:
    """Traducciones persistidas que HOY pasan el chequeo estático.

    Retomar una corrida no debe heredar la basura de corridas viejas: un .json
    que no pasa el gate no se registra, así el nodo se vuelve a traducir en vez
    de quedar cacheado como hecho. Lo mismo con un .json ilegible o inválido
    (kill a mitad de escritura, edición a mano): se saltea con aviso y el nodo
    se re-traduce — es auto-sanador, no amerita needs_human. No se borra el
    archivo — sirve para mirar qué salió mal, y la próxima traducción lo
    sobrescribe.

    "HOY" es la clave y por eso los ``macro_params`` vienen del plan VIGENTE:
    una traducción que se hizo cuando el plan no declaraba el parámetro se cae
    sola en la corrida siguiente, sin que nadie tenga que borrar el archivo a
    mano.

    Devuelve ``(válidas, descartadas)``. Lo descartado se informa —y no solo se
    omite— porque "el nodo se vuelve a traducir" es cierto únicamente si alguien
    lo pone en la cola: cuando una regla nueva del gate invalida traducciones de
    un lote ya cerrado, el descarte silencioso las borraba del notebook.
    """
    import sys

    from pydantic import ValidationError

    from sas_migrator.core.assembly.notebook import (
        check_node_translation,
        hoist_cell_imports,
        relativize_absolute_paths,
    )

    translations: dict[str, NodeTranslation] = {}
    descartadas: dict[str, str] = {}
    if not trans_dir.exists():
        return translations, descartadas
    for path in sorted(trans_dir.glob("*.json")):
        try:
            nt = NodeTranslation.model_validate(_load_json(path))
        except (json.JSONDecodeError, ValidationError, UnicodeDecodeError) as exc:
            print(
                f"traducción ilegible en {path.name} "
                f"({exc.__class__.__name__}) — se re-traduce",
                file=sys.stderr,
            )
            # La clave es el nombre del archivo: el .json no se pudo leer, así
            # que su node_id no existe todavía. Es el mismo id por construcción
            # (`translations/<node_id>.json`).
            descartadas[path.stem] = f"archivo ilegible ({exc.__class__.__name__})"
            continue
        # El mismo autofix que corre al traducir, antes de juzgar lo persistido:
        # si no, un .json de una corrida anterior se descarta —y se re-traduce
        # entero— por un import que se arregla moviendo la línea.
        nt = hoist_cell_imports(nt)
        nt = relativize_absolute_paths(nt, data_root)
        macro = (macro_params_by_id or {}).get(nt.node_id)
        estrategia = (temp_strategy_by_id or {}).get(nt.node_id)
        fallo = check_node_translation(
            nt, allowed_imports, macro, known_tables,
            temp_table_strategy=estrategia or None,
            dataset_file_tables=(dataset_files_by_id or {}).get(nt.node_id),
            created_tables=(created_by_id or {}).get(nt.node_id),
        )
        if fallo is None:
            translations[nt.node_id] = nt
        else:
            print(
                f"traducción obsoleta en {path.name} "
                f"({fallo.reason}) — se re-traduce",
                file=sys.stderr,
            )
            descartadas[nt.node_id] = f"{fallo.reason}: {fallo.detail}"
    return translations, descartadas


def _translate_checked(
    caller, *, system: list[str], target: dict, code: str, db_aliases: list[str],
    iteration_note: str | None = None,
    review_note: str | None = None,
    dependencies_context: dict | None = None,
    allowed_imports: list[str] | None = None,
    escalation_model: str = "",
    max_code_chars: int = MAX_CODE_CHARS,
    max_retries: int = MAX_TRANSLATION_RETRIES,
    user_note: str | None = None,
    known_tables: dict[str, set[str]] | None = None,
    temp_table_fallback: str = "",
    data_root: str = DATA_ROOT_DEFAULT,
    on_reject: Callable[[int, NodeTranslation, list[str]], None] | None = None,
) -> tuple[NodeTranslation, list[tuple[str, NodeTranslation]]]:
    """Traduce un nodo y NO devuelve nada que no pase el chequeo estático.

    Devuelve ``(nt, tramos)`` — los tramos del intento aceptado viajan al
    verificador (nodo partido = verificación por tramo). El strip de
    autoasignaciones corre sobre el merged; los tramos quedan como salieron
    del modelo, que para comparar semántica contra su SAS alcanza.

    El gate del ensamblador es local al nodo, así que se puede correr acá — el
    momento en que todavía sirve de algo. Corrido solo al ensamblar, un nodo
    malo ya está persistido en ``state/translations/``, y el retomar-desde-disco
    lo da por hecho para siempre: se traduce mal una vez y no se reintenta nunca.

    Los motivos del rechazo (TODOS, no solo el primero: un nodo con 4
    problemas se corrige en una ronda, no en cuatro) vuelven al modelo como
    instrucción del reintento. Agotados los intentos, ``NeedsHuman``.

    ``on_reject``: recibe cada intento rechazado con sus motivos. Sin esto, el
    código que el modelo escribió muere en memoria y el post-mortem de un
    ``needs_human`` queda en adivinar contra qué regla peleaba (el trace guarda
    el hash del prompt, no el texto).
    """
    from sas_migrator.core.assembly.notebook import (
        check_node_translation_all,
        declare_used_imports,
        hoist_cell_imports,
        relativize_absolute_paths,
        strip_self_assignments,
    )
    from sas_migrator.core.validation.coverage import (
        coverage_shortfall,
        coverage_warning,
    )

    nota = iteration_note
    plan_strategy = str(target.get("strategy") or "")
    outputs = [str(d) for d in (target.get("output_datasets") or [])]
    incompleto = False
    # Con escalada configurada, el último intento corre con el modelo fuerte:
    # formaliza el "Sonnet para los nodos tercos" que se hacía a mano.
    base = max_retries + 1
    total = base + (1 if escalation_model else 0)
    for intento in range(1, total + 1):
        modelo = escalation_model if intento > base else None
        if modelo:
            import sys

            print(
                f"  ↗ {target.get('node_id')}: escalando a {modelo} "
                "(agotados los intentos con el modelo base)",
                file=sys.stderr, flush=True,
            )
        nt, tramos = _translate_node(
            caller, system=system, target=target, code=code,
            db_aliases=db_aliases, iteration_note=nota,
            review_note=review_note, dependencies_context=dependencies_context,
            model=modelo, max_code_chars=max_code_chars, user_note=user_note,
        )
        # El tic 'X = X' se cura acá, no en el retry: reintentar por esto quema
        # intentos (y plata) en un problema que una pasada de AST resuelve.
        nt = strip_self_assignments(nt)
        # Mismo criterio para el import escrito dentro de una celda: mover la
        # línea al campo `imports` cumple la regla sin gastar un intento. En
        # Síntesis_M_CR18 esa sola línea tiró un intento que cubría el 98% del
        # nodo, y el reintento —que re-emite las 194 celdas— volvió con el 24%.
        nt = hoist_cell_imports(nt)
        # Mismo criterio para la ruta absoluta que el traductor copió del SAS:
        # reescribirla a `Path("data") / …` es mecánico. En Síntesis_M_CR18,
        # S1_b quemó sus 3 intentos rebotando entre esta regla y la de
        # completitud — cada rechazo re-emite un nodo de 19 tablas y arreglar
        # un extremo rompía el otro.
        nt = relativize_absolute_paths(nt, data_root)
        # Mismo criterio para el módulo permitido que el código usa y el campo
        # `imports` no declara: se deduce del AST. Sin esto el nodo se guarda
        # así y recién el ensamblado lo mata por undefined_name, sin reintento.
        nt = declare_used_imports(nt, allowed_imports)
        motivos: list[str] = []
        if plan_strategy and nt.strategy and nt.strategy != plan_strategy:
            motivos.append(
                f"strategy_mismatch: devolviste strategy '{nt.strategy}' y el plan "
                f"aprobado para este nodo dice '{plan_strategy}'"
            )
        # Completitud ANTES de los chequeos estáticos: un nodo que cubre el 3%
        # del SAS pasa todos los demás gates —parsea, no tiene patrones
        # prohibidos, los imports resuelven— y ese era exactamente el agujero.
        faltante = coverage_shortfall(outputs, list(nt.cells))
        incompleto = faltante is not None
        if faltante is not None:
            motivos.append(f"incomplete_translation: {faltante}")
        motivos.extend(
            f"{f.reason}: {f.detail}"
            for f in check_node_translation_all(
                nt, allowed_imports, target.get("macro_params"), known_tables,
                temp_table_strategy=(
                    target.get("temp_table_strategy") or temp_table_fallback or None
                ),
                dataset_file_tables=target.get("dataset_file_tables"),
                created_tables=target.get("created_tables"),
            )
        )
        if not motivos:
            # Pasó el gate, pero si igual falta alguna tabla el revisor tiene
            # que verla: el gate ataja el colapso, el warning ataja el resto.
            aviso = coverage_warning(outputs, list(nt.cells))
            if aviso and aviso not in nt.warnings:
                nt = nt.model_copy(update={"warnings": [*nt.warnings, aviso]})
            return nt, tramos
        motivo = "\n".join(f"    {i}. {m}" for i, m in enumerate(motivos, start=1))
        if on_reject is not None:
            try:
                on_reject(intento, nt, motivos)
            except OSError:
                pass  # el post-mortem es un extra: no puede tumbar la traducción

        if intento >= total:
            raise NeedsHuman(
                task="translation",
                # La causa más informativa manda: "static_check_failed" sobre un
                # nodo traducido al 3% mandaba a buscar un error de sintaxis.
                reason="incomplete_translation" if incompleto else "static_check_failed",
                attempts=intento, detail="; ".join(motivos),
            )
        aviso = (
            "Tu traducción anterior de este nodo fue RECHAZADA por el chequeo "
            f"estático. Corregí TODOS estos problemas en una sola pasada:\n\n{motivo}\n\n"
            "Volvé a traducir el nodo completo. No dejes huecos: si algo no se "
            "puede resolver con la información disponible, la celda va con "
            "raise NotImplementedError('<qué falta>') y el motivo en warnings — "
            "nunca un valor vacío que el resto del código consuma."
        )
        nota = f"{aviso}\n\n{iteration_note}" if iteration_note else aviso
    raise AssertionError("inalcanzable")  # pragma: no cover


def _is_api_error(exc: BaseException) -> bool:
    """¿Error del API de Anthropic que ya agotó los reintentos del SDK?

    Antes subía por ``future.result()`` y cancelaba TODOS los nodos
    pendientes: un 429 persistente en un nodo tiraba la fase entera. Import
    diferido: el extra ``llm`` puede no estar instalado (stub_mode nunca
    llega acá).
    """
    try:
        import anthropic
    except ImportError:  # pragma: no cover - con stub no hay APIError posible
        return False
    return isinstance(exc, anthropic.APIError)


def _should_verify(mode: str, nt: NodeTranslation) -> bool:
    if mode == "off":
        return False
    if mode == "low":
        return nt.confidence == Confidence.LOW
    return True


def _verify_once(caller, target: dict, code: str, nt: NodeTranslation):
    from sas_migrator.llm.contracts import TranslationVerdict

    return caller.call(
        task="verify",
        system_blocks=prompt_builder.build_verify_system(),
        user_content=prompt_builder.build_verify_user(
            target, code, nt.model_dump_json(indent=2)
        ),
        output_model=TranslationVerdict,
    )


def _verify_tramos(caller, target: dict, tramos: list[tuple[str, NodeTranslation]]):
    """Verifica un nodo partido tramo a tramo, con veredicto agregado.

    El verificador tiene el mismo techo de prompt que el traductor: el caso
    que motivó el split (144 KB de SAS) se traducía en partes pero se
    verificaba entero, así que justo los nodos más difíciles recibían la
    revisión menos confiable. ``revise`` si CUALQUIER tramo lo pide; cada
    issue lleva su tramo; la confianza es la mínima.
    """
    from sas_migrator.llm.contracts import TranslationVerdict, VerifyIssue

    orden = [Confidence.LOW, Confidence.MEDIUM, Confidence.HIGH]
    total = len(tramos)
    issues: list[VerifyIssue] = []
    verdict = "approve"
    peor = Confidence.HIGH
    for i, (trozo, parte) in enumerate(tramos, start=1):
        v = _verify_once(caller, target, trozo, parte)
        if v.verdict == "revise":
            verdict = "revise"
        issues.extend(
            VerifyIssue(kind=iss.kind, detail=f"[tramo {i}/{total}] {iss.detail}")
            for iss in v.issues
        )
        if orden.index(v.confidence) < orden.index(peor):
            peor = v.confidence
    return TranslationVerdict(
        node_id=str(target.get("node_id")),
        verdict=verdict, issues=issues, confidence=peor,
    )


def _verify_and_revise(
    caller, *, setup: TranslationSetup, target: dict, code: str,
    nt: NodeTranslation, review_note: str | None,
    dependencies_context: dict | None,
    tramos: list[tuple[str, NodeTranslation]] | None = None,
    on_reject: Callable[[int, NodeTranslation, list[str]], None] | None = None,
) -> tuple[NodeTranslation, dict]:
    """Verifica la traducción; con veredicto ``revise``, UNA re-traducción con
    los issues como nota y re-verificación. Devuelve (nt_final, registro).

    El verificador es una red extra, no un gate: si él mismo falla, la
    traducción que pasó los chequeos estáticos sigue valiendo — queda
    ``unverified`` en el sidecar (la auditoría lo muestra) sin bloquear nada.
    Los 525 warnings + confidence que antes se descartaban tienen acá su
    consumidor.
    """
    nid = str(target.get("node_id"))

    def _record(verdict: str, issues, confidence, revised: bool) -> dict:
        return {
            "node_id": nid,
            "verdict": verdict,
            "issues": [{"kind": i.kind, "detail": i.detail} for i in issues],
            "confidence": str(getattr(confidence, "value", confidence)),
            "revised": revised,
        }

    def _verificar(nt_actual: NodeTranslation, tramos_actuales) -> object:
        if tramos_actuales and len(tramos_actuales) > 1:
            return _verify_tramos(caller, target, tramos_actuales)
        return _verify_once(caller, target, code, nt_actual)

    try:
        v = _verificar(nt, tramos)
    except NeedsHuman as exc:
        rec = _record("unverified", [], nt.confidence, False)
        rec["issues"] = [{"kind": "other", "detail": f"verificador falló: {exc.reason}"}]
        return nt, rec
    except Exception as exc:
        # El verificador es una red extra: un APIError suyo no puede tirar una
        # traducción que ya pasó los chequeos — queda unverified, como
        # cualquier otro fallo del verificador.
        if not _is_api_error(exc):
            raise
        rec = _record("unverified", [], nt.confidence, False)
        rec["issues"] = [
            {"kind": "other", "detail": f"verificador falló: {type(exc).__name__}"}
        ]
        return nt, rec
    if v.verdict == "approve":
        return nt, _record("approve", v.issues, v.confidence, False)

    nota = (
        "Un verificador independiente comparó tu traducción anterior con el "
        "SAS original y encontró estos problemas de semántica:\n"
        + "\n".join(f"- [{i.kind}] {i.detail}" for i in v.issues)
        + "\nRe-traducí el nodo completo corrigiéndolos."
    )
    try:
        revised, tramos_rev = _translate_checked(
            caller, system=setup.system, target=target, code=code,
            db_aliases=setup.db_aliases, iteration_note=nota,
            review_note=review_note, dependencies_context=dependencies_context,
            allowed_imports=setup.allowed,
            max_code_chars=setup.max_code_chars,
            max_retries=setup.max_retries,
            known_tables=setup.known_tables,
            temp_table_fallback=setup.temp_table_strategy,
            on_reject=on_reject,
        )
    except NeedsHuman:
        # La revisión no mejoró: se conserva la traducción original con el
        # veredicto revise a la vista (audit medium) — no un notebook sin nodo.
        return nt, _record("revise", v.issues, v.confidence, False)
    except Exception as exc:
        if not _is_api_error(exc):
            raise
        return nt, _record("revise", v.issues, v.confidence, False)
    try:
        v2 = _verificar(revised, tramos_rev)
        return revised, _record(v2.verdict, v2.issues, v2.confidence, True)
    except NeedsHuman:
        return revised, _record("unverified", v.issues, v.confidence, True)
    except Exception as exc:
        if not _is_api_error(exc):
            raise
        return revised, _record("unverified", v.issues, v.confidence, True)


def _load_review_sidecar(state_dir: Path) -> dict[str, dict]:
    doc = fsio.load_json(state_dir / "translation_review.json") or {}
    return {
        str(r.get("node_id")): r
        for r in doc.get("reviews", [])
        if isinstance(r, dict) and r.get("node_id")
    }


def _write_review_sidecar(state_dir: Path, reviews: dict[str, dict]) -> None:
    _dump_json(
        state_dir / "translation_review.json",
        {"reviews": [reviews[k] for k in sorted(reviews)]},
    )


def _translate_pending(
    state_dir: Path,
    output_dir: Path,
    workspace: Path,
    *,
    plan: dict,
    pending_ids: list[str],
    phase: int,
    iteration_note: str | None,
    translations: dict[str, NodeTranslation],
) -> tuple[dict[str, NodeTranslation], int, int]:
    """Núcleo común de la fase 6 y la re-traducción de la fase 9.

    Traduce (verificando y persistiendo por nodo), en secuencia o en paralelo
    según ``llm.max_workers`` — con N>1 el PRIMER nodo va solo para calentar el
    prompt cache, y el resto por pool. El ensamblado final es SIEMPRE
    secuencial en el orden del plan: notebooks byte-idénticos con cualquier N.
    Un Ctrl-C cancela lo pendiente y conserva lo ya persistido en disco.

    Devuelve (translations, traducidos_en_esta_corrida, assembly_failures).
    """
    import threading

    from sas_migrator.core.assembly.notebook import assemble_notebooks

    caller = runtime.get_caller(workspace)
    setup = _translation_context(state_dir, plan)
    review_notes = _review_notes(state_dir)
    targets_by_id = {str(t.get("node_id")): t for t in plan.get("targets", [])}
    reviews = _load_review_sidecar(state_dir)
    trans_dir = state_dir / "translations"
    trans_dir.mkdir(exist_ok=True)
    sidecar_lock = threading.Lock()

    rejected_dir = trans_dir / "rejected"

    def _guardar_rechazo(nid: str, etapa: str):
        """Callback que deja en disco cada intento que el chequeo rechazó."""
        def _guardar(intento: int, nt: NodeTranslation, motivos: list[str]) -> None:
            rejected_dir.mkdir(parents=True, exist_ok=True)
            _dump_json(
                rejected_dir / f"{nid}-{etapa}{intento}.json",
                {
                    "node_id": nid,
                    "etapa": etapa,  # t = traducción, r = ciclo revise del verificador
                    "intento": intento,
                    "motivos": motivos,
                    "translation": json.loads(nt.model_dump_json()),
                },
            )
        return _guardar

    def _do_node(nid: str) -> NodeTranslation | None:
        target = targets_by_id.get(nid)
        if target is None:
            return None
        code = _node_code(state_dir, nid)
        deps_ctx = _deps_context(
            target, targets_by_id, setup.max_deps,
            dep_variables=lambda dep: _dep_bound_names(trans_dir, dep),
        )
        caller_nodo = _NodeBudget(caller, nid, setup.max_calls_per_node)
        try:
            nt, tramos = _translate_checked(
                caller_nodo, system=setup.system, target=target,
                code=code, db_aliases=setup.db_aliases,
                iteration_note=iteration_note,
                review_note=review_notes.get(nid),
                dependencies_context=deps_ctx,
                allowed_imports=setup.allowed,
                escalation_model=setup.escalation_model,
                max_code_chars=setup.max_code_chars,
                max_retries=setup.max_retries,
                user_note=_user_note(state_dir, nid),
                known_tables=setup.known_tables,
                temp_table_fallback=setup.temp_table_strategy,
                data_root=setup.data_root,
                on_reject=_guardar_rechazo(nid, "t"),
            )
        except NeedsHuman as exc:
            record_needs_human(
                state_dir, phase=phase, task="translation", node_id=nid,
                node_label=str(target.get("node_label") or ""),
                reason=exc.reason, detail=exc.detail, attempts=exc.attempts,
            )
            return None
        except Exception as exc:
            # Un APIError tras los 8 reintentos del SDK es problema de ESTE
            # nodo: registrado y a la cola — los demás pendientes siguen.
            # Antes subía por future.result() y cancelaba la fase entera.
            if not _is_api_error(exc):
                raise
            record_needs_human(
                state_dir, phase=phase, task="translation", node_id=nid,
                node_label=str(target.get("node_label") or ""),
                reason="api_error",
                detail=f"{type(exc).__name__}: {exc}",
                attempts=caller_nodo.calls,
            )
            return None
        if _should_verify(setup.verify_mode, nt):
            nt, rec = _verify_and_revise(
                caller_nodo, setup=setup, target=target, code=code, nt=nt,
                review_note=review_notes.get(nid), dependencies_context=deps_ctx,
                tramos=tramos, on_reject=_guardar_rechazo(nid, "r"),
            )
            with sidecar_lock:  # el sidecar es UN archivo: read-modify-write serializado
                reviews[nid] = rec
                _write_review_sidecar(state_dir, reviews)
        # Identidad defensiva: el mapping se construye con los ids del PLAN.
        nt = nt.model_copy(
            update={"node_id": nid, "node_label": target.get("node_label") or nid}
        )
        # Persistir apenas se obtiene: si el proceso muere, retomar salta lo
        # que ya tiene .json en disco. Archivos independientes — sin lock.
        _dump_json(trans_dir / f"{nid}.json", json.loads(nt.model_dump_json()))
        return nt

    translated_now = 0
    traducidos_ok: set[str] = set()
    pending = [nid for nid in pending_ids if nid in targets_by_id]

    def _etiqueta(nid: str) -> str:
        # El node_id (CodeTask-vRkhqURhrfdncIIr) es ilegible: el nombre que el
        # usuario le puso al nodo en EG dice de qué se trata. Se conserva el id
        # porque los labels de EG se repiten y es la clave de
        # translations/<id>.json y de needs_human.
        label = str(targets_by_id[nid].get("node_label") or "").strip()
        return f"{label} ({nid})" if label else nid

    tareas = ["translation"] + (["verify"] if setup.verify_mode != "off" else [])
    caller.anunciar_config(*tareas)
    for nid, nt in _correr_con_progreso(
        pending, _do_node, etiqueta=_etiqueta, max_workers=setup.max_workers
    ):
        if nt is not None:
            translations[nid] = nt
            traducidos_ok.add(nid)
            translated_now += 1

    mapping, failures = assemble_notebooks(
        plan, translations, Path(output_dir),
        db_bootstrap=bool(setup.db_aliases) or _plan_needs_db(plan),
        db_url_default=setup.db_url,
        allowed_imports=setup.allowed, cell_logging=setup.cell_logging,
        verdicts={
            nid: str(rec.get("verdict", "")) for nid, rec in reviews.items()
        },
        known_tables=setup.known_tables,
    )
    for failure in failures:
        # El nodo YA está en el notebook, marcado como degradado: needs_human
        # deja de significar "se perdió" y pasa a significar "hay que revisarlo".
        nota = "" if failure.emitted else " — no emitible: la celda levanta NotImplementedError"
        record_needs_human(
            state_dir, phase=phase, task="assembly", node_id=failure.node_id,
            node_label=str(
                targets_by_id.get(failure.node_id, {}).get("node_label") or ""
            ),
            reason="static_check_failed",
            detail=f"{failure.reason}: {failure.detail}{nota}",
        )
    # Lo que dejó de fallar sale de la cola. `record` solo hace upsert, así que
    # sin esto una corrida que ARREGLA nodos los deja bloqueando el gate igual:
    # pasó al recuperar Síntesis_M_CR18, donde 55 items de un ensamblado viejo
    # sobrevivieron a la corrida que los solucionó.
    fallaron = {f.node_id for f in failures}
    resolve_needs_human(
        state_dir, phase=phase, task="assembly",
        # Ensamblado en esta corrida y sin fallo: comprobado, no supuesto.
        fixed={e.node_id for e in mapping.mappings} - fallaron,
        resolution="el ensamblado de esta corrida ya no reporta el fallo",
    )
    resolve_needs_human(
        state_dir, phase=phase, task="translation",
        # Solo los que se re-tradujeron y salieron bien. Un nodo que ni se
        # intentó conserva su .json viejo en disco y no prueba nada.
        fixed=traducidos_ok,
        resolution="el nodo se re-tradujo y pasa los chequeos estáticos",
    )
    _dump_json(
        state_dir / "sas_python_mapping.json", json.loads(mapping.model_dump_json())
    )
    return translations, translated_now, len(failures)


def _targets_en(plan: dict, pfd_ids: set[str] | None) -> list[dict]:
    """Targets del plan que viven en esos flujos. ``None`` = todos (sin lotes)."""
    return [
        t
        for t in plan.get("targets", [])
        if pfd_ids is None or str(t.get("pfd_id") or "") in pfd_ids
    ]


def run_translation(state_dir: Path, output_dir: Path, workspace: Path) -> dict:
    state_dir = Path(state_dir)
    plan = _load_json(state_dir / "translation_plan.json")
    setup = _translation_context(state_dir, plan)
    translations, descartadas = _load_valid_translations(
        state_dir / "translations", setup.allowed, _macro_params_by_id(plan),
        setup.known_tables, _temp_strategy_by_id(plan), setup.data_root,
        _dataset_files_by_id(plan), _created_tables_by_id(plan),
    )
    # El plan es el universo completo (el gate 5 lo exige); el lote decide qué
    # se traduce AHORA. Las traducciones de lotes cerrados que siguen válidas no
    # se tocan, así que el ensamblado reemite sus notebooks idénticos.
    del_lote = _targets_en(plan, batches.current_pfd_ids(state_dir))
    # Pero la cola es el scope ENTERO (cerrados ∪ abierto), no solo el lote
    # abierto: una regla nueva del gate estático puede invalidar traducciones de
    # un lote ya entregado, y esas quedan fuera de `translations`. Si nadie las
    # re-traduce, el ensamblado reemite su notebook SIN esos nodos y la
    # auditoría bloquea por "node sin mapping" — sin ningún camino a mano para
    # salir. Pasó en Proc_Salidas_Gob_REV: 10 nodos del lote 1 con un bind
    # dentro de un `SELECT … INTO #tmp` (regla nueva) se cayeron del NB-02 en
    # la corrida del lote 2. Es lo que `in_scope_pfd_ids` ya promete: un lote
    # nuevo revalida lo anterior.
    en_scope = _targets_en(plan, batches.in_scope_pfd_ids(state_dir))
    pending = [
        str(t.get("node_id")) for t in en_scope if str(t.get("node_id")) not in translations
    ]
    del_lote_ids = {str(t.get("node_id")) for t in del_lote}
    revalidados = [nid for nid in pending if nid not in del_lote_ids]
    if revalidados:
        import sys

        # Cuántos entran por traducción CAÍDA y no por no haberse traducido
        # nunca: son dos causas distintas y la primera es la que sorprende (el
        # lote estaba entregado y en verde).
        obsoletas = sum(1 for nid in revalidados if nid in descartadas)
        print(
            f"  ⚠ {len(revalidados)} nodo(s) de lotes anteriores se re-traducen en "
            f"esta corrida ({obsoletas} con traducción que el chequeo estático "
            "vigente ya no acepta) — sin ellos el notebook de ese lote saldría "
            "incompleto",
            file=sys.stderr, flush=True,
        )
    translations, _, assembly_failures = _translate_pending(
        state_dir, Path(output_dir), workspace,
        plan=plan, pending_ids=pending, phase=6, iteration_note=None,
        translations=translations,
    )
    lote = batches.current_batch(state_dir)
    return {
        # `translated` es acumulado (las traducciones de lotes cerrados siguen
        # cargadas, y el ensamblado las reemite) sobre el total del proyecto.
        # Sirve para el avance global, pero como cifra de ESTA corrida engaña:
        # de ahí las tres claves del lote.
        "translated": len(translations),
        "assembly_failures": assembly_failures,
        "targets": len(plan.get("targets", [])),
        "batch_number": lote.number if lote is not None else None,
        "batch_targets": len(del_lote),
        "batch_translated": sum(
            1 for t in del_lote if str(t.get("node_id")) in translations
        ),
        # Nodos de lotes ANTERIORES que esta corrida tuvo que re-traducir. Va
        # aparte de `batch_*` a propósito: son trabajo real de la corrida que no
        # es del lote, y sumarlo ahí haría que "10/10 del lote 2" mintiera al
        # revés (20 nodos traducidos contados como 10).
        "revalidated": len(revalidados),
    }


# ── Fase 9: re-traducción de nodos afectados por una iteración ──────────────

def retranslate_nodes(
    state_dir: Path,
    output_dir: Path,
    workspace: Path,
    node_ids: list[str],
    iteration_note: str,
) -> dict:
    """Re-traduce SOLO los nodos afectados (con la instrucción de la iteración
    como contexto) y re-ensambla los notebooks con el resto de las
    traducciones persistidas intactas."""
    state_dir = Path(state_dir)
    plan = _load_json(state_dir / "translation_plan.json")
    setup = _translation_context(state_dir, plan)
    translations, _ = _load_valid_translations(
        state_dir / "translations", setup.allowed, _macro_params_by_id(plan),
        setup.known_tables, _temp_strategy_by_id(plan), setup.data_root,
        _dataset_files_by_id(plan), _created_tables_by_id(plan),
    )

    # Mismo agujero que en la fase 6: lo que quedó obsoleto contra el gate de
    # hoy no está en `translations`, y el re-ensamblado lo borraría del
    # notebook. Va en una pasada APARTE y sin `iteration_note`: la instrucción
    # de la iteración habla de los nodos afectados, aplicarla a un nodo de otro
    # flujo que solo está viejo lo traduciría contra un pedido que no es suyo.
    obsoletos = [
        str(t.get("node_id"))
        for t in _targets_en(plan, batches.in_scope_pfd_ids(state_dir))
        if str(t.get("node_id")) not in translations
        and str(t.get("node_id")) not in {str(n) for n in node_ids}
    ]
    if obsoletos:
        translations, _, _ = _translate_pending(
            state_dir, Path(output_dir), workspace,
            plan=plan, pending_ids=obsoletos, phase=9, iteration_note=None,
            translations=translations,
        )

    translations, retranslated, assembly_failures = _translate_pending(
        state_dir, Path(output_dir), workspace,
        plan=plan, pending_ids=[str(n) for n in node_ids], phase=9,
        iteration_note=iteration_note, translations=translations,
    )
    mapping = fsio.load_json(state_dir / "sas_python_mapping.json") or {}
    notebooks = sorted({
        str(m.get("notebook_path", "")) for m in mapping.get("mappings", [])
    })
    return {
        "retranslated": retranslated,
        "assembly_failures": assembly_failures,
        "notebooks": notebooks,
    }


# ── Fase 7: diagnóstico de mismatches de validación ─────────────────────────

def run_mismatch_diagnosis(
    state_dir: Path, workspace: Path, validation_report: dict
) -> list[dict]:
    """Diagnostica los resultados FAIL de la cascada con los 8 patrones de
    causa. Devuelve diagnósticos (dicts MismatchDiagnosis); NeedsHuman queda
    registrado en fase 7 y devuelve []."""
    state_dir = Path(state_dir)
    failed = [
        r for r in validation_report.get("results", [])
        if r.get("overall_status") in ("FAIL", "ERROR")
    ]
    if not failed:
        return []
    caller = runtime.get_caller(workspace)
    head = prompt_builder.header_line(
        {"tables": [str(r.get("target_table", "")) for r in failed]}
    )
    user = (
        f"{head}\n\n## Resultados fallidos de la cascada\n```json\n"
        + prompt_builder.json_excerpt(failed, 40_000)
        + "\n```\n"
    )
    try:
        out = caller.call(
            task="mismatch_diagnosis",
            system_blocks=prompt_builder.build_diagnosis_system(),
            user_content=user,
            output_model=DiagnosesOut,
        )
        return [json.loads(d.model_dump_json()) for d in out.diagnoses]
    except NeedsHuman as exc:
        record_needs_human(
            state_dir, phase=7, task="mismatch_diagnosis", reason=exc.reason,
            detail=exc.detail, attempts=exc.attempts,
        )
        return []


# ── Fase 8: doc-writer ──────────────────────────────────────────────────────

def _flujos_diferidos(state_dir: Path) -> list[str]:
    """Nombres de los flujos que ningún lote tomó todavía."""
    try:
        return [
            str(f.get("pfd_label") or f.get("pfd_id"))
            for f in batches.pending_flows(state_dir)
        ]
    except Exception:
        return []


# Un documento por llamada (orden de escritura = orden de lectura del equipo).
_DOC_SPECS = (
    ("README.md", "readme"),
    ("LINEAGE.md", "lineage"),
    ("DECISIONS.md", "decisions"),
    ("IMPROVEMENTS.md", "improvements"),
    ("RUNBOOK.md", "runbook"),
)


def run_docs(state_dir: Path, output_dir: Path, workspace: Path) -> bool:
    """Escribe los 5 documentos con el doc-writer LLM, UNO por llamada.

    Los cinco en una sola llamada chocaban contra el max_tokens de la tarea
    (default 16k) y el truncamiento aparecía como NeedsHuman(output_truncated)
    en la última fase, con horas de corrida ya gastadas. De a uno, cada
    documento tiene el tope entero para él; el contexto de la migración viaja
    como bloque de system para que las llamadas 2-5 lo lean del cache.

    Ante NeedsHuman registra el item con el documento culpable (gate 8
    bloquea por needs_human) — los ya escritos quedan en disco."""
    state_dir = Path(state_dir)
    docs_dir = Path(output_dir) / "docs"

    def _maybe(path: str, loader=_load_json):
        p = state_dir / path
        try:
            return loader(p) if p.exists() else None
        except Exception:
            return None

    from sas_migrator.core.interview.initial import business_context

    context = {
        # Lo que el usuario dictó en la Fase 1 — DECISIONS.md se escribía sin
        # ver ninguna de las dos entrevistas.
        "contexto_negocio_del_usuario": business_context(state_dir) or None,
        "flow_summary": _maybe("flow_summary.json"),
        "translation_plan": _maybe("translation_plan.json"),
        "sas_python_mapping": _maybe("sas_python_mapping.json"),
        "approved_improvements": _maybe(
            "approved_improvements.yaml",
            lambda p: yaml.safe_load(p.read_text(encoding="utf-8")),
        ),
        "validation_report": _maybe("validation_report.json"),
        # Documentar 5 notebooks de 16 flujos sin decir que faltan 11 sería un
        # README que miente por omisión.
        "flujos_diferidos": _flujos_diferidos(state_dir),
        "db_connections_aliases": [
            c.get("alias")
            for c in (_maybe(
                "db_connections.yaml",
                lambda p: yaml.safe_load(p.read_text(encoding="utf-8")),
            ) or {}).get("connections", [])
        ],
    }
    import sys

    proyecto = (context.get("translation_plan") or {}).get("project_name", "")
    # El contexto va en el SYSTEM: es idéntico entre los 5 documentos, así que
    # el cliente le pone cache_control y las llamadas 2-5 lo leen del cache.
    contexto = (
        "## Contexto de la migración\n```json\n"
        + prompt_builder.json_excerpt(context, 60_000)
        + "\n```\n"
    )
    caller = runtime.get_caller(workspace)
    caller.anunciar_config("docs")
    docs_dir.mkdir(parents=True, exist_ok=True)
    total = len(_DOC_SPECS)
    for indice, (filename, key) in enumerate(_DOC_SPECS, start=1):
        print(f"  → [{indice}/{total}] {filename} …", file=sys.stderr, flush=True)
        head = prompt_builder.header_line({"project": proyecto, "doc": key})
        user = (
            f"{head}\n\nGenera SOLO el documento `{key}` — su alcance es la "
            "sección homónima del system. Markdown completo, en español, "
            "empezando por su `#` título."
        )
        try:
            out = caller.call(
                task="docs",
                system_blocks=prompt_builder.build_docs_system() + [contexto],
                user_content=user,
                output_model=DocOut,
            )
        except NeedsHuman as exc:
            record_needs_human(
                state_dir, phase=8, task="docs", reason=exc.reason,
                detail=f"[{key}] {exc.detail or ''}".strip(),
                attempts=exc.attempts,
            )
            return False
        fsio.atomic_write_text(docs_dir / filename, out.content.strip() + "\n")
    return True
