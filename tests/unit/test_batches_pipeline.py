"""Traducción por lotes de punta a punta.

Un proyecto real (147 nodos, 16 flujos) no entra en una corrida. Acá se corre
la migración en DOS lotes sobre un .egp con dos Process Flows y se verifica lo
que hace creíble la entrega parcial: el lote cierra completo (notebooks +
gates), lo diferido queda declarado y no bloquea, y el segundo lote no toca ni
un byte de lo entregado en el primero.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from sas_migrator.cli.main import app
from sas_migrator.core import batches
from sas_migrator.service import MigrationSession, SessionStatus
from sas_migrator.testing.egp_builder import build_egp
from sas_migrator.testing.fake_llm import default_fake_caller

PRINCIPAL = "Flujo Principal (4 nodos) · PFD-1"


@pytest.fixture(autouse=True)
def _fake_llm():
    from sas_migrator.llm import runtime

    runtime.set_caller(default_fake_caller())
    yield
    runtime.set_caller(None)


@pytest.fixture()
def ws(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    (ws / "input" / "egp").mkdir(parents=True)
    (ws / "input" / "data").mkdir()
    (ws / "input" / "docs").mkdir()
    build_egp(ws / "input" / "egp" / "demo.egp", second_flow=True)
    return ws


def _script(tmp_path: Path, name: str, extra: dict | None = None) -> Path:
    path = tmp_path / name
    answers = {
        "B1-initial": {
            "Q-001": "Flujo de ventas de demostración.",
            "Q-002": "no",
            "Q-003": "no",
        }
    }
    answers.update(extra or {})
    path.write_text(
        yaml.safe_dump({"default": "recommended", "answers": answers}, allow_unicode=True),
        encoding="utf-8",
    )
    return path


def _notebooks(ws: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted((ws / "output").glob("*.ipynb"))}


def test_primer_lote_entrega_solo_su_flujo(ws: Path, tmp_path: Path) -> None:
    runner = CliRunner()
    script = _script(tmp_path, "lote1.yaml", {"B2-scope:flows": {"Q-B2-1L": PRINCIPAL}})
    result = runner.invoke(
        app, ["run", "--workspace", str(ws), "--no-stub", "--answers-file", str(script)]
    )
    assert result.exit_code == 0, result.output

    state = ws / "state"
    # El lote quedó registrado y cerrado, con el otro flujo pendiente (no
    # excluido: `ignored_nodes.yaml` no lo menciona).
    doc = batches.load(state)
    assert doc is not None
    assert [(b.number, b.status, b.pfd_ids) for b in doc.batches] == [(1, "closed", ["PFD-1"])]
    assert [f["pfd_id"] for f in batches.pending_flows(state)] == ["PFD-2"]
    ignored = yaml.safe_load((state / "ignored_nodes.yaml").read_text(encoding="utf-8"))
    assert "CodeTask-4" not in (ignored.get("ignored_nodes") or [])

    # El plan sigue siendo el universo completo (el gate 5 lo exige así).
    plan = json.loads((state / "translation_plan.json").read_text(encoding="utf-8"))
    assert {str(t["pfd_id"]) for t in plan["targets"]} == {"PFD-1", "PFD-2"}

    # Pero solo se tradujo el flujo del lote.
    traducidos = {p.stem for p in (state / "translations").glob("*.json")}
    assert "CodeTask-4" not in traducidos
    assert "CodeTask-1" in traducidos

    # Un flujo sin traducir no deja un notebook de puro título.
    assert list(_notebooks(ws)) == ["NB-01_flujo_principal.ipynb"]

    # Y el nodo diferido está declarado, no perdido: sin hallazgo `high` de
    # cobertura (eso bloquearía el gate 6) pero con su propio renglón.
    audit = json.loads((state / "node_translation_audit.json").read_text(encoding="utf-8"))
    assert audit["deferred_nodes"] == ["CodeTask-4"]
    assert audit["summary"]["deferred_count"] == 1
    assert not [
        i for i in audit["issues"] if i["severity"] == "high" and i["node_id"] == "CodeTask-4"
    ]
    md = (state / "node_translation_audit.md").read_text(encoding="utf-8")
    assert "Deferred nodes" in md

    # El cierre dice que falta trabajo y con qué comando sigue.
    assert "Quedan 1 flujo(s) sin traducir" in result.output
    assert "sas-migrator resume" in result.output


def test_segundo_lote_no_toca_lo_ya_entregado(ws: Path, tmp_path: Path) -> None:
    runner = CliRunner()
    lote1 = _script(tmp_path, "lote1.yaml", {"B2-scope:flows": {"Q-B2-1L": PRINCIPAL}})
    assert (
        runner.invoke(
            app, ["run", "--workspace", str(ws), "--no-stub", "--answers-file", str(lote1)]
        ).exit_code
        == 0
    )
    entregado = _notebooks(ws)

    # `resume` sobre una corrida completa con flujos pendientes abre el lote
    # siguiente; sin respuesta explícita entra todo lo que queda.
    lote2 = _script(tmp_path, "lote2.yaml")
    result = runner.invoke(
        app, ["resume", "--workspace", str(ws), "--answers-file", str(lote2)]
    )
    assert result.exit_code == 0, result.output

    state = ws / "state"
    doc = batches.load(state)
    assert doc is not None
    assert [(b.number, b.status, b.pfd_ids) for b in doc.batches] == [
        (1, "closed", ["PFD-1"]),
        (2, "closed", ["PFD-2"]),
    ]
    assert batches.pending_flows(state) == []

    ahora = _notebooks(ws)
    assert set(ahora) == {"NB-01_flujo_principal.ipynb", "NB-02_flujo_secundario.ipynb"}
    # Byte a byte: un lote nuevo no puede reescribir la entrega anterior.
    assert ahora["NB-01_flujo_principal.ipynb"] == entregado["NB-01_flujo_principal.ipynb"]

    audit = json.loads((state / "node_translation_audit.json").read_text(encoding="utf-8"))
    assert audit["deferred_nodes"] == []
    assert "Quedan" not in result.output


def test_sin_lotes_el_pipeline_es_el_de_siempre(ws: Path, tmp_path: Path) -> None:
    """La retrocompatibilidad, comprobada donde importa: sin responder la
    pregunta del lote no se escribe el artefacto y se traduce todo de una."""
    runner = CliRunner()
    script = _script(tmp_path, "todo.yaml")
    result = runner.invoke(
        app, ["run", "--workspace", str(ws), "--no-stub", "--answers-file", str(script)]
    )
    assert result.exit_code == 0, result.output

    state = ws / "state"
    assert not (state / batches.BATCHES_FILE).exists()
    assert len(_notebooks(ws)) == 2
    audit = json.loads((state / "node_translation_audit.json").read_text(encoding="utf-8"))
    assert audit["summary"]["deferred_count"] == 0
    assert "Quedan" not in result.output


def test_status_muestra_lotes_y_pendientes(ws: Path, tmp_path: Path) -> None:
    runner = CliRunner()
    script = _script(tmp_path, "lote1.yaml", {"B2-scope:flows": {"Q-B2-1L": PRINCIPAL}})
    runner.invoke(
        app, ["run", "--workspace", str(ws), "--no-stub", "--answers-file", str(script)]
    )

    salida = runner.invoke(app, ["status", "--workspace", str(ws)])
    assert salida.exit_code == 0
    assert "Lotes:" in salida.output
    assert "Flujo Secundario" in salida.output

    como_json = runner.invoke(app, ["status", "--workspace", str(ws), "--json"])
    lotes = json.loads(como_json.output)["batches"]
    assert [b["number"] for b in lotes["closed"]] == [1]
    assert [f["label"] for f in lotes["pending_flows"]] == ["Flujo Secundario"]


def test_un_typo_en_la_pregunta_del_lote_no_borra_el_alcance(ws: Path, monkeypatch) -> None:
    """El caso real: `Q-B2-1` y `Q-B2-1L` son dos listas largas en la misma
    tarjeta. Escribir mal el lote rechaza la tarjeta entera, y re-preguntarla
    entera hacía retipear el alcance que ya estaba bien."""
    preguntadas: list[str] = []

    def _prompt(text, *args, **kwargs):
        qid = text.strip().split()[0]
        preguntadas.append(qid)
        # Primer intento inválido en el lote; al reintento, el flujo 1 por
        # número. El resto por Enter (default recomendado).
        if qid == "Q-B2-1L":
            return "solo 1" if preguntadas.count("Q-B2-1L") == 1 else "1"
        return ""

    monkeypatch.setattr("sas_migrator.cli.main.typer.prompt", _prompt)
    result = CliRunner().invoke(app, ["run", "--workspace", str(ws), "--no-stub"])
    assert result.exit_code == 0, result.output

    assert preguntadas.count("Q-B2-1L") == 2, "la culpable sí se re-pregunta"
    assert preguntadas.count("Q-B2-1") == 1, "el alcance ya era válido: no se retipea"
    assert preguntadas.count("Q-B2-3") == 1

    # Y el número resolvió al flujo de verdad: un lote con PFD-1 y nada más.
    doc = batches.load(ws / "state")
    assert doc is not None
    assert [(b.number, b.pfd_ids) for b in doc.batches] == [(1, ["PFD-1"])]
    assert set(_notebooks(ws)) == {"NB-01_flujo_principal.ipynb"}


def test_resume_sin_pendientes_no_reabre_nada(ws: Path, tmp_path: Path) -> None:
    """`resume` solo abre lote nuevo si QUEDA algo: sobre una migración
    terminada tiene que seguir siendo un no-op, no un rewind sorpresa."""
    session = MigrationSession(ws)
    assert session.start(stub_mode=True).status == SessionStatus.COMPLETED
    assert session.pending_batch_flows() == []
    assert session.resume().status == SessionStatus.COMPLETED
