"""B4: los valores de las macro vars que el .egp hereda del entorno.

La tarjeta preguntaba si el usuario quería "aclarar" alguna ambigüedad y las
dos opciones hacían lo mismo: ningún `apply` leía la respuesta y la tanda de
tarjetas que prometía la segunda no existía. Lo único que resuelve un `&Year`
es su VALOR, y estos tests fijan que ese valor llegue —desde la respuesta hasta
la celda `parameters`— y que lo que no se declaró se cuente de a uno.
"""

from __future__ import annotations

import json
from pathlib import Path

import yaml

from sas_migrator.core import macro_params, planning
from sas_migrator.core.interview import apply, post_analysis
from sas_migrator.core.models.interview import Answer, CardAnswers
from sas_migrator.core.utils.fsio import load_json
from sas_migrator.core.utils.node_io import dump_node

_CODES = {
    "N1": "WHERE ANIO=&Year AND TRIM=&Trim;",
    "N2": "WHERE ANIO=&Year;",
    # Una credencial no se pide acá (va a os.environ) y una `%LET` propia
    # tampoco (su valor ya está en el .egp).
    "N3": '%LET Cnf=3; SERVERPASS="&DB_PASSWORD"; WHERE C=&Cnf AND A="&Analista";',
}


def _state(tmp_path: Path, codes: dict[str, str] | None = None) -> Path:
    state = tmp_path / "state"
    (state / "nodes").mkdir(parents=True)
    for nid, code in (codes or _CODES).items():
        dump_node(state / "nodes" / f"{nid}.json", {"id": nid, "code": code})
    return state


# ── La lista de pendientes ──────────────────────────────────────────────────

def test_pendientes_salen_del_codigo_sin_credenciales_ni_let_propios(tmp_path: Path) -> None:
    state = _state(tmp_path)
    assert macro_params.pending_macro_vars(state) == [("Year", 2), ("Analista", 1), ("Trim", 1)]


def test_una_sola_grafia_por_variable(tmp_path: Path) -> None:
    """En SAS `&Year` y `&YEAR` son la misma: declarar una alcanza (el
    ensamblador busca sin distinguir mayúsculas), así que pedir las dos sería
    pedir dos veces lo mismo."""
    state = _state(tmp_path, {"N1": "&Year", "N2": "&YEAR"})
    assert macro_params.pending_macro_vars(state) == [("Year", 2)]


def test_lo_declarado_deja_de_ser_pendiente(tmp_path: Path) -> None:
    state = _state(tmp_path)
    (state / "macro_params.yaml").write_text(
        yaml.safe_dump({"macro_params": {"year": 2024}}), encoding="utf-8"
    )
    assert [v for v, _ in macro_params.pending_macro_vars(state)] == ["Analista", "Trim"]


def test_la_entrevista_le_gana_al_config(tmp_path: Path) -> None:
    """Es lo último que dijo el usuario."""
    state = _state(tmp_path)
    (state / "macro_params.yaml").write_text(
        yaml.safe_dump({"macro_params": {"Year": 2026}}), encoding="utf-8"
    )
    valores = macro_params.declared_values(state, {"Year": 2024, "Trim": 4})
    assert valores == {"Year": 2026, "Trim": 4}


def test_una_credencial_declarada_por_error_no_viaja(tmp_path: Path) -> None:
    """Los dos archivos se commitean: el destino de una credencial es os.environ."""
    state = _state(tmp_path)
    assert macro_params.declared_values(state, {"DB_PASSWORD": "hunter2"}) == {}


# ── La tarjeta ──────────────────────────────────────────────────────────────

def test_la_tarjeta_pide_valores_y_no_ofrece_opciones_decorativas(tmp_path: Path) -> None:
    card = post_analysis.build_macro_params_card(_state(tmp_path))
    assert card is not None
    (q,) = card.questions
    assert q.options == [], "la respuesta es el valor, no una opción de lista"
    assert q.required is False, "resolverlas no es tarea del usuario"
    assert q.recommended_default == post_analysis.MACRO_PARAMS_SKIP
    assert "Year=2024" in q.text, "el formato se muestra, no se adivina"


def test_el_aviso_de_texto_libre_no_habla_de_numeros(tmp_path: Path) -> None:
    """«elegí por número» nombra una lista que esta tarjeta no tiene."""
    from sas_migrator.cli.render import FREE_TEXT_ONLY_HINT, render_card

    card = post_analysis.build_macro_params_card(_state(tmp_path))
    texto = render_card(json.loads(card.model_dump_json()))
    assert FREE_TEXT_ONLY_HINT.strip() in texto
    assert "por número" not in texto


def test_la_tarjeta_nombra_todas_las_pendientes(tmp_path: Path) -> None:
    """Un «y 24 más» sin nombres deja aprobando a ciegas justo lo que no se ve."""
    codes = {f"N{i:02d}": f"&Var{i:02d}" for i in range(14)}
    card = post_analysis.build_macro_params_card(_state(tmp_path, codes))
    evidencia = " ".join(card.questions[0].evidence)
    for i in range(14):
        assert f"Var{i:02d}" in evidencia
    assert "y 4 más" in evidencia
    assert "(14)" in card.title


def test_sin_pendientes_no_hay_tarjeta(tmp_path: Path) -> None:
    """UX lean: declarado todo, no hay nada que preguntar."""
    state = _state(tmp_path)
    (state / "macro_params.yaml").write_text(
        yaml.safe_dump({"macro_params": {"Year": 1, "Trim": 1, "Analista": "x"}}),
        encoding="utf-8",
    )
    assert post_analysis.build_macro_params_card(state) is None


def test_la_tarjeta_respeta_el_lote(tmp_path: Path) -> None:
    """Preguntar por los parámetros de un flujo que esta corrida no traduce es
    cobrarle al usuario tiempo por trabajo que no va a pasar."""
    card = post_analysis.build_macro_params_card(_state(tmp_path), scope={"N2"})
    assert [line for line in card.questions[0].evidence if "&" in line] == [
        "&Year — sin valor, en 1 nodo(s)"
    ]


# ── El parseo ───────────────────────────────────────────────────────────────

def test_parse_macro_values_tipa_los_valores() -> None:
    """Todo como string haría que `df[df.Year == '2024']` filtre a cero contra
    una columna numérica, y el notebook corre igual."""
    assert apply.parse_macro_values("Year=2024, Trim=4") == {"Year": 2024, "Trim": 4}
    assert apply.parse_macro_values("Tasa=1.5") == {"Tasa": 1.5}
    assert apply.parse_macro_values("Analista=Juan Pérez") == {"Analista": "Juan Pérez"}
    # Un cero a la izquierda es un literal de dos dígitos: convertirlo a int le
    # cambia el significado.
    assert apply.parse_macro_values("Mes=01") == {"Mes": "01"}
    assert apply.parse_macro_values("nada que ver") == {}


def test_parse_macro_values_acepta_los_tres_separadores() -> None:
    assert apply.parse_macro_values("A=1; B=2\nC=3") == {"A": 1, "B": 2, "C": 3}


# ── Lo que se escribe ───────────────────────────────────────────────────────

def _answers(state: Path, texto: str, scope=None) -> apply.Collected:
    card = post_analysis.build_macro_params_card(state, scope)
    return [(card, CardAnswers(
        card_id=card.card_id,
        answers=[Answer(question_id=card.questions[0].id, value=texto)],
    ))]


def test_los_valores_dictados_se_escriben(tmp_path: Path) -> None:
    state = _state(tmp_path)
    apply._write_macro_params(state, _answers(state, "Year=2024, Trim=4"))
    doc = yaml.safe_load((state / "macro_params.yaml").read_text(encoding="utf-8"))
    assert doc == {"macro_params": {"Trim": 4, "Year": 2024}}


def test_un_enter_no_escribe_el_archivo(tmp_path: Path) -> None:
    """Un archivo vacío diría "no hay nada que declarar" donde hubo un Enter."""
    state = _state(tmp_path)
    apply._write_macro_params(state, _answers(state, post_analysis.MACRO_PARAMS_SKIP))
    assert not (state / "macro_params.yaml").exists()


def test_el_lote_siguiente_no_borra_lo_dictado_antes(tmp_path: Path) -> None:
    """El lote 2 solo pregunta por SUS macro vars: reescribir de cero dejaría a
    los notebooks del lote 1 pidiendo un valor que el usuario ya dio."""
    state = _state(tmp_path)
    apply._write_macro_params(state, _answers(state, "Year=2024"))
    apply._write_macro_params(state, _answers(state, "Trim=4", scope={"N1"}))
    assert macro_params.interview_values(state) == {"Year": 2024, "Trim": 4}


def test_una_credencial_dictada_no_se_guarda(tmp_path: Path) -> None:
    state = _state(tmp_path)
    apply._write_macro_params(state, _answers(state, "Year=2024, DB_PASSWORD=hunter2"))
    assert macro_params.interview_values(state) == {"Year": 2024}


def test_el_texto_libre_tambien_cuenta(tmp_path: Path) -> None:
    """Quien escribe los pares junto a una nota los deja en el texto libre;
    perderlos ahí sería el silencio que esta tarjeta tenía antes."""
    state = _state(tmp_path)
    card = post_analysis.build_macro_params_card(state)
    collected = [(card, CardAnswers(card_id=card.card_id, free_text="Year=2024"))]
    apply._write_macro_params(state, collected)
    assert macro_params.interview_values(state) == {"Year": 2024}


# ── El loop de la entrevista ────────────────────────────────────────────────

def test_un_nombre_que_el_egp_no_usa_vuelve(tmp_path: Path, monkeypatch) -> None:
    """Guardar `Yaer=2024` sería declarar un valor que ningún notebook va a
    leer: el usuario cree haber contestado y el parámetro sigue en None."""
    from sas_migrator.graph import interviews

    state = _state(tmp_path)
    presented: list = []
    replies = iter(["Yaer=2024", "Year=2024"])

    def fake_ask(card):
        presented.append(card)
        return CardAnswers(
            card_id=card.card_id,
            answers=[Answer(question_id=card.questions[0].id, value=next(replies))],
        )

    monkeypatch.setattr(interviews, "ask", fake_ask)
    collected: interviews.Collected = []
    interviews._ask_macro_params(state, collected)

    assert "Yaer" in presented[1].validation_error
    assert presented[1].invalid_question_id == "Q-B4-1P"
    apply._write_macro_params(state, collected)
    assert macro_params.interview_values(state) == {"Year": 2024}


def test_se_puede_pisar_un_valor_que_ya_venia_del_config(tmp_path: Path, monkeypatch) -> None:
    """Es lo último que dijo el usuario: rechazarlo con «no es una macro var de
    este .egp» sería mentirle sobre una variable que sí existe."""
    from sas_migrator.graph import interviews

    state = _state(tmp_path)
    (tmp_path / "project_config.yaml").write_text(
        "run:\n  macro_params:\n    Year: 2024\n", encoding="utf-8"
    )
    monkeypatch.setattr(interviews, "ask", lambda card: CardAnswers(
        card_id=card.card_id,
        answers=[Answer(question_id=card.questions[0].id, value="Year=2026")],
    ))
    collected: interviews.Collected = []
    interviews._ask_macro_params(state, collected)

    apply._write_macro_params(state, collected)
    assert macro_params.declared_values(state)["Year"] == 2026


# ── Lo que sale del otro lado ───────────────────────────────────────────────

def _plan_state(tmp_path: Path) -> Path:
    state = _state(tmp_path)
    (state / "migration_state.json").write_text(
        json.dumps({"project_name": "demo", "egp_file": "demo.egp",
                    "output_strategy": "notebook-flow"}),
        encoding="utf-8",
    )
    (state / "flow_summary.json").write_text(
        json.dumps({"flows": [{
            "pfd_id": "PFD-1", "pfd_label": "Flujo", "migratable_candidate": True,
            "node_count": 3, "node_ids": list(_CODES), "notebook_slug": "flujo",
        }]}),
        encoding="utf-8",
    )
    (state / "nodes_index.json").write_text(
        json.dumps({"nodes": [
            {"id": nid, "label": nid, "node_type": "PROC_SQL", "topo_order": i,
             "placement": "pandas"}
            for i, nid in enumerate(_CODES)
        ]}),
        encoding="utf-8",
    )
    return state


def test_el_plan_transporta_lo_dictado_en_la_entrevista(tmp_path: Path) -> None:
    state = _plan_state(tmp_path)
    (state / "macro_params.yaml").write_text(
        yaml.safe_dump({"macro_params": {"Year": 2024}}), encoding="utf-8"
    )
    planning.sync(state)
    plan = load_json(state / "translation_plan.json")
    assert plan["macro_param_values"] == {"Year": 2024}


def test_el_plan_trae_un_supuesto_por_variable_sin_valor(tmp_path: Path) -> None:
    """El plan prometía "supuestos visibles" y no traía ninguno, mientras cada
    una de estas es un `= None` distinto que aborta el notebook."""
    state = _plan_state(tmp_path)
    (state / "macro_params.yaml").write_text(
        yaml.safe_dump({"macro_params": {"Year": 2024}}), encoding="utf-8"
    )
    planning.sync(state)
    supuestos = load_json(state / "translation_plan.json")["assumptions"]
    sin_valor = [a for a in supuestos if "sin valor declarado" in a]
    assert len(sin_valor) == 2
    assert any(a.startswith("&Analista") for a in sin_valor)
    assert not any("&Year" in a for a in supuestos), "&Year tiene valor"


def test_el_plan_no_cuenta_dos_veces_la_misma_variable(tmp_path: Path) -> None:
    """El .egp escribía `&MES` y `&Mes`: el ensamblador busca el valor sin
    distinguir mayúsculas, así que es UN supuesto — dos darían un número que no
    cuadra con el que anuncia el cierre."""
    state = _plan_state(tmp_path)
    dump_node(state / "nodes" / "N1.json", {"id": "N1", "code": "&MES y &Mes"})
    planning.sync(state)
    supuestos = load_json(state / "translation_plan.json")["assumptions"]
    assert len([a for a in supuestos if a.lower().startswith("&mes")]) == 1


def test_el_cierre_cuenta_un_supuesto_por_variable(tmp_path: Path) -> None:
    """Decía "1 supuesto visible" donde había 34 variables sin resolver."""
    state = _plan_state(tmp_path)
    counts = apply.summarize_counts(state, _answers(state, "Year=2024"))
    assert counts["assumptions"] == 2, "quedan Analista y Trim"


def test_el_doctor_no_reclama_lo_que_la_entrevista_ya_dicto(tmp_path: Path) -> None:
    from sas_migrator.service.preflight import OK, WARN, check_config

    state = _state(tmp_path)
    (tmp_path / "project_config.yaml").write_text(
        "run:\n  macro_params:\n    Analista: Juan\n    Trim: 4\n", encoding="utf-8"
    )
    macro = next(c for c in check_config(tmp_path) if c.name == "run.macro_params")
    assert macro.status == WARN and "Year" in macro.detail

    (state / "macro_params.yaml").write_text(
        yaml.safe_dump({"macro_params": {"Year": 2024}}), encoding="utf-8"
    )
    macro = next(c for c in check_config(tmp_path) if c.name == "run.macro_params")
    assert macro.status == OK, "reclamar un valor que ya dio es ruido"
    assert "Year=2024" in macro.detail
