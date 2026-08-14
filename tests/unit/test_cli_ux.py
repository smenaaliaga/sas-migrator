"""UX de la CLI — el contrato de lo que el usuario ve y de cómo sale el proceso.

No prueba el pipeline (eso es `test_session.py`): prueba que el preflight
bloquee antes de gastar, que los errores salgan por stderr con código estable,
que `status` diga dónde quedó y qué sigue, y que interrumpir una entrevista sea
una pausa y no un traceback.
"""

from __future__ import annotations

import json
from pathlib import Path

import click
import pytest
from typer.testing import CliRunner

from sas_migrator.cli.main import EXIT_BLOCKED, EXIT_INTERRUPTED, EXIT_USAGE, app
from sas_migrator.cli.render import PHASE_NAMES, render_phases
from sas_migrator.service import MigrationSession
from sas_migrator.service.preflight import FAIL, OK, WARN, run_checks
from sas_migrator.testing.egp_builder import build_egp
from sas_migrator.testing.fake_llm import default_fake_caller


@pytest.fixture(autouse=True)
def _fake_llm():
    from sas_migrator.llm import runtime

    runtime.set_caller(default_fake_caller())
    yield
    runtime.set_caller(None)


def make_workspace(root: Path) -> Path:
    ws = root / "ws"
    (ws / "input" / "egp").mkdir(parents=True)
    (ws / "input" / "data").mkdir()
    build_egp(ws / "input" / "egp" / "demo.egp")
    return ws


# ── Preflight (doctor) ───────────────────────────────────────────────────────


def test_doctor_falla_sin_egp_y_dice_donde_ponerlo(tmp_path: Path) -> None:
    """El fallo más común es el más barato de detectar: no hay .egp."""
    ws = tmp_path / "vacio"
    ws.mkdir()
    result = CliRunner().invoke(app, ["doctor", "-w", str(ws)])
    assert result.exit_code == EXIT_BLOCKED
    assert "input/egp/" in result.output
    # La CLI resuelve el workspace (casing real del disco en Windows); el test
    # compara contra la misma ruta resuelta o la comparación depende del casing
    # de %TEMP%/%USERNAME%.
    assert str(ws.resolve() / "input" / "egp") in result.output  # el hint dice la ruta exacta


def test_doctor_pasa_en_workspace_valido(tmp_path: Path) -> None:
    ws = make_workspace(tmp_path)
    result = CliRunner().invoke(app, ["doctor", "-w", str(ws)])
    assert result.exit_code == 0, result.output
    assert "Se puede correr" in result.output or "Todo en orden" in result.output


def test_doctor_no_confunde_advertencia_con_bloqueo(tmp_path: Path) -> None:
    """Un WARN describe lo que faltará más tarde; no puede impedir arrancar."""
    ws = make_workspace(tmp_path)
    report = run_checks(ws)
    assert report.ok
    assert any(c.status == WARN for c in report.checks), "sin config ni referencias hay warns"
    assert all(c.hint for c in report.checks if c.status != OK), (
        "un chequeo que falla sin decir cómo arreglarlo deja al usuario en la "
        "misma cacería que vino a evitar"
    )


def test_doctor_advierte_peculiaridades_de_foundry_y_haiku(tmp_path: Path, monkeypatch) -> None:
    """cache_read=0 se midió DESPUÉS de 95 llamadas: estas advertencias valen
    un WARN antes de gastar."""
    from sas_migrator.service.preflight import check_credential

    ws = make_workspace(tmp_path)
    (ws / "project_config.yaml").write_text(
        "llm:\n  provider: foundry\n  model: claude-haiku-4-5-20251001\n"
        "  foundry_resource: r\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("sas_migrator.llm.runtime.caller_injected", lambda: False)
    monkeypatch.setattr("sas_migrator.llm.env.load_env", lambda ws=None: None)
    monkeypatch.setenv("ANTHROPIC_FOUNDRY_API_KEY", "k")
    checks = check_credential(ws)
    warns = " ".join(c.detail for c in checks if c.status == WARN)
    assert "Foundry" in warns or "caching" in warns
    assert "4096" in warns


def test_doctor_nombra_las_macro_vars_que_el_egp_necesita(tmp_path: Path) -> None:
    """Decir «vacío» obliga a ir a buscar cuáles. Extraído el .egp el migrador
    YA las sabe: son las que van a la celda `parameters`."""
    from sas_migrator.service.preflight import check_config

    ws = make_workspace(tmp_path)
    # Sin config, `check_config` corta antes de llegar a las macro vars.
    (ws / "project_config.yaml").write_text("", encoding="utf-8")
    (ws / "state" / "nodes").mkdir(parents=True)
    # Del código de los nodos, no de la evidencia: esa es un recorte de las 20
    # más frecuentes y con 21 macro vars deja una sin nombrar — justo la que
    # después no va a tener valor.
    (ws / "state" / "nodes" / "CodeTask-1.json").write_text(
        json.dumps({"id": "CodeTask-1", "code_lines": [
            "WHERE ANIO=&ANIO AND TRIM=&TRIM;",
            # Las credenciales van a os.environ, nunca a este YAML: pedirlas acá
            # sería empujar al usuario a commitear un secreto.
            'SERVERPASS="&DB_PASSWORD";',
        ]}),
        encoding="utf-8",
    )

    macro = next(c for c in check_config(ws) if c.name == "run.macro_params")
    assert macro.status == WARN
    assert "ANIO" in macro.detail and "TRIM" in macro.detail
    assert "PASSWORD" not in macro.detail

    # Declarada una, el chequeo solo reclama la que falta.
    (ws / "project_config.yaml").write_text(
        "run:\n  macro_params:\n    ANIO: 2024\n", encoding="utf-8"
    )
    macro = next(c for c in check_config(ws) if c.name == "run.macro_params")
    assert macro.status == WARN
    assert "TRIM" in macro.detail and "falta" in macro.detail


def test_doctor_no_advierte_por_librerias_solo_permitidas(tmp_path: Path) -> None:
    """`allowed_imports` es una lista BLANCA, no de dependencias: su default
    permite scipy y pyreadstat, así que compararla contra el entorno hacía que
    todo workspace nuevo naciera con un warning que nadie podía accionar."""
    from sas_migrator.service.preflight import check_target_env

    ws = make_workspace(tmp_path)
    (checks,) = check_target_env(ws)
    assert checks.status == OK, checks.detail

    # Ensamblado ya: ahora sí hay un contrato real que verificar.
    (ws / "output").mkdir(exist_ok=True)
    (ws / "output" / "requirements.txt").write_text(
        "# emitido por el ensamblador\npandas\nmodulo_que_no_existe\n",
        encoding="utf-8",
    )
    (checks,) = check_target_env(ws)
    assert checks.status == WARN
    assert "modulo_que_no_existe" in checks.detail
    assert "pandas" not in checks.detail, "pandas está instalado; no es un faltante"


def test_preflight_sin_directorio_no_sigue_chequeando(tmp_path: Path) -> None:
    report = run_checks(tmp_path / "no-existe")
    assert [c.status for c in report.checks] == [FAIL]


def test_doctor_sugiere_status_si_hay_migracion_en_curso(tmp_path: Path) -> None:
    ws = make_workspace(tmp_path)
    MigrationSession(ws).start(stub_mode=True)
    result = CliRunner().invoke(app, ["doctor", "-w", str(ws)])
    assert "sas-migrator status" in result.output
    assert "en curso" in result.output


def test_run_real_sin_credencial_no_arranca(tmp_path: Path, monkeypatch) -> None:
    """El fallo más caro de descubrir tarde: falta la key y pega en la fase 2,
    después de que el usuario ya contestó la entrevista inicial."""
    from sas_migrator.llm import runtime

    monkeypatch.setattr(runtime, "caller_injected", lambda: False)
    monkeypatch.delenv("ANTHROPIC_FOUNDRY_API_KEY", raising=False)
    monkeypatch.setattr("sas_migrator.llm.env.load_env", lambda ws=None: None)

    ws = make_workspace(tmp_path)
    arrancó = []
    monkeypatch.setattr(
        MigrationSession, "start", lambda self, *a, **k: arrancó.append(True)
    )
    result = CliRunner().invoke(app, ["run", "-w", str(ws)])
    assert result.exit_code == EXIT_USAGE
    assert not arrancó, "no puede gastar una sola llamada sin credencial"
    assert "doctor" in result.output

    # …y --no-check es la salida de emergencia si el chequeo se equivoca
    CliRunner().invoke(app, ["run", "-w", str(ws), "--no-check"])
    assert arrancó


def test_run_stub_no_exige_credencial(tmp_path: Path, monkeypatch) -> None:
    from sas_migrator.llm import runtime

    monkeypatch.setattr(runtime, "caller_injected", lambda: False)
    monkeypatch.delenv("ANTHROPIC_FOUNDRY_API_KEY", raising=False)
    ws = make_workspace(tmp_path)
    result = CliRunner().invoke(app, ["run", "-w", str(ws), "--stub"])
    assert result.exit_code == 0, result.output


# ── status ───────────────────────────────────────────────────────────────────


def test_status_muestra_las_fases_y_el_proximo_paso(tmp_path: Path) -> None:
    ws = make_workspace(tmp_path)
    MigrationSession(ws).start(stub_mode=False)  # se detiene en la primera tarjeta
    result = CliRunner().invoke(app, ["status", "-w", str(ws)])
    assert result.exit_code == 0, result.output
    for name in PHASE_NAMES.values():
        assert name in result.output, "las 10 fases con su estado, no solo el número"
    assert "Entrevista pendiente: B1-initial" in result.output
    assert "Próximo paso: sas-migrator resume" in result.output


def test_status_json_es_parseable(tmp_path: Path) -> None:
    """Un tablero para leer y un JSON para scriptear; nunca los dos mezclados."""
    ws = make_workspace(tmp_path)
    MigrationSession(ws).start(stub_mode=True)
    result = CliRunner().invoke(app, ["status", "-w", str(ws), "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["status"] == "completed"
    assert data["completed_phases"] == list(range(9))
    assert data["needs_human"] == []
    assert "llm" in data


def test_status_sin_migracion_sugiere_doctor(tmp_path: Path) -> None:
    ws = make_workspace(tmp_path)
    result = CliRunner().invoke(app, ["status", "-w", str(ws)])
    assert result.exit_code == 0
    assert "Sin migración iniciada" in result.output
    assert "sas-migrator doctor" in result.output


def test_status_no_repite_los_needs_human_como_errores_de_gate(tmp_path: Path) -> None:
    """20 items en la cola no pueden imprimirse dos veces: el tablero se vuelve
    una pared de texto y el error que sí importa queda enterrado."""
    from sas_migrator.core.utils import needs_human

    ws = make_workspace(tmp_path)
    MigrationSession(ws).start(stub_mode=True)
    needs_human.record(
        ws / "state", phase=6, task="assembly", reason="static_check_failed",
        node_id="CodeTask-1", detail="absolute_path: ruta absoluta literal",
    )
    result = CliRunner().invoke(app, ["status", "-w", str(ws)])
    assert result.output.count("NH-001") == 1
    assert "absolute_path" in result.output, "el detail distingue un item de otro"
    assert "needs_human.yaml" in result.output, "dice dónde se resuelve"


def test_status_nombra_el_nodo_de_cada_needs_human(tmp_path: Path) -> None:
    """`CodeTask-vRkhqURhrfdncIIr` no le dice a nadie qué hay que arreglar, y
    esta es la lista que bloquea el gate."""
    from sas_migrator.core.utils import needs_human

    ws = make_workspace(tmp_path)
    MigrationSession(ws).start(stub_mode=True)
    needs_human.record(
        ws / "state", phase=6, task="translation", reason="refusal",
        node_id="CodeTask-1", node_label="Carga maestro clientes",
    )
    result = CliRunner().invoke(app, ["status", "-w", str(ws)])
    assert "Carga maestro clientes (CodeTask-1)" in result.output


def test_render_phases_marca_donde_esta(tmp_path: Path) -> None:
    text = render_phases(3, [0, 1, 2])
    assert "✅ 0  Intake" in text
    assert "▶ 3  Profiling + matching   ← acá" in text
    assert " · 4  Entrevista post-análisis" in text


# ── Interrupción y errores ───────────────────────────────────────────────────


def test_ctrl_c_en_entrevista_es_una_pausa(tmp_path: Path, monkeypatch) -> None:
    """Lo contestado vive en el checkpoint: interrumpir no pierde nada, y el
    mensaje tiene que decirlo en vez de escupir un traceback."""
    ws = make_workspace(tmp_path)

    def _abort(*args, **kwargs):
        raise click.exceptions.Abort()

    monkeypatch.setattr("sas_migrator.cli.main.typer.prompt", _abort)
    result = CliRunner().invoke(app, ["run", "-w", str(ws)])
    assert result.exit_code == EXIT_INTERRUPTED
    assert "Interrumpido" in result.output
    assert "sas-migrator resume" in result.output


def test_guion_incompleto_dice_que_falta(tmp_path: Path) -> None:
    ws = make_workspace(tmp_path)
    script = tmp_path / "answers.yaml"
    script.write_text("answers: {}\n", encoding="utf-8")  # sin default: recommended
    result = CliRunner().invoke(app, ["run", "-w", str(ws), "-a", str(script)])
    assert result.exit_code == EXIT_USAGE
    assert "B1-initial" in result.output
    assert "default: recommended" in result.output


def test_status_declara_un_artefacto_ilegible_en_vez_de_ocultarlo(tmp_path: Path) -> None:
    """Un translation_batches.yaml corrupto se veía como «este workspace no
    usa lotes» mientras el gate 4 bloqueaba por él: el tablero mentía por
    omisión justo cuando algo se había roto."""
    ws = make_workspace(tmp_path)
    assert CliRunner().invoke(app, ["run", "-w", str(ws), "--stub"]).exit_code == 0
    (ws / "state" / "translation_batches.yaml").write_text(
        "batches: [{number: 1, status: quien_sabe}]", encoding="utf-8"
    )
    result = CliRunner().invoke(app, ["status", "-w", str(ws)])
    assert result.exit_code == 0
    assert "translation_batches.yaml ilegible" in result.output

    como_json = CliRunner().invoke(app, ["status", "-w", str(ws), "--json"])
    doc = json.loads(como_json.output)
    assert any("translation_batches" in p for p in doc["problems"])


def test_decisions_lista_lo_ya_decidido(tmp_path: Path) -> None:
    """`status` muestra la tarjeta pendiente; lo DECIDIDO no se veía hasta el
    DECISIONS.md de la fase 8."""
    ws = make_workspace(tmp_path)
    assert CliRunner().invoke(app, ["run", "-w", str(ws), "--stub"]).exit_code == 0
    result = CliRunner().invoke(app, ["decisions", "-w", str(ws)])
    assert result.exit_code == 0
    assert "Alcance" in result.output
    assert "rewind --phase 4" in result.output


def test_answers_template_lista_las_tarjetas_del_workspace(tmp_path: Path) -> None:
    """El formato del guion vivía en un docstring y los ids había que
    descubrirlos corriendo la entrevista."""
    ws = make_workspace(tmp_path)
    assert CliRunner().invoke(app, ["run", "-w", str(ws), "--stub"]).exit_code == 0
    result = CliRunner().invoke(app, ["answers-template", "-w", str(ws)])
    assert result.exit_code == 0
    assert "default: recommended" in result.output
    assert "B1-initial:" in result.output
    assert "Q-003" in result.output
    assert "# opciones:" in result.output


def test_run_sobre_migracion_en_curso_confirma(tmp_path: Path) -> None:
    """`run` re-invoca desde el principio; el comando para continuar es
    `resume` — y pisar una corrida en curso merece una pregunta."""
    ws = make_workspace(tmp_path)
    assert CliRunner().invoke(app, ["run", "-w", str(ws), "--stub"]).exit_code == 0
    result = CliRunner().invoke(
        app, ["run", "-w", str(ws), "--no-check"], input="n\n"
    )
    assert result.exit_code != 0
    assert "en curso" in result.output


def test_guion_con_valor_invalido_corta_y_nombra_la_pregunta(tmp_path: Path) -> None:
    """`answers_from_script` devuelve lo mismo para la misma tarjeta: dejar que
    el grafo re-preguntara una respuesta rechazada era un bucle INFINITO. Un
    valor inválido en el guion corta en el acto, nombrando la pregunta."""
    ws = make_workspace(tmp_path)
    script = tmp_path / "answers.yaml"
    script.write_text(
        "default: recommended\n"
        "answers:\n"
        "  B1-initial:\n"
        '    Q-003: "quizás"\n',  # no es una opción de la lista
        encoding="utf-8",
    )
    result = CliRunner().invoke(app, ["run", "-w", str(ws), "-a", str(script)])
    assert result.exit_code == EXIT_USAGE
    assert "Q-003" in result.output
    assert "inválida" in result.output


def test_rewind_a_una_fase_no_alcanzada_explica(tmp_path: Path) -> None:
    ws = make_workspace(tmp_path)
    result = CliRunner().invoke(app, ["rewind", "-w", str(ws), "-p", "6"])
    assert result.exit_code == EXIT_USAGE
    assert "sas-migrator status" in result.output


def test_rewind_avisa_que_la_fase_va_a_retomar_lo_ya_hecho(tmp_path: Path) -> None:
    """Rebobinar a la 6 con las traducciones en disco se veía idéntico a
    rehacerla: misma salida, cero llamadas al LLM, y el mismo resultado que ya
    estaba bloqueando el gate. La única pista era la fecha de los archivos."""
    ws = make_workspace(tmp_path)
    trans = ws / "state" / "translations"
    trans.mkdir(parents=True)
    for nid in ("CodeTask-1", "CodeTask-2"):
        (trans / f"{nid}.json").write_text("{}", encoding="utf-8")

    result = CliRunner().invoke(app, ["rewind", "-w", str(ws), "-p", "6"])
    assert "tiene 2 traducción(es) en disco" in result.output
    assert "--fresh" in result.output


def test_rewind_fresh_descarta_lo_que_la_fase_retomaria(tmp_path: Path) -> None:
    """Lo que el usuario quiere decir con «rehacer la fase 6»: que TRADUZCA."""
    ws = make_workspace(tmp_path)
    trans = ws / "state" / "translations"
    trans.mkdir(parents=True)
    for nid in ("CodeTask-1", "CodeTask-2", "CodeTask-3"):
        (trans / f"{nid}.json").write_text("{}", encoding="utf-8")

    # -n acota: se rehace ese nodo, los otros dos siguen valiendo.
    result = CliRunner().invoke(app, ["rewind", "-w", str(ws), "-p", "6", "-n", "CodeTask-2"])
    assert "1 traducción(es) descartada(s)" in result.output
    assert sorted(p.stem for p in trans.glob("*.json")) == ["CodeTask-1", "CodeTask-3"]

    result = CliRunner().invoke(app, ["rewind", "-w", str(ws), "-p", "6", "--fresh"])
    assert "2 traducción(es) descartada(s)" in result.output
    assert list(trans.glob("*.json")) == []


def test_rewind_fresh_en_una_fase_que_no_retoma_nada_lo_dice(tmp_path: Path) -> None:
    """La fase 5 recalcula el plan sola: no hay nada ganado que descartar, y
    prometer que se descartó algo sería la misma mentira al revés."""
    ws = make_workspace(tmp_path)
    (ws / "state").mkdir(parents=True, exist_ok=True)
    result = CliRunner().invoke(app, ["rewind", "-w", str(ws), "-p", "5", "--fresh"])
    assert "no retoma nada entre corridas" in result.output


def test_phase_fuera_de_rango_se_rechaza_antes_de_tocar_el_checkpoint(tmp_path: Path) -> None:
    ws = make_workspace(tmp_path)
    result = CliRunner().invoke(app, ["rewind", "-w", str(ws), "-p", "42"])
    assert result.exit_code != 0
    assert "42" in result.output


# ── iterate ──────────────────────────────────────────────────────────────────


def test_iterate_toma_la_descripcion_como_argumento(tmp_path: Path, monkeypatch) -> None:
    ws = make_workspace(tmp_path)
    visto: dict = {}

    def _fake_iterate(
        self, description, request_type="enhancement", affected_nodes=None,
        *, resume=False,
    ):
        visto.update(
            description=description, request_type=request_type, nodes=affected_nodes
        )
        return {"done": True, "entry_id": "IT-001", "cycle": 1, "notes": []}

    monkeypatch.setattr(MigrationSession, "iterate", _fake_iterate)
    result = CliRunner().invoke(
        app,
        ["iterate", "corregir el redondeo", "-w", str(ws), "-n", "A", "-n", "B",
         "-t", "bug_fix"],
    )
    assert result.exit_code == 0, result.output
    assert visto == {
        "description": "corregir el redondeo",
        "request_type": "bug_fix",
        "nodes": ["A", "B"],
    }

    # La forma vieja sigue andando (no figura en el help, pero no se rompe).
    visto.clear()
    CliRunner().invoke(
        app, ["iterate", "-w", str(ws), "--describe", "otra", "--nodes", "A,B"]
    )
    assert visto["description"] == "otra"
    assert visto["nodes"] == ["A", "B"]


def test_iterate_sin_descripcion_no_arranca(tmp_path: Path) -> None:
    result = CliRunner().invoke(app, ["iterate", "-w", str(tmp_path)])
    assert result.exit_code == EXIT_USAGE
    assert "iterate" in result.output


def test_version() -> None:
    result = CliRunner().invoke(app, ["--version"])
    assert result.exit_code == 0
    assert "sas-migrator" in result.output


# ── Reintento tras una respuesta inválida ────────────────────────────────────
#
# Una tarjeta rechazada vuelve entera. Si el cliente la re-pregunta entera, un
# typo en la pregunta 1 obliga a retipear las demás — y en `B2-scope:flows` esa
# primera es una lista de 16 opciones con ids de EG adentro.

OPCIONES = ["Flujo A (3 nodos) · PFD-1", "Flujo B (9 nodos) · PFD-2"]


def _tarjeta(**extra) -> dict:
    card = {
        "card_id": "B2-scope:flows",
        "title": "Alcance de la migración",
        "allow_free_text": True,
        "validation_error": None,
        "invalid_question_id": "",
        "questions": [
            {"id": "Q-B2-1L", "text": "¿Cuáles en este lote?", "question_type": "multi_choice",
             "options": OPCIONES, "recommended_default": "todos"},
            {"id": "Q-B2-2", "text": "¿Excluimos los huérfanos?", "question_type": "approval",
             "options": ["Excluirlos", "Mantenerlos"], "recommended_default": "Excluirlos"},
            {"id": "Q-B2-3", "text": "¿Algún nodo sin uso?", "question_type": "free_text",
             "options": [], "recommended_default": "no"},
        ],
    }
    card.update(extra)
    return card


def _respondedor(monkeypatch, guion: dict[str, str]) -> list[str]:
    """Contesta según el id que la CLI pone en el prompt; registra el orden."""
    preguntadas: list[str] = []

    def _prompt(text, *args, **kwargs):
        qid = text.strip().split()[0]
        preguntadas.append(qid)
        return guion.get(qid, "")

    monkeypatch.setattr("sas_migrator.cli.main.typer.prompt", _prompt)
    return preguntadas


def test_reintento_conserva_lo_ya_valido_y_re_pregunta_solo_la_culpable(monkeypatch) -> None:
    from sas_migrator.cli.main import _prompt_card

    previo = {
        "card_id": "B2-scope:flows",
        "answers": [
            {"question_id": "Q-B2-1L", "value": "solo 2"},
            {"question_id": "Q-B2-2", "value": "Excluirlos"},
            {"question_id": "Q-B2-3", "value": "no"},
        ],
        "free_text": "el flujo B lo corre otro equipo",
    }
    card = _tarjeta(
        validation_error="Q-B2-1L: 'solo 2' no es una opción válida",
        invalid_question_id="Q-B2-1L",
    )
    preguntadas = _respondedor(monkeypatch, {"Q-B2-1L": "2"})

    payload = _prompt_card(card, previous=previo)

    assert preguntadas == ["Q-B2-1L"], "las otras dos ya eran válidas: no se re-preguntan"
    valores = {a["question_id"]: a["value"] for a in payload["answers"]}
    assert valores == {
        "Q-B2-1L": OPCIONES[1], "Q-B2-2": "Excluirlos", "Q-B2-3": "no",
    }
    # La contrapropuesta viajaba con el intento rechazado; perderla sería
    # perder lo único que el usuario escribió con sus palabras.
    assert "otro equipo" in payload["free_text"]


def test_reintento_sin_culpable_identificado_re_pregunta_todo(monkeypatch) -> None:
    """Requeridas faltantes o texto libre no admitido son errores de la
    tarjeta: no hay UNA respuesta que corregir y conservar ocultaría el
    problema."""
    from sas_migrator.cli.main import _prompt_card

    previo = {
        "card_id": "B2-scope:flows",
        "answers": [{"question_id": "Q-B2-1L", "value": "todos"}],
        "free_text": "",
    }
    card = _tarjeta(validation_error="faltan respuestas requeridas: Q-B2-2")
    preguntadas = _respondedor(monkeypatch, {})

    _prompt_card(card, previous=previo)
    assert preguntadas == ["Q-B2-1L", "Q-B2-2", "Q-B2-3"]


def test_multi_choice_acepta_varios_numeros(monkeypatch) -> None:
    """La lista viene numerada; sin esto los números solo servían para UNA y
    elegir 3 de 16 flujos obligaba a tipear las etiquetas con su id de EG."""
    from sas_migrator.cli.render import parse_answer

    q = _tarjeta()["questions"][0]
    assert parse_answer(q, "2") == OPCIONES[1]
    assert parse_answer(q, "1; 2") == "; ".join(OPCIONES)
    assert parse_answer(q, " 2 ;1 ") == f"{OPCIONES[1]}; {OPCIONES[0]}"
    assert parse_answer(q, "todos") == "todos"
    assert parse_answer(q, "") == "todos"  # Enter = recomendado
    # Todo o nada: una parte que no resuelve no puede producir una selección
    # parcial que el usuario no escribió — el validador dirá cuál sobra.
    assert parse_answer(q, "1; solo 2") == "1; solo 2"


def test_retencion_no_cruza_tarjetas() -> None:
    from sas_migrator.cli.render import retained_answers

    card = _tarjeta(invalid_question_id="Q-B2-1L")
    otra = {"card_id": "B1-initial", "answers": [{"question_id": "Q-B2-2", "value": "x"}]}
    assert retained_answers(card, otra) == []
    # Y una culpable que no está en la tarjeta no puede dejar el reintento sin
    # preguntas: sería re-enviar el mismo payload rechazado para siempre.
    huerfana = _tarjeta(invalid_question_id="Q-999")
    previo = {"card_id": "B2-scope:flows",
              "answers": [{"question_id": "Q-B2-2", "value": "Excluirlos"}]}
    assert retained_answers(huerfana, previo) == []
