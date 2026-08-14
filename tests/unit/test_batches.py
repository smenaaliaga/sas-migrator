"""Lotes de traducción: sin el archivo nada cambia; con él, el scope manda."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from sas_migrator.core import batches
from sas_migrator.core.utils.fsio import dump_json

# Los dos prefijos de pfd_id conviven en un mismo .egp real (3 PFD- y 13
# ProcessFlowContainer- en Proc_Salidas_Gob_REV): filtrar por prefijo perdería
# el 23% de los nodos.
VENTAS = "PFD-ventas"
COSTOS = "ProcessFlowContainer-costos"


@pytest.fixture()
def state(tmp_path: Path) -> Path:
    st = tmp_path / "state"
    st.mkdir()
    dump_json(
        st / "nodes_index.json",
        {
            "nodes": [
                {"id": "CodeTask-1", "pfd_id": VENTAS, "pfd_label": "Ventas"},
                {"id": "CodeTask-2", "pfd_id": VENTAS, "pfd_label": "Ventas"},
                {"id": "CodeTask-3", "pfd_id": COSTOS, "pfd_label": "Costos"},
            ]
        },
    )
    dump_json(
        st / "flow_summary.json",
        {
            "flows": [
                {
                    "pfd_id": VENTAS, "pfd_label": "Ventas", "node_count": 2,
                    "node_ids": ["CodeTask-1", "CodeTask-2"], "migratable_candidate": True,
                },
                {
                    "pfd_id": COSTOS, "pfd_label": "Costos", "node_count": 1,
                    "node_ids": ["CodeTask-3"], "migratable_candidate": True,
                },
                {
                    "pfd_id": "OrderedListContainer-x", "node_count": 0,
                    "node_ids": [], "migratable_candidate": False,
                },
            ]
        },
    )
    return st


def test_sin_archivo_todo_esta_en_scope(state: Path) -> None:
    """La retrocompatibilidad no es un detalle: es lo que deja intactos los
    workspaces existentes, el stub mode y los golden de determinismo."""
    assert batches.load(state) is None
    assert batches.current_pfd_ids(state) is None
    assert batches.in_scope_pfd_ids(state) is None
    assert batches.in_scope_node_ids(state) is None
    assert batches.out_of_scope_node_ids(state) == set()
    assert batches.pending_flows(state) == []


def test_lote_abierto_define_el_scope(state: Path) -> None:
    batch = batches.open_next(state, [VENTAS], ["Ventas"])

    assert batch.number == 1 and batch.status == "open"
    assert batches.current_pfd_ids(state) == {VENTAS}
    assert batches.in_scope_node_ids(state) == {"CodeTask-1", "CodeTask-2"}
    assert batches.out_of_scope_node_ids(state) == {"CodeTask-3"}
    assert [f["pfd_id"] for f in batches.pending_flows(state)] == [COSTOS]


def test_lote_cerrado_sigue_en_scope_y_el_siguiente_se_suma(state: Path) -> None:
    """`current` es lo que se traduce ahora; `in_scope` es todo lo que ya
    existe como notebook — la validación del lote 2 no puede olvidar el 1."""
    batches.open_next(state, [VENTAS], ["Ventas"])
    cerrado = batches.close_current(state)
    assert cerrado is not None and cerrado.closed_at

    assert batches.current_pfd_ids(state) is None  # ningún lote abierto
    assert batches.in_scope_pfd_ids(state) == {VENTAS}

    segundo = batches.open_next(state, [COSTOS], ["Costos"])
    assert segundo.number == 2
    assert batches.current_pfd_ids(state) == {COSTOS}
    assert batches.in_scope_pfd_ids(state) == {VENTAS, COSTOS}
    assert batches.out_of_scope_node_ids(state) == set()
    assert batches.pending_flows(state) == []


def test_open_next_es_idempotente(state: Path) -> None:
    """La fase 4 se re-ejecuta completa al reanudar (ADR-0002): responder la
    misma tarjeta dos veces no puede abrir dos lotes."""
    batches.open_next(state, [VENTAS], ["Ventas"])
    batches.open_next(state, [VENTAS], ["Ventas"])

    doc = batches.load(state)
    assert doc is not None and len(doc.batches) == 1

    # Cambiar de opinión antes de cerrar reescribe el lote abierto, no agrega.
    batches.open_next(state, [VENTAS, COSTOS], ["Ventas", "Costos"])
    doc = batches.load(state)
    assert doc is not None and len(doc.batches) == 1
    assert doc.batches[0].pfd_ids == [VENTAS, COSTOS]


def test_close_current_sin_lote_abierto_no_hace_nada(state: Path) -> None:
    assert batches.close_current(state) is None
    batches.open_next(state, [VENTAS])
    batches.close_current(state)
    assert batches.close_current(state) is None


def test_flujo_enteramente_ignorado_no_queda_pendiente(state: Path) -> None:
    batches.open_next(state, [VENTAS])
    assert batches.pending_flows(state, ignored={"CodeTask-3"}) == []


def test_archivo_corrupto_falla_fuerte(state: Path) -> None:
    """Degradar a "todo en scope" traduciría el proyecto entero justo cuando
    el usuario pidió un flujo."""
    (state / batches.BATCHES_FILE).write_text(
        "batches: [{number: 1, status: quien_sabe}]", encoding="utf-8"
    )
    with pytest.raises(batches.BatchesError):
        batches.current_pfd_ids(state)


def test_yaml_que_ni_parsea_tambien_es_batches_error(state: Path) -> None:
    """Un archivo que no parsea está tan corrupto como uno con el schema
    equivocado — degradaba distinto (YAMLError crudo)."""
    (state / batches.BATCHES_FILE).write_text("batches: [sin cerrar", encoding="utf-8")
    with pytest.raises(batches.BatchesError):
        batches.load(state)


def test_lotes_corruptos_no_terminan_en_migracion_completa(state: Path) -> None:
    """El cierre del grafo tragaba el BatchesError con un `except Exception` y
    la corrida terminaba reportando «migración base completa» — exactamente la
    degradación silenciosa que ese error existe para impedir, un piso más
    arriba. Ahora el cierre lo registra en needs_human y lo dice."""
    from sas_migrator.core.utils.needs_human import unresolved
    from sas_migrator.graph import nodes

    (state / batches.BATCHES_FILE).write_text(
        "batches: [{number: 1, status: quien_sabe}]", encoding="utf-8"
    )
    out = nodes.finish({"workspace": str(state.parent)})

    assert not any("completa" in n for n in out["notes"])
    assert any("needs_human" in n for n in out["notes"])
    items = unresolved(state, phase=9)
    assert items and items[0].reason == "batches_unreadable"


# ── La línea que ve el usuario ──────────────────────────────────────────────


def test_sin_lotes_no_hay_linea(state: Path) -> None:
    """Un transition vacío no imprime línea: la corrida de un solo lote queda
    igual que siempre sin un `if` en cada llamador."""
    assert batches.scope_line(state) == ""


def test_la_linea_nombra_lote_flujos_nodos_y_lo_que_queda(state: Path) -> None:
    batches.open_next(state, [VENTAS], ["Ventas"])
    assert batches.scope_line(state) == (
        "Lote 1 · Ventas (2 nodos) — 1 flujo(s) quedan para lotes siguientes"
    )


def test_sin_pendientes_la_linea_no_promete_un_lote_siguiente(state: Path) -> None:
    batches.open_next(state, [VENTAS, COSTOS], ["Ventas", "Costos"])
    assert batches.scope_line(state) == "Lote 1 · Ventas, Costos (3 nodos)"


def test_la_linea_se_arma_antes_de_que_el_lote_este_en_disco(state: Path) -> None:
    """La fase 4 la necesita ANTES de escribir el YAML (ADR-0002: nada se
    persiste hasta cerrar el nodo), y el número tiene que ser el mismo que
    después usará open_next."""
    elegidos = [f for f in batches.migratable_flows(state) if f["pfd_id"] == VENTAS]
    assert batches.scope_line(state, flows=elegidos) == batches.scope_line(
        state, flows=elegidos
    )
    assert "Lote 1 · Ventas (2 nodos)" in batches.scope_line(state, flows=elegidos)

    batches.open_next(state, [VENTAS], ["Ventas"])
    batches.close_current(state)
    restantes = [f for f in batches.migratable_flows(state) if f["pfd_id"] == COSTOS]
    assert batches.scope_line(state, flows=restantes).startswith("Lote 2 · Costos (1 nodos)")


def test_la_linea_no_enumera_dieciseis_flujos(state: Path) -> None:
    """Con el proyecto entero elegido, nombrarlos todos convierte la
    micro-línea en un párrafo."""
    muchos = [
        {"pfd_id": f"PFD-{i}", "pfd_label": f"Flujo {i}", "node_count": 1} for i in range(16)
    ]
    linea = batches.scope_line(state, flows=muchos)
    assert "Flujo 0, Flujo 1, Flujo 2 y 13 más (16 nodos)" in linea


def test_el_yaml_se_lee_sin_cruzarlo_con_otro_artefacto(state: Path) -> None:
    batches.open_next(state, [VENTAS], ["Ventas"])
    doc = yaml.safe_load((state / batches.BATCHES_FILE).read_text(encoding="utf-8"))
    assert doc["batches"][0]["labels"] == ["Ventas"]
    assert json.dumps(doc)  # serializable: viaja a status --json sin traducción
