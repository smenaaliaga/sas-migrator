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
    except (ValidationError, ValueError) as exc:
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
