"""B4b paso 3 — mapeo libref → base: el rename se escribe, no se elige.

Los nombres nuevos salen del texto libre (`parse_renames`), así que toda la
superficie de esta tarjeta es "lo escrito llega, o el usuario se entera". Cada
test cubre una forma de contestar que antes cambiaba nada en silencio o dejaba
al usuario sin manera de obedecer al aviso.
"""

from __future__ import annotations

import json
from pathlib import Path

import yaml

from sas_migrator.core.interview import apply, post_analysis
from sas_migrator.core.models.interview import Answer, CardAnswers
from sas_migrator.graph import interviews

_EVIDENCIA = {
    "librefs": [
        {
            "libref": "GOBGENER",
            "source": "libname_statement",
            "engine_hint": "ODBC",
            "table_count": 43,
            "tables": [{"table": "TABLA", "access": "read", "node_ids": ["CT-1"]}],
        },
        {
            "libref": "ENTIDAD",
            "source": "libname_statement",
            "engine_hint": "ODBC",
            "table_count": 1,
            "tables": [{"table": "TABLA", "access": "read", "node_ids": ["CT-1"]}],
        },
    ],
    "unverified_prefixes": [],
    "connect_to_statements": [],
}


def _state(tmp_path: Path) -> Path:
    state = tmp_path / "state"
    state.mkdir(parents=True, exist_ok=True)
    (state / "db_evidence.json").write_text(
        json.dumps(_EVIDENCIA, ensure_ascii=False), encoding="utf-8"
    )
    (state / "nodes_index.json").write_text(
        json.dumps({"nodes": []}, ensure_ascii=False), encoding="utf-8"
    )
    return state


def _respuesta(state: Path, opcion: str, free_text: str = "") -> apply.Collected:
    card = post_analysis.build_db_mapping_card(state)
    answers = [Answer(question_id="Q-B4b-5", value=opcion)] if opcion else []
    return [(card, CardAnswers(card_id=card.card_id, answers=answers, free_text=free_text))]


def _bases(state: Path) -> dict[str, str]:
    data = yaml.safe_load((state / "db_connections.yaml").read_text(encoding="utf-8"))
    return {c["alias"]: c["database"] for c in data["connections"]}


# ── La tarjeta ──────────────────────────────────────────────────────────────

def test_la_tarjeta_declara_que_el_texto_libre_decide(tmp_path: Path) -> None:
    """Sin `free_text_answers` el CLI promete «el texto libre queda como nota»
    —falso acá— y no abre el prompt donde el rename se escribe: elegir
    «Renombrar alguna base» quedaba sin ninguna forma válida de contestar."""
    card = post_analysis.build_db_mapping_card(_state(tmp_path))

    assert card.free_text_answers is True
    assert "LIB -> NUEVA" in card.questions[0].text, "el formato se muestra, no se adivina"
    assert "todas -> NUEVA" in card.questions[0].text


def test_las_librerias_de_la_tarjeta_son_las_que_valida_la_entrevista(tmp_path: Path) -> None:
    state = _state(tmp_path)
    assert post_analysis.db_mapping_librefs(state) == ["ENTIDAD", "GOBGENER"]


# ── El parseo ───────────────────────────────────────────────────────────────

def test_todas_manda_cada_libreria_a_la_misma_base() -> None:
    """El caso real: el destino es UNA base. Sin comodín había que enumerar un
    par por librería —43 en la corrida que lo destapó— para decirlo."""
    renames = apply.parse_renames("todas -> PYDCNIGOB", ["GOBGENER", "ENTIDAD"])
    assert renames == {"GOBGENER": "PYDCNIGOB", "ENTIDAD": "PYDCNIGOB"}
    assert apply.parse_renames("* → PYDCNIGOB", ["GG"]) == {"GG": "PYDCNIGOB"}


def test_un_par_explicito_le_gana_al_comodin() -> None:
    """Quien nombra una librería declara la excepción a la regla que escribió,
    esté antes o después del comodín."""
    librefs = ["GOBGENER", "ENTIDAD"]
    esperado = {"GOBGENER": "PYDCNIGOB", "ENTIDAD": "OTRA"}
    assert apply.parse_renames("todas -> PYDCNIGOB, ENTIDAD -> OTRA", librefs) == esperado
    assert apply.parse_renames("ENTIDAD -> OTRA, todas -> PYDCNIGOB", librefs) == esperado


def test_sin_comodin_el_parseo_es_el_de_siempre() -> None:
    assert apply.parse_renames("GG -> NUEVA") == {"GG": "NUEVA"}
    assert apply.parse_renames("no hay ningún rename acá") == {}


# ── La lectura de una frase sin flecha ──────────────────────────────────────

_LIBREFS = ["GOBGENER", "ENTIDAD"]


def test_una_frase_con_una_sola_lectura_se_entiende() -> None:
    """Con el comodín de un lado y UN nombre suelto del otro, la dirección del
    rename no está en duda: exigir la flecha es pedir puntuación."""
    todas = {"GOBGENER": "PYDCNIGOB", "ENTIDAD": "PYDCNIGOB"}
    assert apply.parse_renames("Renombrar todas por PYDCNIGOB", _LIBREFS) == todas
    assert apply.parse_renames("Cambiar todas por PYDCNIGOB", _LIBREFS) == todas
    assert apply.parse_renames("quiero que todas se llamen PYDCNIGOB", _LIBREFS) == todas
    assert apply.parse_renames("GOBGENER a PYDCNIGOB", _LIBREFS) == {
        "GOBGENER": "PYDCNIGOB"
    }


def test_lo_que_tiene_dos_lecturas_no_se_adivina() -> None:
    """Elegir una de dos lecturas se escribe en `db_connections.yaml` y aparece
    recién en la fase 6. Sin lectura única, vuelve la pregunta."""
    assert apply.parse_renames("quizás PYDCNIGOB o BASEX", _LIBREFS) == {}
    assert apply.parse_renames("GOBGENER y ENTIDAD", _LIBREFS) == {}, "no hay nombre nuevo"
    assert apply.parse_renames("todas", _LIBREFS) == {}
    assert apply.parse_renames("dale, lo que propongas", _LIBREFS) == {}


def test_las_tildes_no_convierten_una_palabra_en_nombre_de_base() -> None:
    """«única» y «unica» son la misma palabra de frase; sin normalizar, la
    acentuada pasaría por nombre de base y volvería ambigua una frase clara."""
    assert apply.parse_renames("todas a la única base PYDCNIGOB", _LIBREFS) == {
        "GOBGENER": "PYDCNIGOB",
        "ENTIDAD": "PYDCNIGOB",
    }


def test_una_flecha_escrita_apaga_la_inferencia() -> None:
    """Quien puso la flecha ya dijo exactamente lo que quería."""
    assert apply.parse_renames("GOBGENER -> PYDCNIGOB y nada más", _LIBREFS) == {
        "GOBGENER": "PYDCNIGOB"
    }


def test_la_flecha_no_agarra_la_palabra_de_al_lado() -> None:
    """«todas -> la base PYDCNIGOB» renombraba las 44 bases a LA: el regex
    matcheaba `todas -> la` y nadie miraba si «la» podía ser un nombre."""
    assert apply.parse_renames("todas -> la base PYDCNIGOB", _LIBREFS) == {
        "GOBGENER": "PYDCNIGOB",
        "ENTIDAD": "PYDCNIGOB",
    }


def test_sin_librerias_conocidas_no_se_infiere_nada() -> None:
    """La inferencia se apoya en saber qué palabra ES una librería; sin esa
    lista, cualquier token parecería un nombre de base."""
    assert apply.parse_renames("Renombrar todas por PYDCNIGOB") == {}


def test_el_resumen_agrupa_por_destino_y_no_escupe_43_lineas() -> None:
    renames = {f"LIB{i:02d}": "PYDCNIGOB" for i in range(43)}
    (linea,) = post_analysis.rename_summary(renames)
    assert linea.startswith("43 librerías: LIB00, LIB01")
    assert linea.endswith("y 37 más → PYDCNIGOB")
    assert post_analysis.rename_summary({"A": "X", "B": "Y"}) == ["A → X", "B → Y"]


# ── El apply ────────────────────────────────────────────────────────────────

def test_el_rename_llega_a_db_connections(tmp_path: Path) -> None:
    state = _state(tmp_path)
    collected = _respuesta(state, "Renombrar alguna base", "todas -> PYDCNIGOB")

    apply._write_db_connections(state, collected, confirmed=[])

    assert _bases(state) == {"ENTIDAD": "PYDCNIGOB", "GOBGENER": "PYDCNIGOB"}


def test_mantener_los_nombres_le_gana_a_una_flecha_suelta(tmp_path: Path) -> None:
    """`db_connections.yaml` lo escribe el apply también por answers-file, sin
    nadie a quien re-preguntarle: ahí una nota con forma de rename no puede
    pisar la opción que el usuario eligió explícitamente."""
    state = _state(tmp_path)
    collected = _respuesta(
        state, "Mantener todos los nombres", "ojo que GOBGENER -> PYDCNIGOB en 2027"
    )

    apply._write_db_connections(state, collected, confirmed=[])

    assert _bases(state) == {"ENTIDAD": "ENTIDAD", "GOBGENER": "GOBGENER"}


# ── El bucle de la entrevista ───────────────────────────────────────────────

def _conducir(
    state: Path,
    monkeypatch,
    respuestas: list[CardAnswers],
    confirmaciones: tuple[str, ...] = (),
) -> tuple[list, list]:
    """Corre B4b respondiendo lo obvio salvo el paso 3 y su confirmación.

    Devuelve (tarjetas presentadas, `collected`) para poder afirmar sobre las
    dos cosas: lo que el usuario vio y lo que quedó registrado.
    """
    presentadas: list = []
    pendientes = iter(respuestas)
    confirms = iter(confirmaciones)

    def fake_ask(card):
        presentadas.append(card)
        if card.card_id == "B4b:step3":
            return next(pendientes).model_copy(update={"card_id": card.card_id})
        if card.card_id == "B4b:step3:confirm":
            valor = next(confirms, post_analysis.DB_RENAME_CONFIRM_OPTIONS[0])
            return CardAnswers(
                card_id=card.card_id,
                answers=[Answer(question_id="Q-B4b-6", value=valor)],
            )
        return CardAnswers(
            card_id=card.card_id,
            answers=[
                Answer(
                    question_id=card.questions[0].id,
                    value=card.questions[0].recommended_default
                    or card.questions[0].options[0],
                )
            ],
        )

    monkeypatch.setattr(interviews, "ask", fake_ask)
    collected: interviews.Collected = []
    interviews._ask_db_block(state, collected)
    return presentadas, collected


def _de(presentadas: list, card_id: str) -> list:
    return [c for c in presentadas if c.card_id == card_id]


def test_renombrar_sin_rename_vuelve_con_un_formato_tipeable(tmp_path, monkeypatch) -> None:
    """El aviso pedía `LIB → NUEVA` «uno por línea» en un prompt de UNA línea:
    mandaba a escribir algo que la terminal no acepta."""
    state = _state(tmp_path)
    presentadas, _ = _conducir(state, monkeypatch, [
        CardAnswers(card_id="B4b:step3",
                    answers=[Answer(question_id="Q-B4b-5", value="Renombrar alguna base")]),
        CardAnswers(card_id="B4b:step3",
                    answers=[Answer(question_id="Q-B4b-5", value="Renombrar alguna base")],
                    free_text="todas -> PYDCNIGOB"),
    ])

    pasos = _de(presentadas, "B4b:step3")
    aviso = pasos[1].validation_error
    assert aviso and pasos[1].invalid_question_id == "Q-B4b-5"
    assert "uno por línea" not in aviso
    assert "LIB -> NUEVA" in aviso
    assert "GOBGENER" in aviso, "el aviso nombra las librerías que sí existen"
    assert len(pasos) == 2, "con el rename escrito, la tarjeta cierra"


def test_una_frase_sin_flecha_se_entiende_si_tiene_una_sola_lectura(
    tmp_path, monkeypatch
) -> None:
    """«Renombrar todas por PYDCNIGOB» no es ambiguo: la tarjeta conoce sus
    librerías y queda un único nombre suelto. Rechazarlo era pedir puntuación,
    no información."""
    state = _state(tmp_path)
    presentadas, collected = _conducir(state, monkeypatch, [
        CardAnswers(card_id="B4b:step3",
                    answers=[Answer(question_id="Q-B4b-5", value="Renombrar alguna base")],
                    free_text="Renombrar todas por PYDCNIGOB"),
    ])

    assert len(_de(presentadas, "B4b:step3")) == 1, "se entiende a la primera"
    apply._write_db_connections(state, collected, confirmed=[])
    assert _bases(state) == {"ENTIDAD": "PYDCNIGOB", "GOBGENER": "PYDCNIGOB"}


def test_la_confirmacion_muestra_lo_entendido_antes_de_escribirlo(
    tmp_path, monkeypatch
) -> None:
    """El nombre de base viaja al plan y a cada query: una lectura de más
    aparecía recién en la fase 6."""
    state = _state(tmp_path)
    presentadas, _ = _conducir(state, monkeypatch, [
        CardAnswers(card_id="B4b:step3", free_text="Cambiar todas por PYDCNIGOB"),
    ])

    (confirm,) = _de(presentadas, "B4b:step3:confirm")
    assert confirm.questions[0].evidence == ["ENTIDAD, GOBGENER → PYDCNIGOB"]
    assert confirm.questions[0].recommended_default == "Sí, renombrar así", (
        "Enter confirma: el camino fácil nunca exige escribir"
    )


def test_no_confirmar_devuelve_la_tarjeta_con_lo_descartado_a_la_vista(
    tmp_path, monkeypatch
) -> None:
    state = _state(tmp_path)
    presentadas, collected = _conducir(
        state,
        monkeypatch,
        [
            # Una lectura de más: dos palabras sueltas parecen un par.
            CardAnswers(card_id="B4b:step3", free_text="GOBGENER PYDCNIGOB"),
            CardAnswers(card_id="B4b:step3", free_text="todas -> PYDCNIGOB"),
        ],
        confirmaciones=("No, corregir",),
    )

    pasos = _de(presentadas, "B4b:step3")
    assert len(pasos) == 2
    assert "GOBGENER → PYDCNIGOB" in pasos[1].transition
    apply._write_db_connections(state, collected, confirmed=[])
    assert _bases(state) == {"ENTIDAD": "PYDCNIGOB", "GOBGENER": "PYDCNIGOB"}


def test_una_frase_ambigua_sigue_volviendo(tmp_path, monkeypatch) -> None:
    """Dos nombres sueltos no tienen UNA lectura: elegir uno sería adivinar la
    dirección del rename, y eso se escribe en el YAML."""
    state = _state(tmp_path)
    presentadas, _ = _conducir(state, monkeypatch, [
        CardAnswers(card_id="B4b:step3", free_text="quizás PYDCNIGOB o BASEX"),
        CardAnswers(card_id="B4b:step3", free_text="todas -> PYDCNIGOB"),
    ])

    pasos = _de(presentadas, "B4b:step3")
    assert "no encontré" in pasos[1].validation_error.lower()
    assert len(pasos) == 2


def test_una_libreria_que_no_existe_vuelve(tmp_path, monkeypatch) -> None:
    """Un typo en el libref renombraba nada, en silencio."""
    state = _state(tmp_path)
    presentadas, _ = _conducir(state, monkeypatch, [
        CardAnswers(card_id="B4b:step3", free_text="GOBGENR -> PYDCNIGOB"),
        CardAnswers(card_id="B4b:step3", free_text="GOBGENER -> PYDCNIGOB"),
    ])

    pasos = _de(presentadas, "B4b:step3")
    assert "GOBGENR" in pasos[1].validation_error
    assert len(pasos) == 2


def test_mantener_mas_rename_es_una_contradiccion_que_decide_el_usuario(
    tmp_path, monkeypatch
) -> None:
    state = _state(tmp_path)
    presentadas, _ = _conducir(state, monkeypatch, [
        CardAnswers(card_id="B4b:step3",
                    answers=[Answer(question_id="Q-B4b-5", value="Mantener todos los nombres")],
                    free_text="GOBGENER -> PYDCNIGOB"),
        CardAnswers(card_id="B4b:step3",
                    answers=[Answer(question_id="Q-B4b-5", value="Mantener todos los nombres")]),
    ])

    pasos = _de(presentadas, "B4b:step3")
    assert "no puedo hacer las dos cosas" in pasos[1].validation_error
    assert len(pasos) == 2


def test_mantener_los_nombres_cierra_de_una(tmp_path, monkeypatch) -> None:
    """El camino recomendado (Enter) no puede pagar ni una re-pregunta ni una
    confirmación: no hay nada que confirmar si nada cambia."""
    state = _state(tmp_path)
    presentadas, _ = _conducir(state, monkeypatch, [
        CardAnswers(card_id="B4b:step3",
                    answers=[Answer(question_id="Q-B4b-5", value="Mantener todos los nombres")]),
    ])

    assert len(_de(presentadas, "B4b:step3")) == 1
    assert _de(presentadas, "B4b:step3:confirm") == []


# ── La terminal ─────────────────────────────────────────────────────────────

def _card_dict(tmp_path: Path) -> dict:
    return json.loads(post_analysis.build_db_mapping_card(_state(tmp_path)).model_dump_json())


def test_la_terminal_no_promete_que_el_rename_es_solo_una_nota(tmp_path: Path) -> None:
    from sas_migrator.cli.render import FREE_TEXT_HINT, free_text_hint

    assert free_text_hint(_card_dict(tmp_path)) == FREE_TEXT_HINT


def test_elegir_renombrar_abre_el_prompt_donde_se_escribe_el_rename(
    tmp_path, monkeypatch
) -> None:
    """Sin ese prompt, la única forma de contestar era pegar el rename en la
    misma línea que el número — justo lo que el aviso desaconsejaba."""
    from sas_migrator.cli.main import _prompt_card

    guion = {"Q-B4b-5": "2", "texto": "todas -> PYDCNIGOB"}
    preguntados: list[str] = []

    def _prompt(text, *args, **kwargs):
        clave = text.strip().split()[0]
        preguntados.append(clave)
        return guion.get(clave, "")

    monkeypatch.setattr("sas_migrator.cli.main.typer.prompt", _prompt)
    payload = _prompt_card(_card_dict(tmp_path))

    assert preguntados == ["Q-B4b-5", "texto"]
    assert payload["answers"] == [
        {"question_id": "Q-B4b-5", "value": "Renombrar alguna base"}
    ]
    assert payload["free_text"] == "todas -> PYDCNIGOB"
