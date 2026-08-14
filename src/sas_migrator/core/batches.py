"""Lotes de traducción: loader único de ``state/translation_batches.yaml``.

Una migración grande no entra en una corrida: `Proc_Salidas_Gob_REV` son 147
nodos en 16 flujos y la primera corrida real se cortó a los 34. El lote deja
elegir qué Process Flows se traducen ahora; los demás quedan **diferidos** —
distinto de ``ignored_nodes.yaml``, que es exclusión definitiva.

Regla que hace todo esto retrocompatible: **sin el archivo no hay lotes**, y
las funciones de scope devuelven ``None`` = "todo está en scope". Cada
consumidor degrada al comportamiento anterior con un ``if scope is None``.

Un ``pfd_id`` viene con prefijo tipado del `.egp` (``PFD-…`` y
``ProcessFlowContainer-…`` conviven en el mismo proyecto: 3 y 13 flujos en el
workspace real). Nunca filtrar por prefijo — siempre por pertenencia al
conjunto.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import yaml
from pydantic import ValidationError

from sas_migrator.core.models.batches import TranslationBatch, TranslationBatches
from sas_migrator.core.utils.fsio import dump_yaml, load_json, load_yaml

BATCHES_FILE = "translation_batches.yaml"

# Marca de `Improvement.postponed_reason`: la ficha no la postergó el usuario,
# quedó fuera porque sus nodos están en flujos que este lote no traduce. Es lo
# que distingue "decidido" de "todavía no toca" cuando el lote siguiente
# reconstruye las tarjetas.
DEFERRED_BATCH = "deferred_batch"


class BatchesError(ValueError):
    """El archivo de lotes existe pero no se puede interpretar.

    Se levanta en vez de degradar a "todo en scope": un archivo corrupto haría
    traducir el proyecto entero justo cuando el usuario pidió lo contrario.
    """


def _path(state_dir: Path) -> Path:
    return Path(state_dir) / BATCHES_FILE


def load(state_dir: Path) -> TranslationBatches | None:
    """Los lotes registrados, o ``None`` si el workspace no usa lotes."""
    path = _path(state_dir)
    if not path.exists():
        return None
    try:
        return TranslationBatches.model_validate(load_yaml(path) or {})
    except (ValidationError, ValueError, yaml.YAMLError) as exc:
        # yaml.YAMLError incluido: un archivo que ni parsea está tan corrupto
        # como uno con el schema equivocado, y degradaba distinto.
        raise BatchesError(f"{path}: {exc}") from exc


def _save(state_dir: Path, batches: TranslationBatches) -> None:
    dump_yaml(_path(state_dir), batches.model_dump(mode="json"))


# ── Scope: qué flujos y qué nodos entran ────────────────────────────────────

def current_batch(state_dir: Path) -> TranslationBatch | None:
    """El lote abierto (el que se está traduciendo), si hay."""
    doc = load(state_dir)
    if doc is None:
        return None
    return next((b for b in doc.batches if b.status == "open"), None)


def current_pfd_ids(state_dir: Path) -> set[str] | None:
    """Flujos del lote abierto. ``None`` = sin lotes, todo en scope."""
    batch = current_batch(state_dir)
    return set(batch.pfd_ids) if batch is not None else None


def in_scope_pfd_ids(state_dir: Path) -> set[str] | None:
    """Flujos ya trabajados o en curso (cerrados ∪ abierto).

    Es el scope de lo que YA existe como notebook: la validación de un lote
    nuevo revalida lo anterior (barato: la ejecución saltea por hash lo que ya
    pasó) en vez de fingir que no está.
    """
    doc = load(state_dir)
    if doc is None:
        return None
    return {pfd for batch in doc.batches for pfd in batch.pfd_ids}


def _index_nodes(state_dir: Path) -> list[dict]:
    return (load_json(Path(state_dir) / "nodes_index.json") or {}).get("nodes", [])


def node_ids_of(state_dir: Path, pfd_ids: set[str]) -> set[str]:
    """Nodos que viven en esos Process Flows, según ``nodes_index.json``."""
    return {
        str(n["id"])
        for n in _index_nodes(state_dir)
        if n.get("id") and str(n.get("pfd_id") or "") in pfd_ids
    }


def in_scope_node_ids(state_dir: Path) -> set[str] | None:
    """Nodos de los flujos en scope. ``None`` = sin lotes, todo en scope."""
    pfds = in_scope_pfd_ids(state_dir)
    return None if pfds is None else node_ids_of(state_dir, pfds)


def out_of_scope_node_ids(state_dir: Path) -> set[str]:
    """Nodos de flujos que ningún lote tomó todavía — vacío si no hay lotes.

    NO descuenta ``ignored_nodes.yaml``: quien informa (la auditoría) ya tiene
    su propia lectura de los ignorados y los reporta aparte. Mezclar acá las
    dos exclusiones haría que un nodo excluido a mano se lea como "diferido".
    """
    pfds = in_scope_pfd_ids(state_dir)
    if pfds is None:
        return set()
    return {
        str(n["id"])
        for n in _index_nodes(state_dir)
        if n.get("id") and str(n.get("pfd_id") or "") not in pfds
    }


# ── Flujos migrables y lo que queda pendiente ───────────────────────────────

def migratable_flows(state_dir: Path) -> list[dict]:
    """Flujos candidatos a migrar, tal como los dejó la fase 2."""
    summary = load_json(Path(state_dir) / "flow_summary.json") or {}
    return [f for f in summary.get("flows", []) if f.get("migratable_candidate")]


def pending_flows(state_dir: Path, ignored: set[str] | None = None) -> list[dict]:
    """Flujos migrables que ningún lote tomó y que tienen algo que traducir.

    Un flujo cuyos nodos fueron TODOS excluidos a mano no queda "pendiente":
    no hay nada que hacer con él en un lote futuro.
    """
    taken = in_scope_pfd_ids(state_dir)
    if taken is None:
        return []
    ignored = ignored or set()
    return [
        f
        for f in migratable_flows(state_dir)
        if str(f.get("pfd_id")) not in taken
        and {str(n) for n in f.get("node_ids", [])} - ignored
    ]


# ── Cómo se le cuenta al usuario ────────────────────────────────────────────

def _next_number(doc: TranslationBatches | None) -> int:
    """El número que le tocaría al lote que se está eligiendo.

    Mismo criterio que ``open_next``, para que la línea que se muestra en la
    fase 4 y el lote que después se escribe no digan números distintos.
    """
    if doc is None:
        return 1
    abierto = next((b for b in doc.batches if b.status == "open"), None)
    if abierto is not None:
        return abierto.number
    return max((b.number for b in doc.batches), default=0) + 1


def scope_line(
    state_dir: Path, *, flows: list[dict] | None = None, pendientes: bool = True
) -> str:
    """Micro-línea del lote para el ``transition`` de una tarjeta o una nota.

    Vacía cuando el workspace no usa lotes: no hay nada que anunciar, y un
    ``transition`` vacío no imprime línea. Es lo que deja intacta la corrida de
    un solo lote sin un solo ``if`` en el llamador.

    ``flows`` existe para la fase 4, que necesita la línea ANTES de que el lote
    esté en disco: ``translation_batches.yaml`` lo escribe ``apply`` recién al
    cerrar la fase (ADR-0002). Con ``flows=None`` se lee el lote abierto, que
    es el caso de las fases 5 y 6.

    ``pendientes=False`` corta la cola "— N flujo(s) quedan para lotes
    siguientes" para quien ya la dice con más detalle en su propio cuerpo (la
    tarjeta de aprobación del plan la lista con sus nodos).

    Sin punto final: no es una oración sino una etiqueta de contexto, y cada
    superficie la enmarca a su modo (la fase 4 la encierra en corchetes, las
    fases 6+ la imprimen bajo el anuncio de fase).

    Determinista por diseño (sin reloj ni red): el replay de un nodo
    interrumpido reconstruye la misma línea y la tarjeta sale byte a byte
    igual.
    """
    state_dir = Path(state_dir)
    doc = load(state_dir)

    if flows is None:
        batch = next((b for b in doc.batches if b.status == "open"), None) if doc else None
        if batch is None:
            return ""
        elegidos = set(batch.pfd_ids)
        numero = batch.number
        # Preferir los flows del summary: traen node_count y la etiqueta que el
        # usuario reconoce. batch.labels queda de respaldo por si el summary
        # cambió debajo.
        flows = [f for f in migratable_flows(state_dir) if str(f.get("pfd_id")) in elegidos]
        etiquetas = [str(f.get("pfd_label") or f.get("pfd_id")) for f in flows] or list(
            batch.labels
        )
        faltan = pending_flows(state_dir)
    else:
        if not flows:
            return ""
        elegidos = {str(f.get("pfd_id")) for f in flows}
        numero = _next_number(doc)
        etiquetas = [str(f.get("pfd_label") or f.get("pfd_id")) for f in flows]
        # Los candidatos son los mismos que mira `apply._batch_flows`: con lotes
        # previos, lo que quedó pendiente; sin ellos, todo lo migrable.
        candidatos = pending_flows(state_dir) if doc is not None else migratable_flows(state_dir)
        faltan = [f for f in candidatos if str(f.get("pfd_id")) not in elegidos]

    if not etiquetas:
        return ""
    # Con 16 flujos elegidos, nombrarlos todos convierte una micro-línea en un
    # párrafo. Los primeros tres alcanzan para reconocer de qué lote se habla.
    nombres = (
        f"{', '.join(etiquetas[:3])} y {len(etiquetas) - 3} más"
        if len(etiquetas) > 3
        else ", ".join(etiquetas)
    )
    nodos = sum(int(f.get("node_count", 0)) for f in flows)
    linea = f"Lote {numero} · {nombres} ({nodos} nodos)"
    if faltan and pendientes:
        # "para lotes siguientes" y no "pendientes" a secas: diferido no es
        # descartado, y la línea tiene que decirlo sin nota al pie.
        linea += f" — {len(faltan)} flujo(s) quedan para lotes siguientes"
    return linea


# ── Escritura ───────────────────────────────────────────────────────────────

def open_next(
    state_dir: Path, pfd_ids: list[str], labels: list[str] | None = None
) -> TranslationBatch:
    """Abre un lote con esos flujos. Idempotente: si ya hay uno abierto con el
    mismo contenido lo devuelve tal cual (la fase 4 se re-ejecuta entera al
    reanudar — ADR-0002 — y no debe multiplicar lotes)."""
    doc = load(state_dir) or TranslationBatches()
    nuevos = list(dict.fromkeys(str(p) for p in pfd_ids))

    abierto = next((b for b in doc.batches if b.status == "open"), None)
    if abierto is not None:
        abierto.pfd_ids = nuevos
        abierto.labels = list(labels or [])
        _save(state_dir, doc)
        return abierto

    batch = TranslationBatch(
        number=max((b.number for b in doc.batches), default=0) + 1,
        pfd_ids=nuevos,
        labels=list(labels or []),
    )
    doc.batches.append(batch)
    _save(state_dir, doc)
    return batch


def close_current(state_dir: Path) -> TranslationBatch | None:
    """Cierra el lote abierto. Idempotente: sin lote abierto no hace nada."""
    doc = load(state_dir)
    if doc is None:
        return None
    batch = next((b for b in doc.batches if b.status == "open"), None)
    if batch is None:
        return None
    batch.status = "closed"
    batch.closed_at = datetime.now(UTC).isoformat()
    _save(state_dir, doc)
    return batch
