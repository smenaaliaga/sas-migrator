"""Runners LLM de fases 2/3/6 con FakeCaller: producen artefactos que pasan
los gates REALES; NeedsHuman queda registrado y el gate bloquea (nunca
silencio)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
import yaml

from sas_migrator.core.analysis import ledger
from sas_migrator.core.audit import run_audit
from sas_migrator.core.models.translation import NodeTranslation
from sas_migrator.core.utils.needs_human import unresolved
from sas_migrator.core.utils.schema_validation import check_gate
from sas_migrator.graph.builder import build_graph, initial_state
from sas_migrator.llm import phases, runtime
from sas_migrator.llm.contracts import FileMappingBatch
from sas_migrator.llm.errors import NeedsHuman
from sas_migrator.llm.fake import FakeCaller
from sas_migrator.testing.egp_builder import build_egp
from sas_migrator.testing.fake_llm import _header
from sas_migrator.testing.fake_llm import fake_improvements as _improvements_fake
from sas_migrator.testing.fake_llm import fake_reviews as _reviews_fake
from sas_migrator.testing.fake_llm import fake_translation as _translation_fake
from sas_migrator.testing.fake_llm import fake_verify as _verify_fake


@pytest.fixture(autouse=True)
def _reset_caller():
    yield
    runtime.set_caller(None)


@pytest.fixture(scope="module")
def stub_ws(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("llm_base")
    ws = root / "ws"
    (ws / "input" / "egp").mkdir(parents=True)
    (ws / "input" / "data").mkdir()
    (ws / "input" / "docs").mkdir()
    egp = build_egp(ws / "input" / "egp" / "demo.egp")
    result = build_graph().invoke(initial_state(ws, egp))
    assert result["done"] is True
    return ws


@pytest.fixture()
def ws(stub_ws: Path, tmp_path: Path) -> Path:
    dst = tmp_path / "ws"
    shutil.copytree(stub_ws, dst)
    return dst




# â”€â”€ Fase 2 â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

def test_run_analysis_passes_real_gate2(ws: Path) -> None:
    state = ws / "state"
    # partir de cero: sin reviews previas, descripciones vacÃ­as, ledger pending
    shutil.rmtree(state / "analysis_reviews")
    (state / "analysis_progress.json").unlink()
    summary = json.loads((state / "flow_summary.json").read_text(encoding="utf-8"))
    for flow in summary.get("flows", []):
        flow["description"] = ""
    (state / "flow_summary.json").write_text(json.dumps(summary), encoding="utf-8")
    ledger.cmd_init(state)
    passed, _ = check_gate(2, state)
    assert not passed, "sin reviews el gate 2 debe estar rojo"

    runtime.set_caller(FakeCaller({
        "analysis_reviews": _reviews_fake, "improvements": _improvements_fake,
    }))
    counts = phases.run_analysis(state, ws)
    ledger.cmd_sync(state)

    assert counts["pfds_ok"] == counts["pfds_total"]
    passed, errors = check_gate(2, state)
    assert passed, errors
    summary = json.loads((state / "flow_summary.json").read_text(encoding="utf-8"))
    assert any("ventas regionales" in str(f.get("description")) for f in summary["flows"])
    proposed = yaml.safe_load(
        (state / "improvements_proposed.yaml").read_text(encoding="utf-8")
    )
    assert proposed["improvements"][0]["status"] == "proposed"


def test_reviews_llevan_el_nombre_del_flujo(ws: Path) -> None:
    """El archivo se llama `<pfd_id>.json` (ancla estable, ilegible): sin el
    label adentro hay que cruzar con nodes_index para saber de qué flujo es.
    El stub y el runner real escriben la MISMA forma."""
    state = ws / "state"
    index = json.loads((state / "nodes_index.json").read_text(encoding="utf-8"))
    labels = {n["pfd_id"]: n.get("pfd_label", "") for n in index["nodes"] if n.get("pfd_id")}
    assert any(labels.values()), "el fixture debe tener flujos con nombre"

    def _labels_en_disco() -> dict[str, str]:
        return {
            doc["pfd_id"]: doc.get("pfd_label", "")
            for doc in (
                json.loads(p.read_text(encoding="utf-8"))
                for p in sorted((state / "analysis_reviews").glob("*.json"))
            )
        }

    assert _labels_en_disco() == labels  # las escribió el stub del grafo

    shutil.rmtree(state / "analysis_reviews")
    runtime.set_caller(FakeCaller({
        "analysis_reviews": _reviews_fake, "improvements": _improvements_fake,
    }))
    phases.run_analysis(state, ws)
    assert _labels_en_disco() == labels


def test_ledger_agrupa_pendientes_por_nombre_de_flujo(ws: Path, capsys) -> None:
    """`ledger status` agrupaba por pfd_id: una lista de ids opacos no dice
    qué flujo quedó a medias."""
    state = ws / "state"
    ledger.cmd_init(state, quiet=True)
    entry = json.loads((state / "analysis_progress.json").read_text(encoding="utf-8"))
    assert all(n["batch_label"] for n in entry["nodes"] if n["batch"])

    for node in entry["nodes"]:
        node["status"] = "pending"
    (state / "analysis_progress.json").write_text(json.dumps(entry), encoding="utf-8")
    ledger.cmd_status(state)
    reportado = json.loads(capsys.readouterr().out)["pending_by_batch"]
    assert "Flujo Principal" in reportado  # el label de EG, no ProcessFlowContainer-…
    # Y los pendientes de cada flujo también: el id queda entre paréntesis
    # porque es lo que recibe `mark --nodes`.
    assert "Carga datos (CodeTask-1)" in reportado["Flujo Principal"]


def test_analisis_muestra_progreso_por_flujo(ws: Path, capsys) -> None:
    """Mismo formato que la traducción: la fase 2 también son minutos de LLM
    y hasta acá no imprimía nada."""
    state = ws / "state"
    shutil.rmtree(state / "analysis_reviews")
    runtime.set_caller(FakeCaller({
        "analysis_reviews": _reviews_fake, "improvements": _improvements_fake,
    }))
    counts = phases.run_analysis(state, ws)

    err = capsys.readouterr().err
    total = counts["pfds_total"]
    for n in range(1, total + 1):
        assert f"→ [{n}/{total}]" in err, f"el flujo {n} no anunció su arranque"
        assert f"✔ [{n}/{total}]" in err, f"el flujo {n} no anunció su cierre"
    assert f"{total}/{total} listos" in err
    # La etiqueta es legible: el label del flujo y su tamaño, no el pfd_id.
    assert "nodos)" in err


def _reviews_omitiendo(nodo: str, *, siempre: bool):
    """Fake que se salta un nodo — lo que hace un modelo chico con un flujo
    largo. Con ``siempre=False`` lo omite solo la PRIMERA vez que ve ese flujo,
    para que el reintento acotado sí pueda completarlo."""
    vistos: set[str] = set()

    def _fake(user: str):
        out = _reviews_fake(user)
        pfd = _header(user)["pfd_id"]
        primera = pfd not in vistos
        vistos.add(pfd)
        if siempre or primera:
            out.reviews = [r for r in out.reviews if r.node_id != nodo]
        return out

    return _fake


def test_analisis_reintenta_los_nodos_que_el_modelo_omitio(ws: Path) -> None:
    """Un flujo con menos notas que nodos se daba por `ok`: el gate 2 —que
    cuenta NODOS— bloqueaba recién al final de la fase, con todo pago. El
    reintento va solo con los omitidos y el flujo cierra completo."""
    state = ws / "state"
    shutil.rmtree(state / "analysis_reviews")
    (state / "analysis_progress.json").unlink()  # el ledger arranca en pending
    ledger.cmd_init(state, quiet=True)
    caller = FakeCaller({
        "analysis_reviews": _reviews_omitiendo("Query-1", siempre=False),
        "improvements": _improvements_fake,
    })
    runtime.set_caller(caller)
    counts = phases.run_analysis(state, ws)
    ledger.cmd_sync(state, quiet=True)

    assert counts["pfds_ok"] == counts["pfds_total"]
    reintentos = [
        c["user_content"] for c in caller.calls
        if c["task"] == "analysis_reviews" and "REINTENTO" in c["user_content"]
    ]
    assert len(reintentos) == 1, "el reintento se pide una vez, no el flujo entero"
    assert json.loads(reintentos[0].splitlines()[0])["node_ids"] == ["Query-1"]

    progress = json.loads((state / "analysis_progress.json").read_text(encoding="utf-8"))
    assert progress["pending"] == 0
    passed, errors = check_gate(2, state)
    assert passed, errors


def test_analisis_incompleto_no_se_reporta_ok(ws: Path) -> None:
    """Si ni con el reintento aparece la nota, el flujo FALLA a la vista y deja
    needs_human — nunca un `ok` que el gate desmiente después. Lo revisado se
    guarda igual: está pago."""
    state = ws / "state"
    shutil.rmtree(state / "analysis_reviews")
    (state / "analysis_progress.json").unlink()  # el ledger arranca en pending
    ledger.cmd_init(state, quiet=True)
    runtime.set_caller(FakeCaller({
        "analysis_reviews": _reviews_omitiendo("Query-1", siempre=True),
        "improvements": _improvements_fake,
    }))
    counts = phases.run_analysis(state, ws)
    ledger.cmd_sync(state, quiet=True)

    assert counts["pfds_ok"] < counts["pfds_total"]
    pendientes = unresolved(state)
    assert any(
        i.reason == "incomplete_coverage" and "Query-1" in i.detail
        for i in pendientes
    ), pendientes
    revisados = json.loads(
        (state / "analysis_reviews" / "PFD-1.json").read_text(encoding="utf-8")
    )["reviews"]
    assert revisados and all(r["node_id"] != "Query-1" for r in revisados)
    passed, errors = check_gate(2, state)
    assert not passed
    assert any("Query-1" in e and "rewind -p 2 -n PFD-1" in e for e in errors), errors


def test_analisis_retoma_los_flujos_ya_completos(ws: Path) -> None:
    """La fase 2 rehacía las 17 llamadas de un proyecto para arreglar UN flujo.
    Un archivo que cubre todos sus nodos es artefacto ganado: no se re-pide."""
    state = ws / "state"
    shutil.rmtree(state / "analysis_reviews")
    runtime.set_caller(FakeCaller({
        "analysis_reviews": _reviews_fake, "improvements": _improvements_fake,
    }))
    phases.run_analysis(state, ws)

    caller = FakeCaller({
        "analysis_reviews": _reviews_fake, "improvements": _improvements_fake,
    })
    runtime.set_caller(caller)
    counts = phases.run_analysis(state, ws)
    assert [c["task"] for c in caller.calls] == ["improvements"]
    assert counts["pfds_ok"] == counts["pfds_total"]

    # Un flujo migrable cuyas reviews están pero cuya descripción se perdió (un
    # Ctrl-C antes de persistir el summary) tampoco es trabajo terminado.
    summary = json.loads((state / "flow_summary.json").read_text(encoding="utf-8"))
    for flow in summary["flows"]:
        if flow.get("migratable_candidate"):
            flow["description"] = ""
    (state / "flow_summary.json").write_text(json.dumps(summary), encoding="utf-8")
    caller = FakeCaller({
        "analysis_reviews": _reviews_fake, "improvements": _improvements_fake,
    })
    runtime.set_caller(caller)
    phases.run_analysis(state, ws)
    assert "analysis_reviews" in [c["task"] for c in caller.calls]
    passed, errors = check_gate(2, state)
    assert passed, errors

    # `rewind -p 2 -n PFD-1` borra el archivo del flujo: ese sí se vuelve a pedir.
    (state / "analysis_reviews" / "PFD-1.json").unlink()
    caller = FakeCaller({
        "analysis_reviews": _reviews_fake, "improvements": _improvements_fake,
    })
    runtime.set_caller(caller)
    phases.run_analysis(state, ws)
    assert [c["task"] for c in caller.calls].count("analysis_reviews") == 1


def test_un_pfd_grande_acota_el_prompt_de_analisis_completo(ws: Path) -> None:
    """El extracto por nodo solo acotaba cada nodo: un PFD de 30 nodos grandes
    armaba un user de ~600 KB sin que nada mirara el total. Si N × extracto
    excede el techo del PFD (llm.analysis_total_chars), el extracto se reparte
    en partes iguales (con piso) y el reparto se anuncia dentro del prompt."""
    from sas_migrator.core.utils.node_io import dump_node, load_node

    state = ws / "state"
    shutil.rmtree(state / "analysis_reviews")
    for path in (state / "nodes").glob("*.json"):
        node = load_node(path, required=True)
        node["code"] = "PROC SQL;\n" + ("  SELECT 1;\n" * 3000) + "QUIT;\n"
        dump_node(path, node)
    (ws / "project_config.yaml").write_text(
        "llm:\n  analysis_total_chars: 8000\n", encoding="utf-8"
    )

    caller = FakeCaller({
        "analysis_reviews": _reviews_fake, "improvements": _improvements_fake,
    })
    runtime.set_caller(caller)
    phases.run_analysis(state, ws)

    users = [c["user_content"] for c in caller.calls if c["task"] == "analysis_reviews"]
    assert users
    for user in users:
        assert "se acotó a" in user, "el reparto se anuncia en el prompt"
        assert "EXTRACTO" in user, "cada nodo declara su recorte"
        assert len(user) < 20_000, "menos que UN nodo entero: el techo total manda"


def test_analisis_en_paralelo_da_el_mismo_resultado(ws: Path) -> None:
    """max_workers>1 es una optimización, no un cambio de conducta."""
    state = ws / "state"

    def _correr(workers: int) -> tuple[dict, dict]:
        shutil.rmtree(state / "analysis_reviews", ignore_errors=True)
        (ws / "project_config.yaml").write_text(
            f"llm:\n  max_workers: {workers}\n", encoding="utf-8"
        )
        summary = json.loads((state / "flow_summary.json").read_text(encoding="utf-8"))
        for flow in summary.get("flows", []):
            flow["description"] = ""
        (state / "flow_summary.json").write_text(json.dumps(summary), encoding="utf-8")
        runtime.set_caller(FakeCaller({
            "analysis_reviews": _reviews_fake, "improvements": _improvements_fake,
        }))
        counts = phases.run_analysis(state, ws)
        reviews = {
            p.name: json.loads(p.read_text(encoding="utf-8"))
            for p in sorted((state / "analysis_reviews").glob("*.json"))
        }
        return counts, reviews

    secuencial, reviews_1 = _correr(1)
    paralelo, reviews_n = _correr(4)

    assert secuencial["pfds_ok"] == paralelo["pfds_ok"]
    assert secuencial["pfds_total"] == paralelo["pfds_total"]
    assert reviews_1 == reviews_n, "el contenido en disco no puede depender del pool"


def test_run_analysis_needs_human_blocks_gate2(ws: Path) -> None:
    state = ws / "state"
    (state / "analysis_progress.json").unlink()
    shutil.rmtree(state / "analysis_reviews")
    ledger.cmd_init(state)

    runtime.set_caller(FakeCaller({
        "analysis_reviews": NeedsHuman(
            task="analysis_reviews", reason="validation_retries_exhausted", attempts=3
        ),
        "improvements": _improvements_fake,
    }))
    phases.run_analysis(state, ws)
    ledger.cmd_sync(state)

    items = unresolved(state, phase=2)
    assert items and items[0].task == "analysis_reviews"
    passed, errors = check_gate(2, state)
    assert not passed
    assert any("needs_human" in e for e in errors)


# â”€â”€ Fase 3 â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

def _with_profile(state: Path) -> None:
    (state / "profile_report.json").write_text(
        json.dumps([{"file_path": "input/data/clientes.csv", "file_type": "csv",
                     "row_count": 10, "column_count": 2}]),
        encoding="utf-8",
    )


def test_run_matching_with_llm(ws: Path) -> None:
    state = ws / "state"
    _with_profile(state)
    runtime.set_caller(FakeCaller({
        "matching": FileMappingBatch(mappings=[{
            "file_path": "input/data/clientes.csv", "node_id": "Query-1",
            "role": "input", "confidence": 0.9,
            "reasons": ["nombre coincide con src.clientes"],
            "needs_confirmation": False,
        }]),
    }))
    counts = phases.run_matching(state, ws)
    assert counts == {"mappings": 1, "llm": True}
    doc = json.loads((state / "file_mapping.json").read_text(encoding="utf-8"))
    assert doc["mappings"][0]["node_id"] == "Query-1"
    passed, errors = check_gate(3, state)
    assert passed, errors


def test_run_matching_needs_human_fallback(ws: Path) -> None:
    state = ws / "state"
    _with_profile(state)
    runtime.set_caller(FakeCaller({
        "matching": NeedsHuman(task="matching", reason="refusal", attempts=1),
    }))
    phases.run_matching(state, ws)

    doc = json.loads((state / "file_mapping.json").read_text(encoding="utf-8"))
    assert doc["mappings"][0]["needs_confirmation"] is True
    passed, errors = check_gate(3, state)
    assert not passed and any("needs_human" in e for e in errors)


def test_run_matching_without_profiles_skips_llm(ws: Path) -> None:
    state = ws / "state"
    runtime.set_caller(FakeCaller({}))  # cualquier llamada explotarÃ­a con KeyError
    counts = phases.run_matching(state, ws)
    assert counts == {"mappings": 0, "llm": False}


# â”€â”€ Fase 6 â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

def test_run_translation_passes_real_gate6(ws: Path) -> None:
    state = ws / "state"
    # partir de cero: sin traducciones stub previas (run_translation ahora
    # retoma desde lo que ya exista en disco, no debe confundirlas con
    # traducciones reales).
    shutil.rmtree(state / "translations", ignore_errors=True)
    runtime.set_caller(FakeCaller({"translation": _translation_fake, "verify": _verify_fake}))
    counts = phases.run_translation(state, ws / "output", ws)

    assert counts["assembly_failures"] == 0
    assert counts["translated"] == counts["targets"]
    from sas_migrator.core.gen_run_all import write_run_all

    write_run_all(ws / "output")
    passed, errors = check_gate(6, state)
    assert passed, errors
    mapping = json.loads((state / "sas_python_mapping.json").read_text(encoding="utf-8"))
    assert all(m["confidence"] == "medium" for m in mapping["mappings"])


def test_run_translation_failed_node_is_needs_human_and_gate_blocks(ws: Path) -> None:
    state = ws / "state"
    shutil.rmtree(state / "translations", ignore_errors=True)

    def flaky(user: str) -> NodeTranslation:
        head = _header(user)
        if head["node_id"] == "CodeTask-1":
            raise NeedsHuman(task="translation", reason="validation_retries_exhausted",
                             attempts=3)
        return _translation_fake(user)

    runtime.set_caller(FakeCaller({"translation": flaky, "verify": _verify_fake}))
    counts = phases.run_translation(state, ws / "output", ws)
    assert counts["translated"] == counts["targets"] - 1

    items = unresolved(state, phase=6)
    assert [i.node_id for i in items] == ["CodeTask-1"]
    # El gate 6 solo LEE la auditorÃ­a; la produce la fase (graph/nodes.py).
    # AcÃ¡ se invoca run_translation directo, asÃ­ que el audit se corre aparte.
    run_audit(state, ws / "output")
    passed, errors = check_gate(6, state)
    assert not passed
    assert any("needs_human" in e for e in errors)
    assert any("without SAS->Python mapping" in e for e in errors), (
        "la auditorÃ­a tambiÃ©n reporta el nodo sin mapping (doble seÃ±al)"
    )


def test_run_translation_static_failure_is_recorded(ws: Path) -> None:
    """Un nodo que nunca pasa el chequeo agota los reintentos y va a la cola â€”
    y NO queda persistido en state/translations/ como si estuviera hecho."""
    state = ws / "state"
    shutil.rmtree(state / "translations", ignore_errors=True)

    def bad_code(user: str) -> NodeTranslation:
        nt = _translation_fake(user)
        if _header(user)["node_id"] == "CodeTask-2":
            return nt.model_copy(update={"cells": ["df.to_parquet('x')\n"]})
        return nt

    caller = FakeCaller({"translation": bad_code, "verify": _verify_fake})
    runtime.set_caller(caller)
    counts = phases.run_translation(state, ws / "output", ws)

    assert counts["translated"] == counts["targets"] - 1
    assert counts["assembly_failures"] == 0, (
        "el fallo estÃ¡tico se ataja al traducir, no al ensamblar"
    )
    items = unresolved(state, phase=6)
    assert [i.node_id for i in items] == ["CodeTask-2"]
    assert items[0].task == "translation" and items[0].reason == "static_check_failed"
    assert "to_parquet" in items[0].detail, "el motivo exacto queda en la cola"
    assert items[0].attempts == phases.MAX_TRANSLATION_RETRIES + 1

    assert not (state / "translations" / "CodeTask-2.json").exists(), (
        "una traducciÃ³n rechazada no se persiste: si se persistiera, el "
        "retomar-desde-disco la darÃ­a por hecha y no se reintentarÃ­a nunca"
    )
    malas = [
        c for c in caller.calls
        if c["task"] == "translation" and '"node_id": "CodeTask-2"' in c["user_content"]
    ]
    assert len(malas) == phases.MAX_TRANSLATION_RETRIES + 1
    assert "to_parquet" in malas[-1]["user_content"], (
        "el reintento le dice al modelo por quÃ© se lo rechazÃ³"
    )

    # Los intentos rechazados quedan en disco: sin esto, el cÃ³digo que el
    # modelo escribiÃ³ muere en memoria y el post-mortem de un needs_human es
    # adivinar contra quÃ© regla peleaba (el trace guarda el hash, no el texto).
    rechazados = sorted((state / "translations" / "rejected").glob("CodeTask-2-*.json"))
    assert len(rechazados) == phases.MAX_TRANSLATION_RETRIES + 1
    ultimo = json.loads(rechazados[-1].read_text(encoding="utf-8"))
    assert ultimo["node_id"] == "CodeTask-2"
    assert ultimo["intento"] == phases.MAX_TRANSLATION_RETRIES + 1
    assert any("to_parquet" in m for m in ultimo["motivos"])
    assert ultimo["translation"]["cells"] == ["df.to_parquet('x')\n"], (
        "el cÃ³digo rechazado se guarda entero, no solo el motivo"
    )


def test_run_translation_retries_until_the_node_is_clean(ws: Path) -> None:
    """El reintento no es ceremonia: si el segundo intento sale bien, el nodo
    entra al notebook y nadie queda en la cola."""
    state = ws / "state"
    shutil.rmtree(state / "translations", ignore_errors=True)
    intentos: dict[str, int] = {}

    def flaky_once(user: str) -> NodeTranslation:
        nt = _translation_fake(user)
        nid = _header(user)["node_id"]
        intentos[nid] = intentos.get(nid, 0) + 1
        if nid == "CodeTask-2" and intentos[nid] == 1:
            # bare_except: un rechazo que SÍ requiere retraducción (x = x ya no
            # lo es — el autofix lo cura sin gastar intento).
            return nt.model_copy(
                update={"cells": ["try:\n    ventas = 1\nexcept:\n    pass\n"]}
            )
        return nt

    runtime.set_caller(FakeCaller({"translation": flaky_once, "verify": _verify_fake}))
    counts = phases.run_translation(state, ws / "output", ws)

    assert counts["translated"] == counts["targets"]
    assert counts["assembly_failures"] == 0
    assert unresolved(state, phase=6) == []
    assert intentos["CodeTask-2"] == 2


def test_autoasignacion_se_cura_sin_gastar_reintento(ws: Path) -> None:
    """'ANIO = ANIO' era el 65% de los rechazos de una corrida real y el retry
    no lo corregía. Ahora se elimina por AST antes del chequeo: el nodo pasa al
    primer intento, la línea no queda en el artefacto y el warning lo declara."""
    state = ws / "state"
    shutil.rmtree(state / "translations", ignore_errors=True)
    intentos: dict[str, int] = {}

    def con_tic(user: str) -> NodeTranslation:
        nt = _translation_fake(user)
        nid = _header(user)["node_id"]
        intentos[nid] = intentos.get(nid, 0) + 1
        if nid == "CodeTask-2":
            return nt.model_copy(update={"cells": ["ANIO = ANIO\n" + nt.cells[0]]})
        return nt

    runtime.set_caller(FakeCaller({"translation": con_tic, "verify": _verify_fake}))
    counts = phases.run_translation(state, ws / "output", ws)

    assert counts["translated"] == counts["targets"]
    assert unresolved(state, phase=6) == []
    assert intentos["CodeTask-2"] == 1, "el tic se cura sin retraducir"

    doc = json.loads(
        (state / "translations" / "CodeTask-2.json").read_text(encoding="utf-8")
    )
    assert "ANIO = ANIO" not in "".join(doc["cells"])
    assert any("autofix" in w and "ANIO = ANIO" in w for w in doc["warnings"])


def test_ruta_absoluta_se_cura_sin_gastar_reintento(ws: Path) -> None:
    """S1_b de Síntesis_M_CR18 agotó sus 3 intentos rebotando entre
    `absolute_path` e `incomplete_translation`: cada rechazo re-emite el nodo
    entero y arreglar un extremo rompía el otro. Reescribir la ruta es
    mecánico, así que el intento se aprovecha."""
    state = ws / "state"
    shutil.rmtree(state / "translations", ignore_errors=True)
    intentos: dict[str, int] = {}

    def con_ruta_absoluta(user: str) -> NodeTranslation:
        nt = _translation_fake(user)
        nid = _header(user)["node_id"]
        intentos[nid] = intentos.get(nid, 0) + 1
        if nid == "CodeTask-2":
            cell = 'base = pd.read_excel("/samba/BCCH/INFO_AUX/BD.xlsx")\n'
            return nt.model_copy(update={"cells": [cell + nt.cells[0]]})
        return nt

    runtime.set_caller(
        FakeCaller({"translation": con_ruta_absoluta, "verify": _verify_fake})
    )
    counts = phases.run_translation(state, ws / "output", ws)

    assert counts["translated"] == counts["targets"]
    assert unresolved(state, phase=6) == []
    assert intentos["CodeTask-2"] == 1, "la ruta se reescribe sin retraducir"

    doc = json.loads(
        (state / "translations" / "CodeTask-2.json").read_text(encoding="utf-8")
    )
    codigo = "".join(doc["cells"])
    assert "/samba/" not in codigo
    assert 'Path("data") / "INFO_AUX" / "BD.xlsx"' in codigo
    assert "from pathlib import Path" in doc["imports"]
    # La ruta original no se pierde: el revisor tiene que poder ver de dónde
    # salía el archivo para poblar el árbol de datos del workspace.
    assert any("autofix" in w and "/samba/" in w for w in doc["warnings"])


def test_progreso_por_nodo_se_imprime_en_stderr(ws: Path, capsys) -> None:
    """Una corrida de N nodos sin señal de vida es una caja negra. Cada nodo
    anuncia ARRANQUE y cierre: un nodo grande son varios minutos, y avisar solo
    al terminar deja la consola muda todo ese rato."""
    state = ws / "state"
    shutil.rmtree(state / "translations", ignore_errors=True)
    runtime.set_caller(FakeCaller({"translation": _translation_fake, "verify": _verify_fake}))
    counts = phases.run_translation(state, ws / "output", ws)

    err = capsys.readouterr().err
    total = counts["targets"]
    for n in range(1, total + 1):
        assert f"→ [{n}/{total}]" in err, f"el nodo {n} no anunció su arranque"
        assert f"✔ [{n}/{total}]" in err, f"el nodo {n} no anunció su cierre"
    assert err.count(": ok") == total
    assert f"{total}/{total} listos" in err, "el cierre lleva el acumulado"
    # Y con el nombre del nodo: `CodeTask-vRkhqURhrfdncIIr` no dice qué se está
    # traduciendo. El id queda porque los labels de EG se repiten.
    assert "Carga datos (CodeTask-1)" in err


def test_progreso_en_paralelo_aparea_arranque_y_cierre(ws: Path, capsys) -> None:
    """Con workers en paralelo las líneas salen intercaladas: el número es la
    posición fija del nodo, así que las dos líneas de un nodo siguen apareando."""
    import re

    state = ws / "state"
    shutil.rmtree(state / "translations", ignore_errors=True)
    (ws / "project_config.yaml").write_text("llm:\n  max_workers: 4\n", encoding="utf-8")
    caller = FakeCaller({"translation": _translation_fake, "verify": _verify_fake})
    runtime.set_caller(caller)
    counts = phases.run_translation(state, ws / "output", ws)

    err = capsys.readouterr().err
    total = counts["targets"]
    # El id va entre paréntesis (la etiqueta es "Nombre del nodo (Id)"): es lo
    # que aparea las dos líneas, no la primera palabra del nombre.
    arranques = dict(re.findall(r"→ \[(\d+)/\d+\] .*\((\S+)\) …", err))
    cierres = dict(re.findall(r"✔ \[(\d+)/\d+\] .*\((\S+)\):", err))
    assert len(arranques) == total and arranques == cierres, (
        "cada nodo tiene arranque y cierre con el MISMO número"
    )


def test_stale_bad_translation_on_disk_is_retranslated(ws: Path) -> None:
    """Una traducciÃ³n invÃ¡lida de una corrida vieja no se hereda como hecha."""
    state = ws / "state"
    trans_dir = state / "translations"
    shutil.rmtree(trans_dir, ignore_errors=True)
    trans_dir.mkdir(parents=True)
    # JSON crudo a propÃ³sito: con el contrato fuerte (cells min_length=1) ya no
    # se puede CONSTRUIR un NodeTranslation vacÃ­o â€” pero un artefacto viejo en
    # disco puede traerlo, y model_validate lo rechaza al cargarlo.
    (trans_dir / "CodeTask-2.json").write_text(
        json.dumps({"node_id": "CodeTask-2", "node_label": "viejo", "cells": []}),
        encoding="utf-8",
    )

    runtime.set_caller(FakeCaller({"translation": _translation_fake, "verify": _verify_fake}))
    counts = phases.run_translation(state, ws / "output", ws)

    assert counts["translated"] == counts["targets"]
    assert unresolved(state, phase=6) == []
    regenerada = json.loads((trans_dir / "CodeTask-2.json").read_text(encoding="utf-8"))
    assert regenerada["cells"], "el .json vacÃ­o se reemplazÃ³ por una traducciÃ³n real"


def test_una_traduccion_que_pisa_un_parametro_se_retraduce_sola(ws: Path) -> None:
    """El caso real: el plan no declaraba `&Year` (venía de una evidencia
    recortada), el traductor puso `Year = 2024` y esa traducción quedó cacheada
    como buena. Arreglado el plan, la vieja tiene que caerse sola: el chequeo
    corre contra el plan VIGENTE, así que no hay que borrar nada a mano."""
    state = ws / "state"
    plan_path = state / "translation_plan.json"
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    for t in plan["targets"]:
        if t["node_id"] == "CodeTask-2":
            t["macro_params"] = ["ANIO"]
    plan_path.write_text(json.dumps(plan), encoding="utf-8")

    trans_dir = state / "translations"
    shutil.rmtree(trans_dir, ignore_errors=True)
    trans_dir.mkdir(parents=True)
    (trans_dir / "CodeTask-2.json").write_text(
        json.dumps({
            "node_id": "CodeTask-2", "node_label": "viejo", "strategy": "pandas",
            "cells": ["ANIO = 2024  # parámetro\ndf = leer(ANIO)\n"],
        }),
        encoding="utf-8",
    )

    runtime.set_caller(FakeCaller({"translation": _translation_fake, "verify": _verify_fake}))
    phases.run_translation(state, ws / "output", ws)

    regenerada = json.loads((trans_dir / "CodeTask-2.json").read_text(encoding="utf-8"))
    assert not any("ANIO = 2024" in c for c in regenerada["cells"])


def test_verificador_revise_dispara_una_retraduccion_y_queda_en_el_sidecar(ws: Path) -> None:
    """El segundo par de ojos: revise → UNA re-traducción con los issues como
    nota → re-verificación. Todo queda en state/translation_review.json."""
    from sas_migrator.llm.contracts import TranslationVerdict, VerifyIssue

    state = ws / "state"
    shutil.rmtree(state / "translations", ignore_errors=True)
    (state / "translation_review.json").unlink(missing_ok=True)
    veredictos: dict[str, int] = {}

    def picky_verify(user: str) -> TranslationVerdict:
        head = _header(user)
        nid = head["node_id"]
        veredictos[nid] = veredictos.get(nid, 0) + 1
        if nid == "CodeTask-2" and veredictos[nid] == 1:
            return TranslationVerdict(
                node_id=nid, verdict="revise",
                issues=[VerifyIssue(kind="missing_logic",
                                    detail="falta el filtro WHERE periodo del SAS")],
                confidence="low",
            )
        return TranslationVerdict(node_id=nid, verdict="approve", confidence="high")

    caller = FakeCaller({"translation": _translation_fake, "verify": picky_verify})
    runtime.set_caller(caller)
    counts = phases.run_translation(state, ws / "output", ws)

    assert counts["translated"] == counts["targets"]
    assert veredictos["CodeTask-2"] == 2, "re-verificó tras la re-traducción"
    # la re-traducción recibió los issues como nota
    retraducciones = [
        c for c in caller.calls
        if c["task"] == "translation" and '"node_id": "CodeTask-2"' in c["user_content"]
    ]
    assert len(retraducciones) == 2
    assert "falta el filtro WHERE" in retraducciones[-1]["user_content"]
    # sidecar con el veredicto final
    doc = json.loads((state / "translation_review.json").read_text(encoding="utf-8"))
    by_id = {r["node_id"]: r for r in doc["reviews"]}
    assert by_id["CodeTask-2"]["verdict"] == "approve"
    assert by_id["CodeTask-2"]["revised"] is True


def test_la_fase_declara_sus_tareas_antes_del_progreso(ws: Path) -> None:
    """`anunciar_config` existía para que la fase adelantara el anuncio y era
    código muerto: el anuncio salía indentado dentro del primer item de
    progreso — justo lo que su docstring decía resolver."""
    state = ws / "state"
    shutil.rmtree(state / "translations", ignore_errors=True)
    caller = FakeCaller({"translation": _translation_fake, "verify": _verify_fake})
    runtime.set_caller(caller)
    phases.run_translation(state, ws / "output", ws)
    assert "translation" in caller.anunciadas and "verify" in caller.anunciadas


def test_un_api_error_en_un_nodo_no_cancela_los_demas(ws: Path) -> None:
    """Un 429 persistente (tras los 8 reintentos del SDK) subía por
    future.result() y cancelaba TODOS los pendientes: una corrida de horas se
    perdía por un nodo. Ahora ese nodo va a needs_human(api_error) y el resto
    se traduce igual."""
    import anthropic
    import httpx

    state = ws / "state"
    shutil.rmtree(state / "translations", ignore_errors=True)

    def flaky(user: str):
        head = _header(user)
        if head["node_id"] == "CodeTask-2":
            raise anthropic.APIConnectionError(
                request=httpx.Request("POST", "https://api.anthropic.com")
            )
        return _translation_fake(user)

    runtime.set_caller(FakeCaller({"translation": flaky, "verify": _verify_fake}))
    counts = phases.run_translation(state, ws / "output", ws)

    assert counts["translated"] == counts["targets"] - 1
    items = unresolved(state, phase=6)
    assert [i.node_id for i in items] == ["CodeTask-2"]
    assert items[0].reason == "api_error"
    assert "APIConnectionError" in items[0].detail


def test_un_nodo_terco_escala_al_modelo_configurado_antes_de_needs_human(ws: Path) -> None:
    """`llm.escalation_by_task.translation` formaliza el «Sonnet para los
    nodos tercos»: agotados los reintentos con el modelo base, UN intento más
    con el modelo fuerte antes de rendirse."""
    state = ws / "state"
    shutil.rmtree(state / "translations", ignore_errors=True)
    (ws / "project_config.yaml").write_text(
        "llm:\n  escalation_by_task: {translation: claude-sonnet-5}\n",
        encoding="utf-8",
    )

    def terco(user: str):
        nt = _translation_fake(user)
        if _header(user)["node_id"] == "CodeTask-2":
            return nt.model_copy(update={"cells": ["def roto(:\n"]})
        return nt

    caller = FakeCaller({"translation": terco, "verify": _verify_fake})
    runtime.set_caller(caller)
    phases.run_translation(state, ws / "output", ws)

    de_ese_nodo = [
        c for c in caller.calls
        if c["task"] == "translation" and '"node_id": "CodeTask-2"' in c["user_content"]
    ]
    assert [c["model"] for c in de_ese_nodo] == [None, None, None, "claude-sonnet-5"]
    items = unresolved(state, phase=6)
    assert [i.node_id for i in items] == ["CodeTask-2"]
    assert items[0].attempts == 4


def test_un_nodo_terco_agota_su_presupuesto_y_los_demas_siguen(ws: Path) -> None:
    """El peor caso por nodo era ~20 llamadas de 128k de salida sin más techo
    que el presupuesto global — que corta la corrida entera. Con
    llm.max_calls_per_node, el nodo terco cae a needs_human y el resto sigue."""
    state = ws / "state"
    shutil.rmtree(state / "translations", ignore_errors=True)
    (ws / "project_config.yaml").write_text(
        "llm:\n  max_calls_per_node: 2\n", encoding="utf-8"
    )
    llamadas = {"CodeTask-2": 0}

    def terco(user: str):
        head = _header(user)
        nt = _translation_fake(user)
        if head["node_id"] == "CodeTask-2":
            llamadas["CodeTask-2"] += 1
            # sintaxis rota: el chequeo estático rechaza y fuerza el retry
            return nt.model_copy(update={"cells": ["def roto(:\n"]})
        return nt

    runtime.set_caller(FakeCaller({"translation": terco, "verify": _verify_fake}))
    counts = phases.run_translation(state, ws / "output", ws)

    assert llamadas["CodeTask-2"] == 2, "el tope corta la tercera llamada"
    assert counts["translated"] == counts["targets"] - 1
    items = unresolved(state, phase=6)
    assert [i.node_id for i in items] == ["CodeTask-2"]
    assert items[0].reason == "node_budget_exhausted"


def test_nodo_partido_se_verifica_por_tramos_con_veredicto_agregado() -> None:
    """El verificador tiene el mismo techo de prompt que el traductor: un nodo
    partido se revisa tramo a tramo — nunca el SAS entero de una — y el
    veredicto agregado es revise si CUALQUIER tramo lo pide, con la confianza
    del peor y cada issue diciendo de qué tramo vino."""
    from sas_migrator.core.models.translation import Confidence, NodeTranslation
    from sas_migrator.llm.contracts import TranslationVerdict, VerifyIssue

    tramos_sas = ["PROC SQL; SELECT 1; QUIT;\n", "DATA b; SET a; RUN;\n"]
    partes = [
        NodeTranslation(node_id="N", cells=["x = 1\n"]),
        NodeTranslation(node_id="N", cells=["y = x\n"]),
    ]
    vistos: list[str] = []

    def verify(user: str) -> TranslationVerdict:
        vistos.append(user)
        if "DATA b" in user:
            return TranslationVerdict(
                node_id="N", verdict="revise",
                issues=[VerifyIssue(kind="missing_logic", detail="falta el SET")],
                confidence="low",
            )
        return TranslationVerdict(node_id="N", verdict="approve", confidence="high")

    caller = FakeCaller({"verify": verify})
    v = phases._verify_tramos(
        caller, {"node_id": "N"}, list(zip(tramos_sas, partes, strict=True))
    )

    assert len(vistos) == 2, "una llamada por tramo"
    assert all(("PROC SQL" in u) != ("DATA b" in u) for u in vistos), \
        "cada llamada ve SOLO su tramo, nunca el SAS entero"
    assert v.verdict == "revise"
    assert v.confidence == Confidence.LOW
    assert v.issues and v.issues[0].detail == "[tramo 2/2] falta el SET"


def test_traduccion_paralela_produce_lo_mismo_que_secuencial(ws: Path) -> None:
    """max_workers>1 es una optimización, no un cambio de conducta: mismos
    counts, mismo mapping, notebooks idénticos (el ensamblado es secuencial)."""
    state = ws / "state"
    shutil.rmtree(state / "translations", ignore_errors=True)
    runtime.set_caller(FakeCaller({"translation": _translation_fake, "verify": _verify_fake}))
    counts_seq = phases.run_translation(state, ws / "output", ws)
    mapping_seq = (state / "sas_python_mapping.json").read_text(encoding="utf-8")

    shutil.rmtree(state / "translations", ignore_errors=True)
    (ws / "project_config.yaml").write_text("llm:\n  max_workers: 4\n", encoding="utf-8")
    runtime.set_caller(FakeCaller({"translation": _translation_fake, "verify": _verify_fake}))
    counts_par = phases.run_translation(state, ws / "output", ws)

    assert counts_par == counts_seq
    assert (state / "sas_python_mapping.json").read_text(encoding="utf-8") == mapping_seq


def test_verificador_off_no_llama_y_revise_llega_al_audit(ws: Path) -> None:
    from sas_migrator.core.audit import run_audit as _run_audit

    state = ws / "state"
    shutil.rmtree(state / "translations", ignore_errors=True)
    (ws / "project_config.yaml").write_text(
        "translation:\n  verify: off\n", encoding="utf-8"
    )
    # sin task verify registrado: si se llamara, KeyError
    runtime.set_caller(FakeCaller({"translation": _translation_fake}))
    counts = phases.run_translation(state, ws / "output", ws)
    assert counts["translated"] == counts["targets"]

    # un revise no resuelto aparece en la auditoría como medium (no bloquea)
    (state / "translation_review.json").write_text(
        json.dumps({"reviews": [{
            "node_id": "CodeTask-2", "verdict": "revise",
            "issues": [{"kind": "wrong_semantics", "detail": "join equivocado"}],
            "confidence": "low", "revised": False,
        }]}),
        encoding="utf-8",
    )
    _run_audit(state, ws / "output")
    audit = json.loads((state / "node_translation_audit.json").read_text(encoding="utf-8"))
    ver = [i for i in audit.get("issues", []) if i.get("category") == "verification"]
    assert ver and ver[0]["severity"] == "medium"
    assert "join equivocado" in ver[0]["detail"]


def test_corrupt_translation_json_is_retranslated(ws: Path, capsys) -> None:
    """Un .json ilegible en translations/ (kill a mitad de escritura, ediciÃ³n a
    mano) no crashea la fase: se saltea con aviso y el nodo se re-traduce."""
    state = ws / "state"
    trans_dir = state / "translations"
    shutil.rmtree(trans_dir, ignore_errors=True)
    trans_dir.mkdir(parents=True)
    (trans_dir / "CodeTask-2.json").write_text(
        '{"node_id": "CodeTask-2", "cells": [', encoding="utf-8"
    )

    runtime.set_caller(FakeCaller({"translation": _translation_fake, "verify": _verify_fake}))
    counts = phases.run_translation(state, ws / "output", ws)

    assert counts["translated"] == counts["targets"]
    assert unresolved(state, phase=6) == []
    regenerada = json.loads((trans_dir / "CodeTask-2.json").read_text(encoding="utf-8"))
    assert regenerada["cells"], "el .json corrupto se reemplazÃ³ por una traducciÃ³n real"
    assert "se re-traduce" in capsys.readouterr().err


# â”€â”€ Pipeline completo con LLM fake + entrevistas â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

def test_full_pipeline_llm_fake_and_interviews(tmp_path: Path) -> None:
    """DoD Etapa 4: sobre el .egp sintÃ©tico, con caller fake y entrevistas
    reales, el pipeline completa las 9 fases y los notebooks pasan gate 6."""
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.types import Command

    ws = tmp_path / "ws"
    (ws / "input" / "egp").mkdir(parents=True)
    (ws / "input" / "data").mkdir()
    (ws / "input" / "docs").mkdir()
    egp = build_egp(ws / "input" / "egp" / "demo.egp")

    from sas_migrator.testing.fake_llm import default_fake_caller

    runtime.set_caller(default_fake_caller())

    graph = build_graph(checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "llm-e2e"}}
    result = graph.invoke(initial_state(ws, egp, stub_mode=False), config)
    steps = 0
    while "__interrupt__" in result:
        payload = result["__interrupt__"][0].value
        answers = []
        for q in payload["questions"]:
            if q["question_type"] == "multi_choice":
                value = "todos"
            elif q["options"]:
                value = q.get("recommended_default") or q["options"][0]
            else:
                value = q.get("recommended_default") or "respuesta sintÃ©tica"
            answers.append({"question_id": q["id"], "value": value})
        result = graph.invoke(
            Command(resume={"card_id": payload["card_id"], "answers": answers,
                            "free_text": ""}),
            config,
        )
        steps += 1
        assert steps < 40

    assert result["done"] is True
    gates = [(g["phase"], g["passed"]) for g in result["gate_history"]]
    assert gates == [(p, True) for p in range(9)]
    mapping = json.loads(
        (ws / "state" / "sas_python_mapping.json").read_text(encoding="utf-8")
    )
    assert {m["confidence"] for m in mapping["mappings"]} == {"medium"}, (
        "la traducciÃ³n vino del caller fake, no del stub"
    )


# â”€â”€ semillas M-xxx (fichas que el LLM no puede derivar de la evidencia) â”€â”€â”€â”€â”€â”€

def test_seeded_improvements_absent_file_is_inert(tmp_path):
    from sas_migrator.llm.phases import _seeded_improvements

    assert _seeded_improvements(tmp_path) == []


def test_seeded_improvement_is_validated_and_forced_to_proposed(tmp_path):
    from sas_migrator.llm.phases import _seeded_improvements

    (tmp_path / "improvements_seed.yaml").write_text(
        "improvements:\n"
        "  - id: M-901\n"
        "    category: modernization\n"
        "    title: Usar el SDK oficial\n"
        "    description: d\n"
        "    justification: j\n"
        "    impact: medium\n"
        "    effort: low\n"
        "    risk: medium\n"
        "    recommendation: Rechazar por ahora\n"
        "    status: approved\n"          # sembrar no aprueba
        "    affected_nodes: [CT-1]\n",
        encoding="utf-8",
    )
    seeded = _seeded_improvements(tmp_path)
    assert [i["id"] for i in seeded] == ["M-901"]
    assert seeded[0]["status"] == "proposed"


def test_seeded_improvement_with_bad_category_raises(tmp_path):
    import pytest
    from pydantic import ValidationError

    from sas_migrator.llm.phases import _seeded_improvements

    (tmp_path / "improvements_seed.yaml").write_text(
        "improvements:\n  - id: M-902\n    category: inventada\n    title: t\n",
        encoding="utf-8",
    )
    with pytest.raises(ValidationError):
        _seeded_improvements(tmp_path)


# â”€â”€ Nodos grandes: truncar en silencio es peor que fallar â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

def _state_con_nodo(tmp_path: Path, code: str) -> Path:
    state = tmp_path / "state"
    (state / "nodes").mkdir(parents=True)
    (state / "nodes" / "N-1.json").write_text(
        json.dumps({"code": code}), encoding="utf-8"
    )
    return state


def test_node_code_no_trunca_nunca(tmp_path: Path) -> None:
    """El recorte lo decide quien arma el prompt, no el lector del artefacto."""
    from sas_migrator.llm import phases

    state = _state_con_nodo(tmp_path, "x" * 500_000)
    assert len(phases._node_code(state, "N-1")) == 500_000


def test_extracto_de_analisis_declara_lo_que_omite(tmp_path: Path) -> None:
    """Un modelo que no sabe que ve un extracto cree que el nodo termina ahÃ­."""
    from sas_migrator.llm import phases

    state = _state_con_nodo(tmp_path, "y" * 1000)
    extracto = phases._node_excerpt(state, "N-1", 400)
    assert "EXTRACTO" in extracto and "600" in extracto and "1000" in extracto
    # Bajo el lÃ­mite no se anuncia nada.
    assert "EXTRACTO" not in phases._node_excerpt(state, "N-1", 5000)


def test_split_corta_entre_bloques_nunca_dentro_de_uno() -> None:
    from sas_migrator.llm.phases import split_sas_blocks

    code = (
        "PROC SQL;\n  CREATE TABLE a AS SELECT * FROM x;\nQUIT;\n"
        "DATA b;\n  SET a;\nRUN;\n"
        "PROC SORT DATA=b;\n  BY z;\nRUN;\n"
    )
    trozos = split_sas_blocks(code, 60)
    assert len(trozos) > 1
    assert "".join(trozos) == code, "no se pierde ni se duplica una lÃ­nea"
    for t in trozos:
        assert t.lstrip().upper().startswith(("PROC", "DATA")), t


def test_bloque_indivisible_mas_grande_que_el_techo_no_se_parte() -> None:
    """Sin corte honesto, el nodo va a needs_human â€” no se traduce a medias."""
    from sas_migrator.llm.phases import split_sas_blocks

    gigante = "PROC SQL;\n" + "  SELECT 1;\n" * 5000 + "QUIT;\n"
    assert split_sas_blocks(gigante, 1000) == []


def test_nodo_sin_corte_posible_bloquea_el_gate() -> None:
    from sas_migrator.llm import phases
    from sas_migrator.llm.errors import NeedsHuman

    gigante = "PROC SQL;\n" + "  SELECT 1;\n" * 200_000 + "QUIT;\n"
    with pytest.raises(NeedsHuman) as exc:
        phases._translate_node(
            None, system=[], target={"node_id": "N-1"}, code=gigante, db_aliases=[]
        )
    assert exc.value.reason == "node_code_too_large"


def test_merge_conserva_orden_dedupea_imports_y_baja_la_confianza() -> None:
    from sas_migrator.core.models.translation import Confidence, NodeTranslation
    from sas_migrator.llm.phases import merge_translations

    p1 = NodeTranslation(node_id="N", imports=["import pandas as pd"], cells=["a = 1\n"],
                         confidence=Confidence.HIGH, warnings=["ojo con a"])
    p2 = NodeTranslation(node_id="N", imports=["import pandas as pd", "import numpy as np"],
                         cells=["b = a + 1\n"], confidence=Confidence.LOW)
    merged = merge_translations([p1, p2])

    assert merged.cells == ["a = 1\n", "b = a + 1\n"], "orden de ejecuciÃ³n del SAS"
    assert merged.imports == ["import pandas as pd", "import numpy as np"]
    assert merged.confidence == Confidence.LOW, "no mÃ¡s confiable que su peor tramo"
    assert any("NODO PARTIDO" in w for w in merged.warnings)
    assert any("[parte 1/2] ojo con a" == w for w in merged.warnings)


def test_merge_conserva_la_traceability_de_todas_las_partes() -> None:
    from sas_migrator.core.models.translation import NodeTranslation, Traceability
    from sas_migrator.llm.phases import merge_translations

    p1 = NodeTranslation(node_id="N", cells=["a = 1\n"], traceability=Traceability(
        sas_construct="PROC SQL CREATE TABLE", business_rule="arma la base"))
    p2 = NodeTranslation(node_id="N", cells=["b = 2\n"], traceability=Traceability(
        sas_construct="DATA step MERGE", business_rule="cruza con clientes"))
    merged = merge_translations([p1, p2])
    assert merged.traceability.sas_construct == "PROC SQL CREATE TABLE + DATA step MERGE"
    assert merged.traceability.business_rule == "arma la base / cruza con clientes"


def test_split_ignora_proc_en_comentarios_y_strings() -> None:
    """Un PROC comentado o dentro de un string no es una frontera de bloque:
    cortar ahÃ­ partÃ­a una sentencia al medio."""
    from sas_migrator.llm.phases import split_sas_blocks

    bloque1 = (
        "DATA b;\n"
        "  /* PROC SORT viejo, no usar */\n"
        "  SET a;\n"
        "  x = 'PROC MEANS en un string';\n"
        "* PROC TRANSPOSE comentado de statement;\n"
        "RUN;\n"
    )
    bloque2 = "PROC SORT DATA=b;\n  BY z;\nRUN;\n"
    code = bloque1 + bloque2
    trozos = split_sas_blocks(code, len(code) - 1)  # obliga a partir
    assert "".join(trozos) == code
    assert trozos == [bloque1, bloque2], "el Ãºnico corte vÃ¡lido es el PROC real"


def test_translation_context_propaga_cell_logging_del_plan(tmp_path):
    """La decisión B5b viaja plan → setup → system blocks (fewshots con _log)."""
    from sas_migrator.llm.phases import _translation_context

    state = tmp_path / "state"
    state.mkdir()

    setup_off = _translation_context(state, {"cell_logging": False})
    assert setup_off.cell_logging is False
    assert all("_log" not in b for b in setup_off.system)

    setup_on = _translation_context(state, {"cell_logging": True})
    assert setup_on.cell_logging is True
    assert any("_log(" in b for b in setup_on.system), "fewshots/contexto modelan _log"
