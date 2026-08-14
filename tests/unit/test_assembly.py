"""Ensamblador determinista: template, cell_index por construcción y
chequeos estáticos que marcan al nodo dudoso en vez de descartarlo."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sas_migrator.core.assembly.notebook import (
    assemble_notebooks,
    check_node_translation,
)
from sas_migrator.core.models.translation import NodeTranslation


def _nt(node_id: str, cells: list[str], **kwargs) -> NodeTranslation:
    return NodeTranslation(node_id=node_id, node_label=f"Nodo {node_id}",
                           cells=cells, **kwargs)


def _plan(*node_ids: str, notebook: str = "output/NB-01_demo.ipynb") -> dict:
    return {
        "targets": [
            {"node_id": nid, "node_label": f"Nodo {nid}", "strategy": "pandas",
             "notebook_path": notebook}
            for nid in node_ids
        ]
    }


def _read_nb(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


# ── Template y cell_index ───────────────────────────────────────────────────

def test_template_anchors_config_and_cell_index(tmp_path: Path) -> None:
    translations = {
        "A": _nt("A", ["x = pd.DataFrame()\n"], imports=["import json"]),
        "B": _nt("B", ["y = np.array([1])\n", "z = y.sum()\n"],
                 imports=["import json", "from pathlib import Path"]),
    }
    mapping, failures = assemble_notebooks(_plan("A", "B"), translations, tmp_path / "output")

    assert failures == []
    nb = _read_nb(tmp_path / "output" / "NB-01_demo.ipynb")
    sources = ["".join(c["source"]) for c in nb["cells"]]

    assert sources[0].startswith("# NB-01_demo")
    # celda de configuración con imports agregados y dedupeados
    assert "# ========= Celda 1: Configuración =========" in sources[1]
    assert sources[1].count("import json") == 1
    assert "from pathlib import Path" in sources[1]
    # anclas del audit (el `## label` abre la celda; debajo va la confianza)
    assert "## Nodo A\n\n*confianza: low*" in sources
    assert "## Nodo B\n\n*confianza: low*" in sources
    # ids fijos por posición (determinismo)
    assert [c["id"] for c in nb["cells"]] == [f"cell-{i:03d}" for i in range(len(nb["cells"]))]

    by_id = {m.node_id: m for m in mapping.mappings}
    # cell_index apunta a la PRIMERA celda code del nodo (calculado, no a mano)
    a = by_id["A"]
    assert nb["cells"][a.cell_index]["cell_type"] == "code"
    assert "# ========= Nodo A =========" in "".join(nb["cells"][a.cell_index]["source"])
    b = by_id["B"]
    assert b.cell_count == 2
    assert nb["cells"][b.cell_index + 1]["cell_type"] == "code"
    assert by_id["A"].notebook_path == "output/NB-01_demo.ipynb"


def test_titulo_identifica_el_process_flow_de_origen(tmp_path: Path) -> None:
    """El nombre NB-NN es posicional; el pfd_id es el ancla estable."""
    plan = _plan("A", "B")
    for t in plan["targets"]:
        t["pfd_id"] = "ProcessFlowContainer-2o1NZYl9FKnoVXKH"
        t["pfd_label"] = "Análisis WTW"
    assemble_notebooks(plan, {"A": _nt("A", ["x = 1\n"]), "B": _nt("B", ["y = 2\n"])},
                       tmp_path / "output")

    titulo = "".join(_read_nb(tmp_path / "output" / "NB-01_demo.ipynb")["cells"][0]["source"])
    assert titulo.startswith("# NB-01_demo")
    # el flujo compartido por los dos nodos aparece UNA vez, con label e id
    assert titulo.count("ProcessFlowContainer-2o1NZYl9FKnoVXKH") == 1
    assert "Análisis WTW" in titulo


def test_titulo_lista_todos_los_flujos_en_estrategia_single(tmp_path: Path) -> None:
    plan = _plan("A", "B", notebook="output/flow.ipynb")
    plan["targets"][0].update(pfd_id="PFD-uno", pfd_label="Cargadores")
    plan["targets"][1].update(pfd_id="PFD-dos", pfd_label="Salidas")
    assemble_notebooks(plan, {"A": _nt("A", ["x = 1\n"]), "B": _nt("B", ["y = 2\n"])},
                       tmp_path / "output")

    titulo = "".join(_read_nb(tmp_path / "output" / "flow.ipynb")["cells"][0]["source"])
    assert "PFD-uno" in titulo and "PFD-dos" in titulo


def test_plan_sin_pfd_id_conserva_el_titulo_pelado(tmp_path: Path) -> None:
    """Planes viejos (o el stub) no tienen el campo: no se inventa un origen."""
    assemble_notebooks(_plan("A"), {"A": _nt("A", ["x = 1\n"])}, tmp_path / "output")
    titulo = "".join(_read_nb(tmp_path / "output" / "NB-01_demo.ipynb")["cells"][0]["source"])
    assert titulo == "# NB-01_demo"


def test_bare_notebook_name_becomes_canonical_output_path(tmp_path: Path) -> None:
    plan = _plan("A", notebook="NB-02_x.ipynb")
    mapping, _ = assemble_notebooks(plan, {"A": _nt("A", ["x = 1\n"])}, tmp_path / "output")
    assert mapping.mappings[0].notebook_path == "output/NB-02_x.ipynb"
    assert (tmp_path / "output" / "NB-02_x.ipynb").exists()


def test_missing_translation_is_skipped_without_failure(tmp_path: Path) -> None:
    mapping, failures = assemble_notebooks(
        _plan("A", "B"), {"A": _nt("A", ["x = 1\n"])}, tmp_path / "output"
    )
    # B sin traducción: needs_human ya registrado aguas arriba; aquí solo se omite
    assert failures == []
    assert [m.node_id for m in mapping.mappings] == ["A"]


# ── Chequeos estáticos ──────────────────────────────────────────────────────

def test_syntax_error_deja_hueco_explicito_no_silencio(tmp_path: Path) -> None:
    """No parsea: es uno de los dos kinds que NO se pueden emitir tal cual.

    Aun así el nodo existe en el notebook — banner, código original en markdown
    y una celda que levanta NotImplementedError. Antes desaparecía sin dejar
    rastro, que es la falla que este comportamiento revierte.
    """
    translations = {"A": _nt("A", ["def broken(:\n"]), "B": _nt("B", ["ok = 1\n"])}
    mapping, failures = assemble_notebooks(_plan("A", "B"), translations, tmp_path / "output")

    assert [f.node_id for f in failures] == ["A"]
    assert failures[0].reason == "syntax_error"
    assert failures[0].emitted is False
    assert [m.node_id for m in mapping.mappings] == ["A", "B"]

    by_id = {m.node_id: m for m in mapping.mappings}
    assert by_id["A"].degraded and by_id["A"].degraded_reason.startswith("syntax_error:")
    assert by_id["B"].degraded is False

    nb = _read_nb(tmp_path / "output" / "NB-01_demo.ipynb")
    sources = ["".join(c["source"]) for c in nb["cells"]]
    banner = next(s for s in sources if s.startswith("## Nodo A"))
    assert "Nodo degradado" in banner and "`syntax_error`" in banner
    assert "def broken(:" in banner, "el código original se conserva, en markdown"
    hueco = "".join(nb["cells"][by_id["A"].cell_index]["source"])
    assert nb["cells"][by_id["A"].cell_index]["cell_type"] == "code"
    assert "raise NotImplementedError(" in hueco
    assert "def broken(:" not in hueco, "el código que no parsea no va a una celda code"


def test_forbidden_patterns() -> None:
    assert check_node_translation(_nt("A", ["df.to_parquet('x')\n"])).reason == "forbidden_pattern"
    assert check_node_translation(_nt("A", ["import duckdb\n"])).reason == "forbidden_pattern"
    con_bind = _nt("A", ['q = "SELECT * FROM T WHERE AÑO = :anio"\n'])
    failure = check_node_translation(con_bind)
    assert failure.reason == "forbidden_pattern" and "bind" in failure.detail


def test_el_valor_interpolado_en_el_sql_es_el_patron_correcto() -> None:
    """La regla se dio vuelta: el valor va en el string, no como `:param`.

    pyodbc ejecuta todo statement con binds vía sp_prepexec y ahí una `#tmp`
    no sobrevive; con una sola forma de armar SQL el notebook queda legible
    (la consulta trae el valor puesto) y no hay dos estilos conviviendo.
    """
    interpolado = _nt("A", [
        'sql = f"SELECT * FROM GOB.dbo.T WHERE AÑO = {int(ANIO)} '
        'AND FUENTE = \'{fuente}\'"\n'
        "with engine.connect() as conn:\n"
        "    res = conn.execute(text(sql))\n"
    ])
    assert check_node_translation(interpolado) is None


def test_fstring_without_sql_is_fine() -> None:
    assert check_node_translation(_nt("A", ['msg = f"filas: {n}"\n'])) is None


def test_unresolvable_import_fails() -> None:
    failure = check_node_translation(
        _nt("A", ["x = 1\n"], imports=["import paquete_inexistente_xyz"])
    )
    assert failure.reason == "unresolvable_import"
    # dentro de una celda además viola el contrato de ubicación
    failure2 = check_node_translation(_nt("A", ["import otro_fantasma_zz\nx = 1\n"]))
    assert failure2.reason == "import_in_cell"


def test_allowlist_no_depende_del_entorno_del_migrador() -> None:
    """El bug real: requests/matplotlib eran válidos por prompt y auditoría,
    pero el chequeo validaba con find_spec contra ESTE entorno y rechazó 7
    nodos. Un import de la allowlist pasa aunque no esté instalado acá."""
    nt = _nt("A", ["x = 1\n"], imports=["import libreria_del_cliente_zz"])
    assert check_node_translation(nt).reason == "unresolvable_import"
    assert check_node_translation(nt, ["libreria_del_cliente_zz"]) is None
    # la stdlib pasa siempre, sin declararla
    assert check_node_translation(_nt("A", ["x = 1\n"], imports=["import json"])) is None
    # los default (contrato de prompts + auditoría) pasan sin config
    assert check_node_translation(
        _nt("A", ["x = 1\n"], imports=["import requests", "import matplotlib"])
    ) is None


def test_requirements_txt_documenta_el_entorno_destino(tmp_path: Path) -> None:
    translations = {
        "A": _nt("A", ["r = requests.get('https://api').status_code\nx = 1\n"],
                 imports=["import requests", "import json"]),
    }
    _, failures = assemble_notebooks(_plan("A"), translations, tmp_path / "output")
    assert not failures
    req = (tmp_path / "output" / "requirements.txt").read_text(encoding="utf-8")
    lines = [l for l in req.splitlines() if l and not l.startswith("#")]
    # terceros usados de verdad (baseline pandas/numpy + requests); json es stdlib
    assert lines == ["numpy", "pandas", "requests"]


def test_empty_translation_fails() -> None:
    assert check_node_translation(_nt("A", ["   \n"])).reason == "empty_translation"


def test_swallowed_exception_y_su_falso_positivo() -> None:
    """El hueco real de producción: except tipado cuyo cuerpo solo imprime."""
    tragado = _nt("A", [
        "try:\n    x = int('a')\nexcept ValueError as e:\n    print(e)\n"
    ])
    assert check_node_translation(tragado).reason == "swallowed_exception"
    solo_pass = _nt("A", [
        "try:\n    x = int('a')\nexcept ValueError:\n    pass\n"
    ])
    assert check_node_translation(solo_pass).reason == "swallowed_exception"
    # falso positivo curado: loguear Y re-lanzar es manejo legítimo
    relanza = _nt("A", [
        "try:\n    x = int('a')\nexcept ValueError as e:\n    print(e)\n    raise\n"
    ])
    assert check_node_translation(relanza) is None
    # asignar un default explícito también es una decisión, no un silencio
    con_manejo = _nt("A", [
        "try:\n    x = int('a')\nexcept ValueError:\n    x = 0\n"
    ])
    assert check_node_translation(con_manejo) is None


def test_drop_table_en_comentario_no_es_drop_table() -> None:
    """3 nodos reales cayeron por comentarios que mencionaban drop table."""
    comentario = _nt("A", [
        "# jamás hacer drop table acá: el reemplazo es DELETE+append\nx = 1\n"
    ])
    assert check_node_translation(comentario) is None
    real = _nt("A", ['sql = "DROP TABLE dbo.resumen"\nx = 1\n'])
    failure = check_node_translation(real)
    assert failure.reason == "forbidden_pattern" and "DROP TABLE" in failure.detail
    # to_parquet comentado tampoco cuenta
    assert check_node_translation(_nt("A", ["# sin to_parquet\nx = 1\n"])) is None


def test_row_by_row_con_escape_auditable() -> None:
    loop = (
        "for _, row in df.iterrows():\n"
        "    conn.execute(stmt, row['id'])\n"
    )
    assert check_node_translation(_nt("A", [loop])).reason == "row_by_row_write"
    # la válvula exige MOTIVO; el marcador queda greppeable para el revisor
    con_escape = _nt("A", [
        "# sas-migrator: permitir-loop-filas — SP legado exige una llamada por fila\n"
        + loop
    ])
    assert check_node_translation(con_escape) is None
    # marcador sin motivo no vale
    sin_motivo = _nt("A", ["# sas-migrator: permitir-loop-filas\n" + loop])
    assert check_node_translation(sin_motivo).reason == "row_by_row_write"


def test_check_all_reporta_todas_las_fallas_en_una_pasada() -> None:
    """Un nodo con 4 problemas se corrige en 1 ronda de retry, no en 4."""
    from sas_migrator.core.assembly.notebook import check_node_translation_all

    nt = _nt("A", [
        "try:\n    x = carga()\nexcept:\n    pass\n",       # bare_except
        'q = f"SELECT * FROM {tabla}"\n',                    # fstring SQL
        "df.to_parquet('x.parquet')\n",                      # forbidden
        "y = (\n",                                           # syntax error
    ])
    reasons = {f.reason for f in check_node_translation_all(nt)}
    assert {"bare_except", "forbidden_pattern", "syntax_error"} <= reasons
    assert len(reasons) >= 3
    # la primera falla sigue siendo el contrato de check_node_translation
    assert check_node_translation(nt).reason in reasons


def test_node_translation_contrato_fuerte() -> None:
    """cells:[] validó DOS veces en producción y produjo nodos vacíos que
    parecían traducidos. Ahora es error de validación (retry inmediato del
    LLM), y la strategy inventada también."""
    import pydantic

    with pytest.raises(pydantic.ValidationError):
        NodeTranslation(node_id="A", cells=[])
    with pytest.raises(pydantic.ValidationError):
        NodeTranslation(node_id="A", cells=["x = 1\n"], strategy="polars")
    # las descriptions viajan en el JSON Schema al modelo: son instrucciones
    schema = NodeTranslation.model_json_schema()
    assert all(
        "description" in prop for prop in schema["properties"].values()
    ), "todos los campos del output_model deben instruir al modelo"


def test_strategy_mismatch_reported(tmp_path: Path) -> None:
    translations = {"A": _nt("A", ["x = 1\n"], strategy="sql_pushdown")}
    _, failures = assemble_notebooks(_plan("A"), translations, tmp_path / "output")
    assert failures and failures[0].reason == "strategy_mismatch"


# ── Scanner de secretos (hardening Etapa 6) ─────────────────────────────────

def test_secret_password_literal_fails() -> None:
    failure = check_node_translation(_nt("A", ["password = 'hunter22'\nx = 1\n"]))
    assert failure.reason == "secret_detected"


def test_secret_api_key_and_token_fail() -> None:
    assert check_node_translation(
        _nt("A", ["KEY = 'sk-ant-abc123XYZ_9'\n"])
    ).reason == "secret_detected"
    assert check_node_translation(
        _nt("A", ["h = {'Authorization': 'Bearer abcdef0123456789TOKEN'}\n"])
    ).reason == "secret_detected"
    assert check_node_translation(
        _nt("A", ["aws = 'AKIAIOSFODNN7EXAMPLE'\n"])
    ).reason == "secret_detected"


def test_secret_env_lookup_is_fine() -> None:
    ok = _nt("A", ["pwd = os.environ.get('DB_PASSWORD')\nx = 1\n"],
             imports=["import os"])
    assert check_node_translation(ok) is None


# ── Rutas absolutas (hardening) ─────────────────────────────────────────────

def test_absolute_paths_fail() -> None:
    for cell in (
        'df = pd.read_csv("C:/datos/ventas.csv")\n',
        'df = pd.read_csv(r"C:\datos\ventas.csv")\n',
        'df.to_excel(r"\\\\srvarchivos\\publico\\salida.xlsx")\n',
        'df = pd.read_sas("/BCCH/GEM_DCNI/Data/t_aj.sas7bdat")\n',
    ):
        failure = check_node_translation(_nt("A", [cell]))
        assert failure is not None and failure.reason == "absolute_path", cell


def test_relative_paths_urls_and_formats_are_fine() -> None:
    ok = _nt("A", [
        'salida = Path("salidas") / "resumen.csv"\n'
        'df.to_csv(salida, index=False)\n'
        'fecha = x.strftime("%d/%m/%Y")\n'
        'api = "https://api.ejemplo.cl/v1/datos"\n',
    ], imports=["from pathlib import Path"])
    assert check_node_translation(ok) is None


def test_drop_table_and_replace_write_fail() -> None:
    assert check_node_translation(
        _nt("A", ["engine.execute('DROP TABLE dbo.X')\n"])
    ).reason == "forbidden_pattern"
    failure = check_node_translation(
        _nt("A", ["df.to_sql('X', engine, if_exists='replace')\n"])
    )
    assert failure.reason == "forbidden_pattern" and "DDL" in failure.detail


def test_la_tabla_que_el_flujo_crea_se_reemplaza_entera() -> None:
    """`CREATE TABLE TABLAS.SIFMI AS` sobre una tabla que el propio flujo arma
    (del Excel, en cada corrida) no es un DELETE + append: no hay tabla que
    vaciar la primera vez, ni DDL que preservar. El plan lo resuelve por orden
    (nadie la leyó antes) y lo declara en `created_tables`."""
    crea = _nt("A", [
        'sifmi.to_sql("SIFMI", engine, schema="dbo", if_exists="replace", index=False)\n'
    ])
    assert check_node_translation(crea, created_tables=["TABLAS.SIFMI"]) is None
    # Server-side: el DROP previo es lo que la hace re-ejecutable.
    server_side = _nt("A", [
        'with engine.begin() as conn:\n'
        '    conn.execute(text("DROP TABLE IF EXISTS TABLAS.dbo.SIFMI"))\n'
        '    conn.execute(text("SELECT * INTO TABLAS.dbo.SIFMI FROM TABLAS.dbo.ORIGEN"))\n'
    ])
    assert check_node_translation(server_side, created_tables=["TABLAS.SIFMI"]) is None

    # Sin la declaración del plan, la regla de siempre: la tabla ya existe.
    sin_declarar = check_node_translation(crea)
    assert sin_declarar.reason == "forbidden_pattern" and "SIFMI" in sin_declarar.detail
    # Y la excepción no se derrama a OTRA tabla del mismo nodo.
    otra = _nt("A", [
        'x.to_sql("BD_CTSI", engine, schema="dbo", if_exists="replace", index=False)\n'
    ])
    assert check_node_translation(otra, created_tables=["TABLAS.SIFMI"]) is not None


def test_replace_write_permitido_solo_en_tabla_temporal() -> None:
    """Una `#tmp` no tiene DDL ni permisos que preservar y muere con la sesión.

    Sin esta excepción el nodo que correlaciona una tabla de BD contra un
    dataset WORK se quedaba sin salida legal: 4b-Clasif Analiticos Predef_mod
    gastó sus 3 intentos contra la regla y cayó a needs_human.
    """
    temp = _nt("A", [
        "work_ds.to_sql('#tmp_work_ds', engine, if_exists='replace', index=False)\n"
    ])
    assert check_node_translation(temp) is None

    # El nombre de la tabla viaja en el detalle: el retry tiene que saber cuál.
    permanente = check_node_translation(
        _nt("A", ["df.to_sql('ENTIDADES', engine, if_exists='replace')\n"])
    )
    assert permanente.reason == "forbidden_pattern" and "ENTIDADES" in permanente.detail

    # `if_exists` posicional (4º arg) no puede esquivar el chequeo.
    posicional = check_node_translation(
        _nt("A", ["df.to_sql('X', engine, 'dbo', 'replace')\n"])
    )
    assert posicional is not None and posicional.reason == "forbidden_pattern"

    # Un nombre no literal no se puede juzgar temporal: sigue prohibido.
    dinamico = check_node_translation(
        _nt("A", ["df.to_sql(tabla, engine, if_exists='replace')\n"])
    )
    assert dinamico is not None and dinamico.reason == "forbidden_pattern"

    # Es AST, no substring: la cadena en un mensaje no es una escritura.
    inocente = _nt("A", ['ayuda = "no uses if_exists=\'replace\' acá"\n'])
    assert check_node_translation(inocente) is None


# ── Estrategia de tablas temporales (decisión B4d:temp-tables) ──────────────

def test_temp_table_con_engine_se_rechaza_bajo_session_sql() -> None:
    """El bug de 7 de 12 temporales de NB-02: `to_sql("#x", engine)` crea la
    #tmp en una conexión del pool y el SQL siguiente corre en OTRA — 'Invalid
    object name'. Con estrategia declarada, el chequeo lo ataja; todo acceso
    a '#' va por work_conn."""
    roto = _nt("A", ["df.to_sql('#tmp_x', engine, if_exists='replace')\n"])
    failure = check_node_translation(roto, temp_table_strategy="session_sql")
    assert failure.reason == "temp_table_wrong_conn"
    assert "work_conn" in failure.detail

    # La lectura con engine de una #tmp tiene el mismo problema.
    lectura = _nt("A", [
        'r = pd.read_sql(text("SELECT * FROM #tmp_x"), engine)\n'
    ])
    failure = check_node_translation(lectura, temp_table_strategy="session_sql")
    assert failure is not None and failure.reason == "temp_table_wrong_conn"

    # Por work_conn pasa — es la forma canónica.
    bien = _nt("A", [
        "df.to_sql('#tmp_x', work_conn, if_exists='replace', index=False)\n"
        'r = pd.read_sql(text("SELECT * FROM #tmp_x"), work_conn)\n'
    ])
    assert check_node_translation(bien, temp_table_strategy="session_sql") is None

    # SQL con engine que no nombra '#' no es asunto de este chequeo.
    normal = _nt("A", ['r = pd.read_sql(text("SELECT * FROM GG.dbo.T"), engine)\n'])
    assert check_node_translation(normal, temp_table_strategy="session_sql") is None

    # Sin decisión (None: callers legados, stubs) el chequeo no corre.
    assert check_node_translation(roto) is None


def test_temporales_prohibidas_bajo_dataframe() -> None:
    """El plan dijo DataFrames: ni `#` ni work_conn tienen lugar en el nodo."""
    con_tmp = _nt("A", ["df.to_sql('#tmp_x', work_conn, index=False)\n"])
    failure = check_node_translation(con_tmp, temp_table_strategy="dataframe")
    assert failure.reason == "temp_table_forbidden"

    con_sql = _nt("A", ['r = pd.read_sql(text("SELECT * FROM #tmp_x"), engine)\n'])
    failure = check_node_translation(con_sql, temp_table_strategy="dataframe")
    assert failure is not None and failure.reason == "temp_table_forbidden"

    limpio = _nt("A", [
        'ejec = pd.read_sql(text("SELECT * FROM GG.dbo.EJECUCION"), engine)\n'
    ])
    assert check_node_translation(limpio, temp_table_strategy="dataframe") is None


def test_la_lectura_parametrizada_va_por_execute_no_por_params_de_read_sql() -> None:
    """Un solo camino para el SQL parametrizado. `pd.read_sql(..., params=...)`
    reintroduce los binds y además toma OTRA conexión del pool: la lectura sale
    de la sesión del SQL de alrededor — el mismo agujero por el que una `#tmp`
    creada con `engine` no sobrevive."""
    directo = _nt("A", [
        'af32 = pd.read_sql(text(sql_af32), engine, params={"sector": 6, "fuente": "CI"})\n'
    ])
    failure = check_node_translation(directo)
    assert failure.reason == "sql_paramstyle"
    # El detalle nombra los parámetros y la forma exacta que se espera.
    assert "sector" in failure.detail and "fuente" in failure.detail
    assert "conn.execute(text(sql)" in failure.detail

    # `read_sql_query` es el mismo caso con otro nombre.
    query = _nt("A", ['df = pd.read_sql_query(text(q), work_conn, params=p)\n'])
    failure = check_node_translation(query)
    assert failure is not None and failure.reason == "sql_paramstyle"

    # La forma canónica pasa: valor interpolado + execute de una conexión.
    bien = _nt("A", [
        'sql_af32 = f"SELECT * FROM T WHERE SECTOR = {int(sector)}"\n'
        "with engine.connect() as conn:\n"
        "    res = conn.execute(text(sql_af32))\n"
        "    af32 = pd.DataFrame(res.fetchall(), columns=list(res.keys()))\n"
    ])
    assert check_node_translation(bien) is None

    # Y la lectura SIN parámetros sigue siendo directa.
    sin_params = _nt("A", [
        'ejec = pd.read_sql(text("SELECT * FROM GG.dbo.EJECUCION"), engine)\n'
    ])
    assert check_node_translation(sin_params) is None


def test_leer_de_disco_una_ruta_que_el_usuario_declaro_tabla_se_rechaza() -> None:
    """B4e: si el plan dice que ese `.sas7bdat` YA ES una tabla, la ingesta con
    pandas deja de ser una traducción posible — el archivo no existe en el
    workspace y el notebook fallaría con FileNotFoundError."""
    tablas = [{"path": "/sasdata/pre/BD_CTSI_CIERRE.sas7bdat",
               "table": "TABLAS.BD_CTSI_CIERRE"}]

    llamada = _nt("A", [
        'df, meta = pyreadstat.read_sas7bdat(Path("data") / "pre" / "x.sas7bdat")\n'
    ])
    failure = check_node_translation(llamada, dataset_file_tables=tablas)
    assert failure.reason == "dataset_file_is_table"
    # El detalle nombra la tabla destino: el reintento tiene qué escribir.
    assert "TABLAS.BD_CTSI_CIERRE" in failure.detail

    # La ruta armada sin la llamada de lectura cuenta igual: el nodo depende
    # de un archivo que en este proyecto no existe.
    solo_ruta = _nt("A", [
        'ruta = Path("data") / "pre" / "BD_CTSI_CIERRE.sas7bdat"\n'
    ])
    failure = check_node_translation(solo_ruta, dataset_file_tables=tablas)
    assert failure is not None and failure.reason == "dataset_file_is_table"

    # La forma correcta bajo la decisión: la tabla, no el archivo.
    bien = _nt("A", [
        'df = pd.read_sql(text("SELECT * FROM TABLAS.BD_CTSI_CIERRE"), engine)\n'
    ])
    assert check_node_translation(bien, dataset_file_tables=tablas) is None

    # Sin decisión (estrategia archivo, o nodo que no cita ninguno) leer de
    # disco es legítimo y sigue siendo la traducción esperada.
    assert check_node_translation(llamada) is None
    assert check_node_translation(llamada, dataset_file_tables=[]) is None


def test_drop_table_permitido_solo_en_temporal() -> None:
    """`DROP TABLE IF EXISTS #x` antes del SELECT INTO hace re-ejecutable la
    celda; sobre una tabla de negocio sigue destruyendo DDL."""
    idempotente = _nt("A", [
        "work_conn.execute(text('DROP TABLE IF EXISTS #tmp_x'))\n"
    ])
    assert check_node_translation(
        idempotente, temp_table_strategy="session_sql"
    ) is None
    directo = _nt("A", ["work_conn.execute(text('DROP TABLE #tmp_x'))\n"])
    assert check_node_translation(directo, temp_table_strategy="session_sql") is None

    permanente = _nt("A", ["conn.execute(text('DROP TABLE GG.dbo.ENTIDADES'))\n"])
    failure = check_node_translation(permanente)
    assert failure.reason == "forbidden_pattern" and "DROP TABLE" in failure.detail

    # El backtracking no esquiva el lookahead: IF EXISTS sobre tabla real
    # sigue prohibido.
    con_if = _nt("A", ["conn.execute(text('DROP TABLE IF EXISTS GG.dbo.T'))\n"])
    failure = check_node_translation(con_if)
    assert failure is not None and failure.reason == "forbidden_pattern"


def test_drop_interpolado_en_loop_de_temporales_es_valido() -> None:
    """El `drop table a, b, c` de PROC SQL se traduce natural como loop sobre
    literales `#`; la regex no ve el `#` dentro de la variable y 3 intentos de
    un nodo real (5a-Check Analiticos Var_mod) murieron por eso."""
    loop = _nt("A", [
        'for t in ["#cruce_var", "#cruce_var_max", "#analit_var_clas"]:\n'
        '    work_conn.execute(text(f"DROP TABLE IF EXISTS {t}"))\n'
    ])
    assert check_node_translation(loop, temp_table_strategy="session_sql") is None

    # Un nivel de indirección: la lista vive en una variable de la misma celda.
    indirecto = _nt("A", [
        'tmps = ["#a", "#b"]\n'
        'for t in tmps:\n'
        '    work_conn.execute(text(f"DROP TABLE IF EXISTS {t}"))\n'
    ])
    assert check_node_translation(indirecto, temp_table_strategy="session_sql") is None


def test_drop_interpolado_sin_prueba_de_temporal_sigue_prohibido() -> None:
    """La excepción del loop no puede volverse el túnel para dropear tablas
    reales detrás de una variable."""
    permanente = _nt("A", [
        'for t in ["dbo.ENTIDADES"]:\n'
        '    conn.execute(text(f"DROP TABLE IF EXISTS {t}"))\n'
    ])
    failure = check_node_translation(permanente)
    assert failure is not None and failure.reason == "forbidden_pattern"

    mezclada = _nt("A", [
        'for t in ["#tmp_ok", "dbo.REAL"]:\n'
        '    conn.execute(text(f"DROP TABLE IF EXISTS {t}"))\n'
    ])
    failure = check_node_translation(mezclada)
    assert failure is not None and failure.reason == "forbidden_pattern"

    variable_libre = _nt("A", [
        'conn.execute(text(f"DROP TABLE IF EXISTS {tabla}"))\n'
    ])
    failure = check_node_translation(variable_libre)
    assert failure is not None and failure.reason == "forbidden_pattern"

    # `{t}` sin la `f`: las llaves viajarían literales a la base.
    sin_f = _nt("A", ['conn.execute(text("DROP TABLE IF EXISTS {t}"))\n'])
    failure = check_node_translation(sin_f)
    assert failure is not None and failure.reason == "forbidden_pattern"


def test_lista_de_columnas_interpolada_es_nombre_no_valor() -> None:
    """`SELECT {cols} INTO #x`: la única traducción del KEEP/DROP de SAS con
    columnas conocidas recién en runtime. Prohibirla dejaba la regla
    insatisfacible (mismo nodo real que el loop de DROPs)."""
    join_directo = _nt("A", [
        "q = f\"SELECT {', '.join(cols)} INTO #x FROM #y\"\n"
        "work_conn.execute(text(q))\n"
    ])
    assert check_node_translation(join_directo, temp_table_strategy="session_sql") is None

    via_variable = _nt("A", [
        'cols_sql = ", ".join(c for c in cols if c != "C_ENTIDAD")\n'
        'work_conn.execute(text(f"SELECT {cols_sql} INTO #x FROM #y"))\n'
    ])
    assert check_node_translation(via_variable, temp_table_strategy="session_sql") is None

    # Lista CONSTANTE de identificadores reusada en cada rama de un UNION ALL.
    constante = _nt("A", [
        'cols_check = "C_PARTIDA, C_CAPITULO, C_PROGRAMA"\n'
        "work_conn.execute(text(f\"SELECT {cols_check}, 'X' AS OBS INTO #t "
        "FROM #a UNION ALL SELECT {cols_check}, 'X' AS OBS FROM #b\"))\n"
    ])
    assert check_node_translation(constante, temp_table_strategy="session_sql") is None


def test_append_server_side_de_temporales_no_es_valor_interpolado() -> None:
    """El APPEND del PROC APPEND de SAS: `INSERT INTO destino (cols) SELECT
    cols FROM #tmp`, en un loop sobre las N temporales.

    Regresión de Síntesis_M_CR18: 157 de las 169 violaciones del lote 1 —
    y 8 nodos a needs_human con la traducción correcta escrita tres veces —
    salieron de esta única forma. Dos causas, las dos acá: la lista de
    columnas definida en OTRA celda, y el nombre de la temporal que aporta
    el loop.
    """
    # Con `[AÑO]` a propósito: el SAS de origen trae columnas acentuadas y en
    # T-SQL van entre corchetes sí o sí. Una sola así tiraba la lista entera
    # a "valor".
    cols = '"MONEDA, [AÑO], TRIM, t1.SECTOR, t1.[C_CAGENTE], DATO"'
    loop = _nt("A", [
        f"cols_bd = {cols}\n"
        'for tmp in ["#af62_352_321", "#af62_352_41"]:\n'
        '    work_conn.execute(text(\n'
        '        f"INSERT INTO TABLAS.dbo.BD_CTSI ({cols_bd}) '
        'SELECT {cols_bd} FROM {tmp}"))\n'
    ])
    assert check_node_translation(loop, temp_table_strategy="session_sql") is None

    # La lista se define una vez y se reusa en las celdas siguientes: el
    # notebook comparte namespace y el chequeo también debe verla.
    entre_celdas = _nt("A", [
        f"cols_bd = {cols}\n",
        'work_conn.execute(text(\n'
        '    f"INSERT INTO TABLAS.dbo.BD_CTSI ({cols_bd}) '
        'SELECT {cols_bd} FROM #af62_41_321"))\n',
    ])
    assert check_node_translation(entre_celdas, temp_table_strategy="session_sql") is None


def test_append_server_side_con_desempaquetado_y_alias() -> None:
    """Las dos variantes que quedaban afuera, las dos del mismo nodo real
    (S2_11_CNF): el loop que reparte temporal y lista de columnas en tuplas, y
    el ALIAS de una lista ya conocida. El intento que cubría el 94% del nodo se
    descartó por esto, con la traducción correcta escrita."""
    cols = '"MONEDA, [AÑO], TRIM, SECTOR, DATO"'
    cols_ag = '"MONEDA, [AÑO], TRIM, SECTOR, C_CAGENTE, DATO"'

    desempaquetado = _nt("A", [
        f"cols_bd = {cols}\n"
        f"cols_bd_ag = {cols_ag}\n"
        'for tmp_src, c in [("#aj_d9_snf", cols_bd), ("#aj_af71_cf", cols_bd_ag)]:\n'
        '    work_conn.execute(text(\n'
        '        f"INSERT INTO TABLAS.dbo.BD_CTSI ({c}) '
        'SELECT {c} FROM {tmp_src}"))\n'
    ])
    assert check_node_translation(
        desempaquetado, temp_table_strategy="session_sql"
    ) is None

    # El segundo elemento de la tupla es una etiqueta para el log, no una lista.
    con_etiqueta = _nt("A", [
        'for tmp_name, label in [("#rm_dif", "rm_dif"), ("#rm_b2", "rm_b2")]:\n'
        '    res = work_conn.execute(text(\n'
        '        f"INSERT INTO TABLAS.dbo.BD_CTSI SELECT * FROM {tmp_name}"))\n'
        '    _log(label, res.rowcount)\n'
    ])
    assert check_node_translation(
        con_etiqueta, temp_table_strategy="session_sql"
    ) is None

    alias = _nt("A", [
        f"cols_bd = {cols}\n",
        "cols_aj = cols_bd\n"
        'work_conn.execute(text(\n'
        '    f"INSERT INTO TABLAS.dbo.BD_CTSI ({cols_aj}) '
        'SELECT {cols_aj} FROM TABLAS.dbo.AJ_TCORR"))\n',
    ])
    assert check_node_translation(alias, temp_table_strategy="session_sql") is None


def test_el_valor_interpolado_es_el_patron_dentro_y_fuera_de_la_temporal() -> None:
    """El literal controlado (`{int(Year)}` / `'{Analista}'`) es EL patrón en
    todo el SQL. En la creación de una #tmp además es obligatorio: con un bind,
    sp_prepexec la mata — corregido a mano por el revisor en NB-02 de
    Proc_Salidas_Gob_REV."""
    creacion = _nt("A", [
        'work_conn.execute(text("DROP TABLE IF EXISTS #ejec_cgr"))\n'
        '# año interpolado como entero (no :param) para que la #tmp sobreviva\n'
        'sql_ejec_cgr = f"""\n'
        "SELECT *\n"
        "INTO #ejec_cgr\n"
        "FROM GOB.dbo.EJECUCION\n"
        "WHERE AÑO = {int(Year)}\n"
        '"""\n'
        "work_conn.execute(text(sql_ejec_cgr))\n"
    ])
    assert check_node_translation(creacion, temp_table_strategy="session_sql") is None

    literal_string = _nt("A", [
        "work_conn.execute(text(\"DROP TABLE IF EXISTS #clas\"))\n"
        "work_conn.execute(text(f\"SELECT *, '{Analista}' AS ANALISTA "
        "INTO #clas FROM #faltante\"))\n"
    ])
    assert check_node_translation(literal_string, temp_table_strategy="session_sql") is None

    # Y contra una tabla permanente, igual: el valor va en el string.
    fuera = _nt("A", [
        'q = f"SELECT * FROM GOB.dbo.T WHERE anio = {int(Year)}"\n'
        "df = pd.read_sql(text(q), engine)\n"
    ])
    assert check_node_translation(fuera) is None


def test_un_bind_en_cualquier_sql_es_fallo() -> None:
    """El espejo de la regla: un bind `:param` en la creación de la #tmp
    "funciona" y la celda siguiente muere con Invalid object name — y fuera de
    la #tmp es el segundo estilo de parámetros que el proyecto no quiere."""
    con_bind = _nt("A", [
        'sql_ejec = """\n'
        "SELECT * INTO #ejec FROM GOB.dbo.EJECUCION WHERE AÑO = :year\n"
        '"""\n'
        'work_conn.execute(text(sql_ejec), {"year": Year})\n'
    ])
    failure = check_node_translation(con_bind, temp_table_strategy="session_sql")
    assert failure is not None and failure.reason == "forbidden_pattern"
    assert "sp_prepexec" in failure.detail

    # Sobre una #tmp ya creada tampoco: el bind no tiene dónde ser correcto.
    sobre_existente = _nt("A", [
        'work_conn.execute(text("DELETE FROM #clas WHERE ANALITICO = :sd"), {"sd": "SIN DENOMINACION"})\n'
    ])
    failure = check_node_translation(sobre_existente, temp_table_strategy="session_sql")
    assert failure is not None and failure.reason == "forbidden_pattern"

    # Y un `:` que NO es un bind (hora, URL, texto de un literal) no confunde.
    sin_bind = _nt("A", [
        'q = "SELECT * FROM T WHERE hora = \'12:30\' AND nota = \'Total: 3\'"\n'
        "df = pd.read_sql(text(q), engine)\n"
    ])
    assert check_node_translation(sin_bind) is None


def test_helpers_sas_se_inyectan_solo_si_un_nodo_los_usa(tmp_path: Path) -> None:
    """SOUNDEX/SPEDIS de SAS no existen en pandas: el helper lo define la
    celda de configuración y el chequeo de nombres lo reconoce — antes el
    traductor 'asumía una celda utility previa' y el nodo caía degradado
    por undefined_name (OPC 1a-Check Name Partida)."""
    con_helper = {
        "A": _nt("A", [
            'df = pd.DataFrame({"N": ["Paul", "Pual"]})\n'
            'df["snd"] = df["N"].apply(_soundex)\n'
        ]),
    }
    mapping, failures = assemble_notebooks(_plan("A"), con_helper, tmp_path / "h1")
    assert failures == []
    nb = _read_nb(tmp_path / "h1" / "NB-01_demo.ipynb")
    config = "".join(nb["cells"][1]["source"])
    assert "def _soundex" in config
    assert "def _spedis" not in config  # solo lo que se usa

    sin_helper = {"A": _nt("A", ["x = 1\n"])}
    _, failures = assemble_notebooks(_plan("A"), sin_helper, tmp_path / "h2")
    assert failures == []
    nb = _read_nb(tmp_path / "h2" / "NB-01_demo.ipynb")
    assert "_soundex" not in "".join(nb["cells"][1]["source"])


def test_bootstrap_emite_work_conn_solo_cuando_corresponde(tmp_path: Path) -> None:
    """La conexión de sesión aparece si la estrategia lo permite Y algún nodo
    la usa; nunca en notebooks que no tocan temporales, y jamás bajo
    dataframe (ahí el uso es un nodo degradado, no una celda de bootstrap)."""
    imports = ["from sqlalchemy import text"]
    con_sesion = {
        "A": _nt("A", [
            "work_conn.execute(text('DROP TABLE IF EXISTS #t'))\n"
            "work_conn.execute(text('SELECT x INTO #t FROM GG.dbo.ORIGEN'))\n"
        ], imports=imports),
    }
    plan = _plan("A")
    plan["temp_table_strategy"] = "session_sql"
    plan["targets"][0]["temp_table_strategy"] = "session_sql"
    mapping, failures = assemble_notebooks(plan, con_sesion, tmp_path / "s1")
    assert failures == []
    nb = _read_nb(tmp_path / "s1" / "NB-01_demo.ipynb")
    config = "".join(nb["cells"][1]["source"])
    assert 'work_conn = engine.connect().execution_options(isolation_level="AUTOCOMMIT")' in config
    assert "engine = sqlalchemy.create_engine" in config  # la sesión arrastra el engine

    # Nodo sin temporales: cero costo — ni work_conn ni conexión viva.
    sin_sesion = {"A": _nt("A", ["x = pd.DataFrame()\n"])}
    plan2 = _plan("A")
    plan2["temp_table_strategy"] = "session_sql"
    mapping, failures = assemble_notebooks(plan2, sin_sesion, tmp_path / "s2")
    assert failures == []
    nb = _read_nb(tmp_path / "s2" / "NB-01_demo.ipynb")
    assert "work_conn" not in "".join(nb["cells"][1]["source"])

    # Bajo dataframe el uso de work_conn degrada al nodo y el bootstrap no
    # define la conexión (definirla taparía la contradicción con el plan).
    plan3 = _plan("A")
    plan3["temp_table_strategy"] = "dataframe"
    plan3["targets"][0]["temp_table_strategy"] = "dataframe"
    mapping, failures = assemble_notebooks(plan3, con_sesion, tmp_path / "s3")
    assert [f.reason for f in failures] == ["temp_table_forbidden"]
    nb = _read_nb(tmp_path / "s3" / "NB-01_demo.ipynb")
    assert "work_conn =" not in "".join(nb["cells"][1]["source"])


# ── Tablas que el traductor inventa ─────────────────────────────────────────

_CATALOGO = {"GOBGENER": {"ENTIDADES", "EJECUCION"}}


def test_tabla_inventada_bajo_un_alias_declarado_se_rechaza() -> None:
    """`COMPARA_PROGRAMA` es un dataset WORK, no una tabla de GOBGENER.

    Regresión de OPC 3b y de 4a: ambos emitieron SQL contra tablas que no
    existen, pasaron todos los chequeos y habrían fallado recién contra la
    base con "invalid object name".
    """
    inventada = _nt("A", [
        'q = text("SELECT 1 FROM GOBGENER.dbo.COMPARA_PROGRAMA cp")\n'
    ])
    failure = check_node_translation(inventada, known_tables=_CATALOGO)
    assert failure.reason == "unknown_table"
    assert "GOBGENER.dbo.COMPARA_PROGRAMA" in failure.detail

    sin_schema = check_node_translation(
        _nt("A", ['q = "DELETE FROM GOBGENER.ANALIT_FIJO_CLAS"\n']), known_tables=_CATALOGO
    )
    assert sin_schema is not None and sin_schema.reason == "unknown_table"


def test_tabla_del_catalogo_y_casos_que_el_chequeo_deja_pasar() -> None:
    real = _nt("A", ['q = text("SELECT * FROM GOBGENER.dbo.ENTIDADES")\n'])
    assert check_node_translation(real, known_tables=_CATALOGO) is None

    # Sin catálogo el chequeo no corre (stub mode, proyectos sin BD declarada).
    assert check_node_translation(
        _nt("A", ['q = "SELECT 1 FROM GOBGENER.dbo.LO_QUE_SEA"\n'])
    ) is None

    # Alias no declarado: no se sabe nada de él, el chequeo se calla.
    assert check_node_translation(
        _nt("A", ['q = "SELECT 1 FROM OTRALIB.dbo.X"\n']), known_tables=_CATALOGO
    ) is None

    # Nombre armado con una macro var: no es validable de antemano. Dos
    # formas — el sufijo pegado al literal, y la macro var como componente
    # entero, donde el regex se repliega al match de dos partes y reportaba
    # el ESQUEMA como tabla inventada ('GOBGENER.dbo').
    assert check_node_translation(
        _nt("A", ['q = f"SELECT * FROM GOBGENER.dbo.BD_R{ANIO}"\n']),
        known_tables=_CATALOGO,
    ) is None
    assert check_node_translation(
        _nt("A", ['q = f"SELECT * FROM GOBGENER.dbo.{tabla}"\n']),
        known_tables=_CATALOGO,
    ) is None

    # Código Python con puntos no es una referencia a tabla.
    assert check_node_translation(
        _nt("A", ["x = df.groupby('a').sum()\n"]), known_tables=_CATALOGO
    ) is None


# ── Celda de parámetros: macro vars del SAS que el .egp no define ───────────

def test_macro_vars_suben_a_celda_parameters_con_valor_del_proyecto() -> None:
    from sas_migrator.core.assembly.notebook import _parameters_cell

    cell = _parameters_cell(
        [{"macro_params": ["ANIO", "TRIM"]}, {"macro_params": ["TRIM"]}],
        {"ANIO": 2024, "TRIM": 4},
    )
    assert cell.metadata["tags"] == ["parameters"], "papermill inyecta por esta tag"
    assert "ANIO = 2024" in cell.source and "TRIM = 4" in cell.source
    # Todo declarado ⇒ nada que reclamar en runtime.
    assert "raise ValueError" not in cell.source


def test_macro_var_sin_valor_falla_al_ejecutar_diciendo_cual() -> None:
    """Un proceso trimestral sin trimestre no tiene default razonable."""
    from sas_migrator.core.assembly.notebook import _parameters_cell

    cell = _parameters_cell([{"macro_params": ["ANIO", "TRIM"]}], {"ANIO": 2024})
    assert "TRIM = None" in cell.source
    assert "raise ValueError" in cell.source
    ns: dict = {}
    with pytest.raises(ValueError, match="TRIM"):
        exec(cell.source, ns)  # noqa: S102 - se valida el código emitido


def test_un_nodo_que_se_reasigna_un_parametro_no_pasa_el_chequeo() -> None:
    """`Year = 2024` en el código tapa la celda `parameters`: el notebook queda
    clavado en 2024 diga lo que diga run.macro_params, y corre perfecto — nadie
    se entera. Pasó con tres nodos de una migración real."""
    from sas_migrator.core.assembly.notebook import check_node_translation_all

    nt = NodeTranslation(
        node_id="N1", node_label="n", strategy="pandas",
        cells=["Year = 2024  # parámetro\ndf = leer(Year)\n"],
    )
    fallas = check_node_translation_all(nt, macro_params=["Year"])
    assert [f.reason for f in fallas] == ["shadows_parameter"]
    assert "Year" in fallas[0].detail

    # Usarlo sin asignarlo es justamente lo que se espera.
    ok = NodeTranslation(
        node_id="N1", node_label="n", strategy="pandas", cells=["df = leer(Year)\n"],
    )
    assert check_node_translation_all(ok, macro_params=["Year"]) == []


def test_una_variable_local_con_el_nombre_de_un_parametro_no_tapa_nada() -> None:
    """El chequeo mira el nivel superior de la celda: dentro de un `def` el
    nombre es local y no le pisa el valor a nadie. Un falso positivo acá manda
    a needs_human un nodo que estaba bien, que es el error caro."""
    from sas_migrator.core.assembly.notebook import check_node_translation_all

    nt = NodeTranslation(
        node_id="N1", node_label="n", strategy="pandas",
        cells=["def calcular(df):\n    Year = df['a'].max()\n    return Year\n"],
    )
    assert check_node_translation_all(nt, macro_params=["Year"]) == []


def test_sin_macro_params_el_chequeo_de_parametros_no_corre() -> None:
    """Un nodo sin parámetros declarados en el plan puede llamar `Year` a lo
    que quiera: no hay celda `parameters` que tapar."""
    from sas_migrator.core.assembly.notebook import check_node_translation_all

    nt = NodeTranslation(
        node_id="N1", node_label="n", strategy="pandas", cells=["Year = 2024\n"],
    )
    assert check_node_translation_all(nt) == []


def test_placeholder_posicional_en_sql_no_pasa_el_chequeo() -> None:
    """`text()` con `?` parsea, pasa los chequeos del driver y revienta recién
    contra la base. El proyecto tiene UN estilo de parámetros: binds `:nombre`."""
    from sas_migrator.core.assembly.notebook import check_node_translation_all

    nt = _nt("N1", [
        'sql = "SELECT a FROM t WHERE periodo = ?"\n'
        "df = pd.read_sql(text(sql), engine, params=(periodo,))\n"
    ], imports=["from sqlalchemy import text"])
    assert "sql_paramstyle" in [f.reason for f in check_node_translation_all(nt)]


def test_exec_driver_sql_no_pasa_el_chequeo() -> None:
    """exec_driver_sql fuerza el paramstyle posicional del driver: es la puerta
    por la que el estilo `?` volvía a entrar aunque las reglas dijeran text()."""
    from sas_migrator.core.assembly.notebook import check_node_translation_all

    nt = _nt("N1", [
        "with engine.begin() as conn:\n"
        "    conn.exec_driver_sql('DELETE FROM t')\n"
    ])
    assert [f.reason for f in check_node_translation_all(nt)] == ["sql_paramstyle"]


def test_el_estilo_canonico_pasa_y_un_signo_en_un_literal_no_confunde() -> None:
    """El estilo canónico pasa limpio, y un `?` dentro de un literal SQL
    (`'¿stock?'`) no es un placeholder — falso positivo acá = nodo bueno
    mandado a needs_human, que es el error caro."""
    from sas_migrator.core.assembly.notebook import check_node_translation_all

    ok = _nt("N1", [
        'sql = f"SELECT a FROM t WHERE periodo = {int(periodo)} '
        "AND tipo = '¿stock?'\"\n"
        "with engine.connect() as conn:\n"
        "    res = conn.execute(text(sql))\n"
        "    df = pd.DataFrame(res.fetchall(), columns=list(res.keys()))\n"
    ], imports=["from sqlalchemy import text"])
    assert check_node_translation_all(ok) == []


def test_una_macro_var_declarada_vale_para_todas_sus_grafias() -> None:
    """En SAS `&Year` y `&YEAR` son la misma variable. En Python son dos
    nombres y el código traducido usa la grafía que traía el SAS, así que las
    dos se definen — pero declarar una alcanza. Con búsqueda exacta, el
    proyecto que escribía las dos formas dejaba `YEAR = None` y el notebook
    abortaba pidiendo un parámetro que el usuario ya había declarado."""
    from sas_migrator.core.assembly.notebook import _parameters_cell

    cell = _parameters_cell(
        [{"macro_params": ["Year"]}, {"macro_params": ["YEAR"]}], {"Year": 2024}
    )
    assert "Year = 2024" in cell.source and "YEAR = 2024" in cell.source
    assert "raise ValueError" not in cell.source


def test_flujo_sin_macro_vars_no_lleva_celda_de_parametros() -> None:
    from sas_migrator.core.assembly.notebook import _parameters_cell

    assert _parameters_cell([{"macro_params": []}, {}]) is None


def test_credenciales_nunca_llegan_a_los_parametros_del_notebook() -> None:
    """El notebook se commitea: &user/&password van a os.environ, no acá."""
    from sas_migrator.core.planning import is_credential_macro

    for secreto in ("user", "password", "&PWD", "api_key", "auth_token", "MiSecret"):
        assert is_credential_macro(secreto), secreto
    for normal in ("ANIO", "TRIM", "Sector", "Entrada", "C_WTW"):
        assert not is_credential_macro(normal), normal


# ── Relleno que aparenta funcionar ──────────────────────────────────────────
#
# Todo lo de acá compila y corre. El chequeo no busca código roto: busca código
# que entrega números equivocados sin lanzar nada.

def test_placeholder_comment_fails() -> None:
    f = check_node_translation(_nt("A", [
        "# placeholder; se cargaría con pd.read_sas(...)\n"
        "ratio = pd.DataFrame({'x': []})\n"
    ]))
    assert f is not None and f.reason == "placeholder_stub"
    assert "NotImplementedError" in f.detail


def test_placeholder_word_inside_a_string_is_not_a_comment() -> None:
    """Tokenizamos: un '#' dentro de un literal no es un comentario."""
    assert check_node_translation(_nt("A", [
        "col = '#placeholder'\n"
        "df = pd.DataFrame({'c': [col]})\n"
    ])) is None


def test_empty_frame_under_a_guard_fails() -> None:
    """El patrón que produce cifras faltantes sin una sola excepción."""
    f = check_node_translation(_nt("A", [
        "ratio = pd.DataFrame()\n",
        "if len(ratio) > 0:\n    total = ratio['x'].sum()\n",
    ]))
    assert f is not None and f.reason == "empty_frame_guard"
    assert "ratio" in f.detail


def test_empty_frame_accumulator_is_fine() -> None:
    """Si se reasigna, el guard sí puede entrar: no es este bug."""
    assert check_node_translation(_nt("A", [
        "acumulado = pd.DataFrame()\n"
        "for parte in [1, 2]:\n"
        "    acumulado = pd.concat([acumulado, pd.DataFrame({'x': [parte]})])\n",
        "if len(acumulado) > 0:\n    total = acumulado['x'].sum()\n",
    ])) is None


def test_empty_frame_without_a_guard_is_fine() -> None:
    assert check_node_translation(_nt("A", ["vacio = pd.DataFrame()\n"])) is None


def test_bare_except_fails() -> None:
    f = check_node_translation(_nt("A", [
        "try:\n    dcv = pd.read_parquet('inputs/dcv.parquet')\nexcept:\n    dcv = None\n"
    ]))
    assert f is not None and f.reason == "bare_except"


def test_typed_except_is_fine() -> None:
    assert check_node_translation(_nt("A", [
        "try:\n    dcv = pd.read_parquet('inputs/dcv.parquet')\n"
        "except FileNotFoundError:\n    raise\n"
    ])) is None


def test_self_assignment_fails() -> None:
    f = check_node_translation(_nt("A", ["t_sector = t_sector\n"]))
    assert f is not None and f.reason == "self_assignment"
    assert "t_sector" in f.detail


def test_strip_self_assignments_cura_el_tic_de_nivel_modulo() -> None:
    from sas_migrator.core.assembly.notebook import strip_self_assignments

    nt = _nt("A", ["ANIO = ANIO\nventas = 1\n"])
    fixed = strip_self_assignments(nt)
    assert "ANIO = ANIO" not in fixed.cells[0]
    assert "ventas = 1" in fixed.cells[0]
    assert any("autofix" in w and "ANIO = ANIO" in w for w in fixed.warnings)
    assert check_node_translation(fixed) is None


def test_strip_self_assignments_no_toca_bloques_anidados() -> None:
    """Dentro de un if/for, borrar la única sentencia dejaría un cuerpo vacío
    (SyntaxError): ahí no se toca y el chequeo sigue rechazando."""
    from sas_migrator.core.assembly.notebook import strip_self_assignments

    nt = _nt("A", ["if True:\n    t_sector = t_sector\n"])
    fixed = strip_self_assignments(nt)
    assert fixed is nt
    f = check_node_translation(fixed)
    assert f is not None and f.reason == "self_assignment"


def test_chequear_codigo_generado_no_ensucia_la_consola() -> None:
    """Una celda con una regex en string no-raw ('D\\.') hacía que Python
    emitiera un SyntaxWarning por CADA pasada de parseo (chequeo, símbolos,
    ensamblado, auditoría). El usuario no puede corregir eso a mitad de
    corrida y ahogaba el progreso por nodo."""
    import warnings

    cell = (
        "ventas = pd.DataFrame({'c': ['D.1']})\n"
        "malos = ventas['c'].str.contains('D\\.', na=False)\n"
    )
    with warnings.catch_warnings(record=True) as capturadas:
        warnings.simplefilter("always")
        assert check_node_translation(_nt("A", [cell])) is None

    assert [w for w in capturadas if issubclass(w.category, SyntaxWarning)] == []


def test_error_de_sintaxis_real_sigue_reportandose() -> None:
    """Silenciar el ruido no puede tapar lo accionable: un SyntaxError de
    verdad se sigue rechazando (y el nodo se re-traduce)."""
    f = check_node_translation(_nt("A", ["ventas = (1 + \n"]))
    assert f is not None and f.reason == "syntax_error"


def test_strip_self_assignments_sin_tic_devuelve_el_mismo_objeto() -> None:
    from sas_migrator.core.assembly.notebook import strip_self_assignments

    nt = _nt("A", ["ventas = 1\n"])
    assert strip_self_assignments(nt) is nt


def test_import_en_celda_se_sube_a_imports() -> None:
    """El caso de Síntesis_M_CR18: un `from pathlib import Path` en la celda 193
    descartaba el intento que cubría el 98% del nodo, y el reintento volvía con
    el 24%. Mover la línea cumple la misma regla sin gastar un intento."""
    from sas_migrator.core.assembly.notebook import hoist_cell_imports

    nt = _nt("A", ["from pathlib import Path\nruta = Path('entradas')\n"])
    fixed = hoist_cell_imports(nt)
    assert "import" not in fixed.cells[0]
    assert "ruta = Path('entradas')" in fixed.cells[0]
    assert "from pathlib import Path" in fixed.imports
    assert any("autofix" in w and "pathlib" in w for w in fixed.warnings)
    assert check_node_translation(fixed) is None


def test_import_ya_declarado_no_se_duplica() -> None:
    from sas_migrator.core.assembly.notebook import hoist_cell_imports

    nt = _nt("A", ["import pandas as pd\nventas = pd.DataFrame()\n"])
    nt = nt.model_copy(update={"imports": ["import pandas as pd"]})
    fixed = hoist_cell_imports(nt)
    assert fixed.imports == ["import pandas as pd"]
    assert check_node_translation(fixed) is None


def test_import_que_comparte_linea_con_codigo_no_se_mueve() -> None:
    """Borrar la línea se llevaría el `ventas = 1`: ahí no se toca y el chequeo
    sigue rechazando."""
    from sas_migrator.core.assembly.notebook import hoist_cell_imports

    nt = _nt("A", ["import os; ventas = 1\n"])
    fixed = hoist_cell_imports(nt)
    assert fixed is nt
    f = check_node_translation(fixed)
    assert f is not None and f.reason == "import_in_cell"


def test_import_no_permitido_sube_y_lo_rechaza_la_allowlist() -> None:
    """Subir la línea no la aprueba: el módulo sigue pasando por la allowlist,
    que es el chequeo con el motivo accionable."""
    from sas_migrator.core.assembly.notebook import hoist_cell_imports

    nt = _nt("A", ["import polars\nventas = polars.DataFrame()\n"])
    fixed = hoist_cell_imports(nt)
    assert "import polars" in fixed.imports
    f = check_node_translation(fixed)
    assert f is not None and f.reason == "unresolvable_import"


def test_hoist_sin_imports_en_celdas_devuelve_el_mismo_objeto() -> None:
    from sas_migrator.core.assembly.notebook import hoist_cell_imports

    nt = _nt("A", ["ventas = 1\n"])
    assert hoist_cell_imports(nt) is nt


# ── Rutas absolutas → relativas ────────────────────────────────────────────

def test_ruta_absoluta_se_reescribe_conservando_la_carpeta_contenedora() -> None:
    """El caso de S1_b en Síntesis_M_CR18: el nodo agotó sus 3 intentos
    rebotando entre `absolute_path` y `incomplete_translation`, y la
    reescritura no necesita al modelo."""
    from sas_migrator.core.assembly.notebook import relativize_absolute_paths

    nt = _nt("A", [
        "# PROC IMPORT del SAS\n"
        'base = pd.read_excel(\n'
        '    "/samba/BCCH/GEM_DCNI/02_CNSI/12_SI_FI/mensual/BD_Patrimonio.xlsx",\n'
        '    sheet_name="base_datos",\n'
        ")\n"
    ])
    fixed = relativize_absolute_paths(nt)
    assert (
        'Path("data") / "mensual" / "BD_Patrimonio.xlsx"' in fixed.cells[0]
    )
    assert "/samba/" not in fixed.cells[0]
    assert "# PROC IMPORT del SAS" in fixed.cells[0]  # el comentario sobrevive
    assert 'sheet_name="base_datos"' in fixed.cells[0]
    assert "from pathlib import Path" in fixed.imports
    assert any("autofix" in w and "/samba/" in w for w in fixed.warnings)
    assert check_node_translation(fixed) is None


@pytest.mark.parametrize(
    ("literal", "esperado"),
    [
        (r"C:\datos\INFO_AUX\x.xlsx", 'Path("data") / "INFO_AUX" / "x.xlsx"'),
        (r"\\srv\share\CONTROLES\y.csv", 'Path("data") / "CONTROLES" / "y.csv"'),
        ("/opt/z.csv", 'Path("data") / "opt" / "z.csv"'),
        # Sin carpeta contenedora (la unidad de Windows no lo es).
        (r"C:\z.csv", 'Path("data") / "z.csv"'),
        # La raíz no se duplica si la carpeta contenedora ya se llama igual.
        ("/srv/data/w.csv", 'Path("data") / "w.csv"'),
    ],
)
def test_formas_de_ruta_absoluta(literal: str, esperado: str) -> None:
    from sas_migrator.core.assembly.notebook import relativize_absolute_paths

    fixed = relativize_absolute_paths(_nt("A", [f"ruta = {literal!r}\n"]))
    assert fixed.cells[0].strip() == f"ruta = {esperado}"


def test_ruta_absoluta_en_concatenacion_no_se_toca() -> None:
    """`Path(...) / "x" + nombre` es un TypeError en ejecución: ahí el autofix
    se abstiene y el chequeo manda el nodo al reintento con el motivo."""
    from sas_migrator.core.assembly.notebook import relativize_absolute_paths

    nt = _nt("A", ['ruta = "/samba/dir/base_" + anio + ".xlsx"\n'])
    fixed = relativize_absolute_paths(nt)
    assert fixed is nt
    f = check_node_translation(fixed)
    assert f is not None and f.reason == "absolute_path"


def test_ruta_absoluta_dentro_de_f_string_no_se_toca() -> None:
    """En una f-string el literal es un TROZO del string: sustituirlo por un
    Path produce basura."""
    from sas_migrator.core.assembly.notebook import relativize_absolute_paths

    nt = _nt("A", ['ruta = f"/samba/dir/base_{anio}.xlsx"\n'])
    assert relativize_absolute_paths(nt) is nt


def test_reescritura_respeta_offsets_con_tildes_en_la_misma_linea() -> None:
    """`col_offset` del AST cuenta BYTES utf-8: con acentos antes del literal,
    cortar por caracteres parte el código a la mitad."""
    from sas_migrator.core.assembly.notebook import relativize_absolute_paths

    nt = _nt("A", ['aportación = pd.read_csv("/srv/INFO/ñ.csv")  # año\n'])
    fixed = relativize_absolute_paths(nt)
    assert fixed.cells[0] == (
        'aportación = pd.read_csv(Path("data") / "INFO" / "ñ.csv")  # año\n'
    )
    assert check_node_translation(fixed) is None


def test_varias_rutas_en_la_misma_celda_y_en_la_misma_linea() -> None:
    from sas_migrator.core.assembly.notebook import relativize_absolute_paths

    nt = _nt("A", [
        'a = pd.read_csv("/srv/IN/a.csv")\n'
        'b = merge("/srv/IN/b.csv", "/srv/IN/c.csv")\n'
    ])
    fixed = relativize_absolute_paths(nt)
    assert fixed.cells[0] == (
        'a = pd.read_csv(Path("data") / "IN" / "a.csv")\n'
        'b = merge(Path("data") / "IN" / "b.csv", Path("data") / "IN" / "c.csv")\n'
    )


def test_ruta_absoluta_como_keyword_y_data_root_configurable() -> None:
    from sas_migrator.core.assembly.notebook import relativize_absolute_paths

    nt = _nt("A", ['df.to_csv(path_or_buf="/srv/OUT/r.csv")\n'])
    fixed = relativize_absolute_paths(nt, data_root="entradas")
    assert fixed.cells[0] == (
        'df.to_csv(path_or_buf=Path("entradas") / "OUT" / "r.csv")\n'
    )


def test_url_no_es_ruta_de_disco() -> None:
    from sas_migrator.core.assembly.notebook import relativize_absolute_paths

    nt = _nt("A", ['r = requests.get("https://si3.bcentral.cl/SieteRestWS")\n'])
    assert relativize_absolute_paths(nt) is nt


def test_relativize_sin_rutas_absolutas_devuelve_el_mismo_objeto() -> None:
    from sas_migrator.core.assembly.notebook import relativize_absolute_paths

    nt = _nt("A", ['ventas = pd.read_csv("entradas/v.csv")\n'])
    assert relativize_absolute_paths(nt) is nt


def test_sql_where_1_equals_1_without_predicates_fails() -> None:
    f = check_node_translation(_nt("A", [
        'q = """SELECT * FROM bd_ctsi WHERE 1=1 ORDER BY ANIO"""\n'
    ]))
    assert f is not None and f.reason == "sql_no_op"


def test_sql_where_1_equals_1_with_predicates_is_fine() -> None:
    assert check_node_translation(_nt("A", [
        'q = "SELECT * FROM bd_ctsi WHERE 1=1 AND SECTOR = 412"\n'
    ])) is None


def test_row_by_row_insert_fails() -> None:
    f = check_node_translation(_nt("A", [
        "for _, row in af62.iterrows():\n"
        "    conn.execute(q, {'sector': row['SECTOR']})\n"
    ]))
    assert f is not None and f.reason == "row_by_row_write"
    assert "to_sql" in f.detail


def test_bulk_write_is_fine() -> None:
    assert check_node_translation(_nt("A", [
        "af62.to_sql('bd_ctsi', engine, if_exists='append', index=False)\n"
    ])) is None


def test_iterrows_without_a_write_is_fine() -> None:
    assert check_node_translation(_nt("A", [
        "for _, row in af62.iterrows():\n    print(row['SECTOR'])\n"
    ])) is None


# ── Nombres sin definir (cruza celdas y nodos) ──────────────────────────────

def test_undefined_name_marca_el_nodo_pero_lo_emite(tmp_path: Path) -> None:
    """'asume que viene de un nodo anterior' cuando no viene de ninguno.

    El caso que costó 55 nodos en producción: se sigue reportando, pero el
    trabajo queda EN el notebook, marcado y revisable, en vez de perdido.
    """
    translations = {"A": _nt("A", ["total = bd_ctsi['DATO'].sum()\n"],
                             confidence="medium", warnings=["asumí que bd_ctsi ya existe"])}
    mapping, failures = assemble_notebooks(
        _plan("A"), translations, tmp_path / "output",
        verdicts={"A": "revise"},
    )

    assert [f.reason for f in failures] == ["undefined_name"]
    assert failures[0].emitted is True
    assert "bd_ctsi" in failures[0].detail

    entry = mapping.mappings[0]
    assert entry.degraded is True
    assert entry.degraded_reason.startswith("undefined_name:")

    nb = _read_nb(tmp_path / "output" / "NB-01_demo.ipynb")
    sources = ["".join(c["source"]) for c in nb["cells"]]
    banner = next(s for s in sources if s.startswith("## Nodo A"))
    assert "Nodo degradado" in banner
    assert "`undefined_name`" in banner
    assert "**Confianza del traductor:** medium · **Verificador:** revise" in banner
    assert "asumí que bd_ctsi ya existe" in banner
    # el código traducido sigue estando, tal cual, en su celda
    codigo = "".join(nb["cells"][entry.cell_index]["source"])
    assert "total = bd_ctsi['DATO'].sum()" in codigo


def test_el_import_permitido_que_el_modelo_uso_y_no_declaro_se_agrega(
    tmp_path: Path,
) -> None:
    """`pyreadstat.read_sas7bdat(...)` con el campo `imports` vacío.

    Regresión de Síntesis_M_CR18: 4 de los 7 bloqueos del lote 1 eran esto, y
    caían en el ENSAMBLADO —que no reintenta— con `attempts: 0`. El código
    estaba bien y la librería aprobada: falta una línea que sale del AST.
    """
    nt = _nt("A", ['df, _ = pyreadstat.read_sas7bdat("x.sas7bdat")\n'])
    mapping, failures = assemble_notebooks(
        _plan("A"), {"A": nt}, tmp_path / "out"
    )
    assert failures == [], "el import deducido cura el undefined_name"
    config = "".join(_read_nb(tmp_path / "out" / "NB-01_demo.ipynb")["cells"][1]["source"])
    assert "import pyreadstat" in config, "y llega a la celda de configuración"

    # Un SDK aprobado en la entrevista (api_connections.yaml) viaja por
    # allowed_imports y vale igual.
    sdk = _nt("A", ['s = bcchapi.Siete(u, p)\n'], imports=["import os"])
    _, failures = assemble_notebooks(
        _plan("A"), {"A": sdk}, tmp_path / "sdk",
        allowed_imports=["bcchapi", "pandas", "numpy"],
    )
    assert [f.reason for f in failures] == ["undefined_name"], (
        "u y p siguen sin definir — pero bcchapi ya no"
    )
    assert "bcchapi" not in failures[0].detail


def test_el_autofix_de_imports_no_inventa_nombres() -> None:
    """Solo módulos de la allowlist, y nunca sobre un nombre que el nodo define."""
    from sas_migrator.core.assembly.notebook import declare_used_imports

    # Un módulo que NADIE aprobó no se declara solo: eso es undefined_name.
    ajeno = _nt("A", ["x = duckdb.connect()\n"])
    assert declare_used_imports(ajeno).imports == []

    # Un nombre que la celda asigna no es un módulo faltante.
    propio = _nt("A", ['requests = build()\nr = requests.get("http://x")\n'])
    assert declare_used_imports(propio).imports == []

    # Ya declarado (con alias incluido): no se duplica.
    ya = _nt("A", ["y = np.array([1])\n"], imports=["import numpy as np"])
    assert declare_used_imports(ya).imports == ["import numpy as np"]


def test_la_regla_de_negocio_encabeza_el_nodo_en_el_notebook(tmp_path: Path) -> None:
    """`business_rule` se persistía en state/ y nunca se renderizaba: el revisor
    abría el notebook y leía la lista de constructos SAS en vez de qué hace el
    nodo. Ahora va arriba, en prosa, y el ancla `## label` queda intacta para
    el audit."""
    from sas_migrator.core.models.translation import Traceability

    regla = "Detecta los analíticos que NO están en la tabla de clasificaciones."
    limpio = _nt("A", ["x = 1\n"], traceability=Traceability(
        sas_construct="PROC SQL CREATE TABLE", business_rule=regla))
    assemble_notebooks(_plan("A"), {"A": limpio}, tmp_path / "ok")
    nb = _read_nb(tmp_path / "ok" / "NB-01_demo.ipynb")
    md = next(s for s in ["".join(c["source"]) for c in nb["cells"]]
              if s.startswith("## Nodo A"))
    assert md.startswith("## Nodo A\n\n" + regla), md
    assert "PROC SQL CREATE TABLE" in md  # el construct sigue, como metadato

    # Un nodo degradado la conserva dentro del banner.
    degradado = _nt("A", ["total = sin_definir.sum()\n"], traceability=Traceability(
        business_rule=regla))
    _, failures = assemble_notebooks(_plan("A"), {"A": degradado}, tmp_path / "deg")
    assert [f.reason for f in failures] == ["undefined_name"]
    nb = _read_nb(tmp_path / "deg" / "NB-01_demo.ipynb")
    banner = next(s for s in ["".join(c["source"]) for c in nb["cells"]]
                  if s.startswith("## Nodo A"))
    assert f"> **Qué hace:** {regla}" in banner


def test_sin_regla_de_negocio_el_encabezado_no_cambia(tmp_path: Path) -> None:
    """Traducción vieja o modelo que no la escribió: nada de líneas en blanco
    ni encabezados a medio armar."""
    assemble_notebooks(_plan("A"), {"A": _nt("A", ["x = 1\n"])}, tmp_path / "output")
    nb = _read_nb(tmp_path / "output" / "NB-01_demo.ipynb")
    sources = ["".join(c["source"]) for c in nb["cells"]]
    assert "## Nodo A\n\n*confianza: low*" in sources


def test_name_defined_by_an_earlier_node_is_visible(tmp_path: Path) -> None:
    translations = {
        "A": _nt("A", ["bd_ctsi = pd.DataFrame({'DATO': [1.0]})\n"]),
        "B": _nt("B", ["total = bd_ctsi['DATO'].sum()\n"]),
    }
    _, failures = assemble_notebooks(_plan("A", "B"), translations, tmp_path / "output")
    assert failures == []


def test_a_rejected_node_does_not_blame_the_next_one(tmp_path: Path) -> None:
    """Se reporta la causa raíz una vez, no una cascada por todo el notebook."""
    translations = {
        "A": _nt("A", ["bd = origen.copy()\n"]),          # 'origen' no existe
        "B": _nt("B", ["total = bd['DATO'].sum()\n"]),    # 'bd' lo definía A
    }
    _, failures = assemble_notebooks(_plan("A", "B"), translations, tmp_path / "output")
    assert [f.node_id for f in failures] == ["A"]


def test_imports_params_and_engine_count_as_defined(tmp_path: Path) -> None:
    plan = {"targets": [{
        "node_id": "A", "node_label": "Nodo A", "strategy": "pandas",
        "notebook_path": "output/NB-01_demo.ipynb", "macro_params": ["ANIO"],
    }]}
    translations = {"A": _nt("A", [
        "q = text('SELECT 1')\n"
        "with engine.begin() as conn:\n"
        "    conn.execute(q)\n"
        "periodo = Path('data') / str(ANIO)\n",
    ], imports=["from sqlalchemy import text", "from pathlib import Path"])}
    _, failures = assemble_notebooks(
        plan, translations, tmp_path / "output", db_bootstrap=True
    )
    assert failures == []


def test_comprehensions_lambdas_and_functions_do_not_trip_the_check(tmp_path: Path) -> None:
    """Ante la duda el chequeo calla: un falso positivo manda a needs_human un
    nodo que estaba bien, que es el error caro."""
    translations = {"A": _nt("A", [
        "pesos = [(321, 0.2), (511, 0.33)]\n"
        "partes = [sector for sector, peso in pesos if peso > 0.1]\n"
        "por_clave = {s: p for s, p in pesos}\n"
        "def ajustar(df, factor=1.0):\n"
        "    return df.assign(DATO=lambda x: x['DATO'] * factor * escala)\n"
        "escala = 2.0\n"
        "salida = ajustar(pd.DataFrame({'DATO': [1.0]}))\n"
    ])}
    _, failures = assemble_notebooks(_plan("A"), translations, tmp_path / "output")
    assert failures == []


def test_fstring_that_merely_mentions_a_sql_verb_is_fine() -> None:
    """Un print de avance no es SQL: se exige forma de sentencia. Importa para
    el chequeo de binds, que solo mira strings que son SQL de verdad."""
    assert check_node_translation(_nt("A", [
        'n = 3\nprint(f"insert completado: {n} filas escritas")\n'
    ])) is None
    con_bind_en_texto = _nt("A", ['print(f"escala 1:5 del reporte {n}")\n'])
    assert check_node_translation(con_bind_en_texto) is None


# ── Logging por celda (decisión B5b) ────────────────────────────────────────

def test_cell_logging_on_define_helper_y_acepta_las_llamadas(tmp_path: Path) -> None:
    translations = {"A": _nt("A", ['x = pd.DataFrame()\n_log("x", x)\n'])}
    mapping, failures = assemble_notebooks(
        _plan("A"), translations, tmp_path / "output", cell_logging=True
    )
    assert failures == [], "con el feature ON, _log es un nombre conocido"

    nb = _read_nb(tmp_path / "output" / "NB-01_demo.ipynb")
    sources = ["".join(c["source"]) for c in nb["cells"]]
    config = sources[1]
    assert "def _log(label, value=None):" in config
    assert '_LOG_PATH = Path("log") / "NB-01_demo.log"' in config
    assert "=== corrida" in config, "la marca de corrida se escribe al configurar"
    assert "import datetime" in config and "from pathlib import Path" in config
    assert any('_log("x", x)' in s for s in sources[2:]), "la llamada del nodo queda"
    # stdlib del helper no contamina el contrato del entorno destino
    reqs = (tmp_path / "output" / "requirements.txt").read_text(encoding="utf-8")
    assert "datetime" not in reqs and "pathlib" not in reqs


def test_cell_logging_off_stripea_llamadas_de_traducciones_cacheadas(tmp_path: Path) -> None:
    """Resume real: state/translations/ traducido con ON, ensamblado con OFF."""
    translations = {
        "A": _nt("A", ['x = pd.DataFrame()\n_log("x", x)\n', '_log("solo log")\n'])
    }
    mapping, failures = assemble_notebooks(
        _plan("A"), translations, tmp_path / "output"  # default OFF
    )
    assert failures == [], "el strip elimina la causa del undefined_name"

    raw = (tmp_path / "output" / "NB-01_demo.ipynb").read_text(encoding="utf-8")
    assert "_log" not in raw
    nb = _read_nb(tmp_path / "output" / "NB-01_demo.ipynb")
    sources = ["".join(c["source"]) for c in nb["cells"]]
    assert any("x = pd.DataFrame()" in s for s in sources), "la lógica se conserva"
    assert "def _log" not in sources[1] and "import datetime" not in sources[1]
    by_id = {m.node_id: m for m in mapping.mappings}
    assert by_id["A"].cell_count == 1, "la celda que era puro _log se descarta"


def test_cell_logging_off_sin_llamadas_no_cambia_nada(tmp_path: Path) -> None:
    translations = {"A": _nt("A", ["x = pd.DataFrame()\n"])}
    _, failures = assemble_notebooks(_plan("A"), translations, tmp_path / "output")
    assert failures == []
    raw = (tmp_path / "output" / "NB-01_demo.ipynb").read_text(encoding="utf-8")
    assert "_log" not in raw and "datetime" not in raw


def test_except_que_solo_loguea_sigue_siendo_swallowed_exception() -> None:
    f = check_node_translation(_nt("A", [
        'try:\n    x = pd.read_csv("a.csv")\nexcept Exception:\n    _log("fallo")\n'
    ]))
    assert f is not None and f.reason == "swallowed_exception"


# ── Degradación: el nodo se emite, no se pierde ─────────────────────────────

def test_import_que_no_resuelve_no_tumba_el_notebook_entero(tmp_path: Path) -> None:
    """Emitir el nodo no puede costar el notebook completo.

    Su import iría a la celda 1, que corre ANTES de todo: un solo nodo malo
    dejaría a los otros sin ejecutar. Se aísla en la celda del nodo que lo pidió.
    """
    translations = {
        "A": _nt("A", ["x = fantasma_zz.load()\n"], imports=["import fantasma_zz"]),
        "B": _nt("B", ["y = 2\n"]),
    }
    mapping, failures = assemble_notebooks(_plan("A", "B"), translations, tmp_path / "output")

    assert [f.reason for f in failures] == ["unresolvable_import"]
    nb = _read_nb(tmp_path / "output" / "NB-01_demo.ipynb")
    config = "".join(nb["cells"][1]["source"])
    assert "import fantasma_zz" not in config, "la celda de configuración queda sana"

    by_id = {m.node_id: m for m in mapping.mappings}
    codigo = "".join(nb["cells"][by_id["A"].cell_index]["source"])
    assert "import fantasma_zz" in codigo
    # y sigue documentado como contrato del entorno destino
    req = (tmp_path / "output" / "requirements.txt").read_text(encoding="utf-8")
    assert "fantasma_zz" in req


def test_engine_cae_al_default_del_proyecto_si_nadie_exporta_la_env(tmp_path: Path) -> None:
    """Sin ``SASMIG_DB_URL`` la celda 1 hacía ``KeyError`` y moría el notebook.

    La cadena pyodbc canónica se emite como bloque ``config_db`` multilínea
    (un atributo por línea, editable a mano) + kwargs de engine
    (``pool_pre_ping``, ``fast_executemany``) — patrón del notebook revisado
    de Proc_Salidas_Gob_REV."""
    plan = _plan("A")
    translations = {"A": _nt("A", ["df = pd.read_sql('SELECT 1', engine)\n"])}
    url = "mssql+pyodbc:///?odbc_connect=DRIVER={x};SERVER=PLATDAT,1433"
    _, failures = assemble_notebooks(
        plan, translations, tmp_path / "output",
        db_bootstrap=True, db_url_default=url,
    )
    assert failures == []
    config = "".join(_read_nb(tmp_path / "output" / "NB-01_demo.ipynb")["cells"][1]["source"])
    assert 'os.environ.get("SASMIG_DB_URL"' in config
    assert "config_db = (" in config
    assert '"DRIVER={x};"' in config
    assert '"SERVER=PLATDAT,1433;"' in config
    assert 'f"mssql+pyodbc:///?odbc_connect={config_db}"' in config
    assert "pool_pre_ping=True" in config
    assert "fast_executemany=True" in config
    assert "SUPUESTO" in config, "la conexión asumida queda anotada, no silenciosa"


def test_engine_con_connection_url_no_pyodbc_no_emite_fast_executemany(tmp_path: Path) -> None:
    """``db.connection_url`` (BD de prueba, otro dialecto) no acepta el kwarg
    pyodbc: la celda cae a la forma de una línea, solo con pool_pre_ping."""
    plan = _plan("A")
    translations = {"A": _nt("A", ["df = pd.read_sql('SELECT 1', engine)\n"])}
    url = "sqlite:///testdb.sqlite"
    _, failures = assemble_notebooks(
        plan, translations, tmp_path / "output",
        db_bootstrap=True, db_url_default=url,
    )
    assert failures == []
    config = "".join(_read_nb(tmp_path / "output" / "NB-01_demo.ipynb")["cells"][1]["source"])
    assert url in config
    assert "pool_pre_ping=True" in config
    assert "fast_executemany" not in config
    assert "config_db" not in config


def test_un_plan_con_pushdown_define_engine_aunque_no_haya_conexiones() -> None:
    """Red de seguridad independiente de la entrevista (§2b).

    Si el plan aprobado manda a un nodo a empujar SQL, el notebook TIENE que
    definir ``engine`` venga de donde venga la decisión de conectar.
    """
    from sas_migrator.llm.phases import _plan_needs_db

    assert _plan_needs_db({"targets": [{"strategy": "hybrid"}]})
    assert _plan_needs_db({"targets": [{"strategy": "pandas"}, {"strategy": "sql_pushdown"}]})
    assert not _plan_needs_db({"targets": [{"strategy": "pandas"}]})
    assert not _plan_needs_db({"targets": []})


def test_un_notebook_que_usa_engine_lo_recibe_aunque_el_plan_no_lo_pida(
    tmp_path: Path,
) -> None:
    """El caso Proc_Salidas_Gob_REV: 14 nodos degradados por falta de `engine`.

    Sin conexiones declaradas y con todos los targets en `pandas`, las dos
    señales de plan dan False — pero los nodos leen tablas de la base con
    `pd.read_sql(..., engine)` porque ahí viven sus datasets. El notebook tiene
    que definir `engine` igual.
    """
    plan = _plan("A", "B")
    translations = {
        "A": _nt("A", ["ventas = pd.read_sql('SELECT * FROM GOB.VENTAS', engine)\n"]),
        "B": _nt("B", ["ventas.to_sql('RESUMEN', engine, if_exists='append')\n"]),
    }
    _, failures = assemble_notebooks(
        plan, translations, tmp_path / "output", db_bootstrap=False
    )

    assert failures == [], "nadie queda degradado por undefined_name: engine"
    config = "".join(_read_nb(tmp_path / "output" / "NB-01_demo.ipynb")["cells"][1]["source"])
    assert "engine = sqlalchemy.create_engine(" in config
    assert "import sqlalchemy" in config


def test_un_notebook_sin_base_no_carga_con_la_celda_de_engine(tmp_path: Path) -> None:
    """Sin `SASMIG_DB_URL` esa celda hace KeyError: no se pone "por las dudas"."""
    translations = {"A": _nt("A", ["df = pd.read_csv('ventas.csv')\n"])}
    assemble_notebooks(_plan("A"), translations, tmp_path / "output", db_bootstrap=False)

    config = "".join(_read_nb(tmp_path / "output" / "NB-01_demo.ipynb")["cells"][1]["source"])
    assert "create_engine" not in config
    assert "import sqlalchemy" not in config


def test_un_nodo_que_arma_su_propio_engine_no_recibe_el_bootstrap(tmp_path: Path) -> None:
    """Manda el nodo: la celda solo agregaría un KeyError posible."""
    translations = {"A": _nt("A", [
        "engine = sqlalchemy.create_engine(os.environ['MI_URL'])\n"
        "df = pd.read_sql('SELECT 1', engine)\n"
    ], imports=["import os", "import sqlalchemy"])}
    _, failures = assemble_notebooks(
        _plan("A"), translations, tmp_path / "output", db_bootstrap=False
    )

    assert failures == []
    config = "".join(_read_nb(tmp_path / "output" / "NB-01_demo.ipynb")["cells"][1]["source"])
    assert "create_engine" not in config


def test_la_confianza_del_traductor_llega_al_notebook(tmp_path: Path) -> None:
    """`confidence`/`traceability` se persistían y NUNCA llegaban al .ipynb."""
    from sas_migrator.core.models.translation import Traceability

    translations = {"A": _nt(
        "A", ["x = 1\n"], confidence="high",
        traceability=Traceability(sas_construct="PROC IML — Cholette-Dagum"),
    )}
    assemble_notebooks(
        _plan("A"), translations, tmp_path / "output", verdicts={"A": "approve"},
    )
    sources = ["".join(c["source"])
               for c in _read_nb(tmp_path / "output" / "NB-01_demo.ipynb")["cells"]]
    md = next(s for s in sources if s.startswith("## Nodo A"))
    assert md == "## Nodo A\n\n*confianza: high · verificador: approve · SAS: PROC IML — Cholette-Dagum*"
