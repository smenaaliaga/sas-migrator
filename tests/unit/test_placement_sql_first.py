"""Placement sql-first: SQL en la BD por default, y por BLOQUE en vez de por nodo.

El caso que motivó estos tests es Síntesis_M_CR18 / ``S2_01_Inicio``: un nodo que
ingesta un ``.sas7bdat`` en su primer PROC SQL y después le hace decenas de
``UPDATE``/``DELETE`` a una tabla de SQL Server. Con un veredicto único por nodo,
la evidencia de archivo del primer bloque contaminaba a los demás: el nodo salía
``hybrid``, el traductor bajaba la tabla completa a memoria y los ``UPDATE``
terminaban como ``df.loc[mask, col] = valor`` (95 veces en el notebook real).
"""

from __future__ import annotations

from sas_migrator.core.parser.placement import classify_placement
from sas_migrator.core.parser.segments import (
    classify_segments,
    node_placement_from_segments,
    split_code_segments,
)
from sas_migrator.core.parser.statements import parse_sas_code

# ── Lógica de DATA step: procedural vs. expresable en SQL ────────────────────

def test_asignacion_e_if_no_son_procedurales() -> None:
    """`x = y * 2` es una columna calculada y `if x > 0;` es un WHERE. Marcarlos
    como "lógica fila a fila" empujaba a pandas cualquier nodo con un DATA step."""
    parse = parse_sas_code(
        "data work.limpio; set work.crudo; neto = monto * 1.19; if neto > 0; run;"
    )
    assert parse.has_data_step_logic  # sigue habiendo lógica
    assert parse.has_sql_expressible_logic
    assert not parse.has_procedural_logic


def test_retain_lag_first_last_y_do_si_son_procedurales() -> None:
    for codigo in (
        "data work.a; set work.b; retain acum 0; acum = acum + monto; run;",
        "data work.a; set work.b; anterior = lag(monto); run;",
        "data work.a; set work.b; by cliente; if first.cliente then n = 0; run;",
        "data work.a; set work.b; do i = 1 to 10; total = total + i; end; run;",
        "data work.a; set work.b; if monto > 0 then output; run;",
        "data work.a; set work.b; acumulado + monto; run;",
    ):
        parse = parse_sas_code(codigo)
        assert parse.has_procedural_logic, codigo
        assert parse.procedural_evidence, codigo


def test_sql_first_manda_a_la_bd_lo_que_mezcla_work_con_tablas() -> None:
    """WORK es un schema temporal del server, no memoria del proceso."""
    codigo = (
        "libname gob odbc; proc sql; create table work.stage as "
        "select * from gob.ventas; quit; "
        "data gob.destino; set work.stage; nuevo = monto * 2; run;"
    )
    parse = parse_sas_code(codigo)
    assert classify_placement(parse).placement == "hybrid"  # histórico
    assert classify_placement(parse, sql_first=True).placement == "sql_pushdown"


def test_sql_first_respeta_lo_procedural() -> None:
    parse = parse_sas_code(
        "libname gob odbc; data gob.out; set gob.in; retain acumulado; "
        "acumulado + monto; run;"
    )
    d = classify_placement(parse, sql_first=True)
    assert d.placement == "hybrid"
    assert any("procedural" in r for r in d.reasons)


def test_work_solo_es_tabla_temporal_si_el_proyecto_tiene_bd() -> None:
    """Sin ningún libref de BD confirmado no hay server donde poner una tabla
    temp: pedirle una conexión a un flujo que solo usa WORK es inventar infra."""
    parse = parse_sas_code("data work.b; set work.a; neto = monto * 2; run;")
    d = classify_placement(parse, sql_first=True)
    assert d.placement == "pandas"
    assert d.evidence["work_as_temp_table"] is False


def test_work_as_db_desacopla_la_estrategia_de_temporales_de_sql_first() -> None:
    """La decisión B4d:temp-tables (dataframe) devuelve WORK a memoria del
    proceso aunque el proyecto sea sql-first: BD+WORK vuelve a hybrid y
    WORK-solo a pandas. None conserva el acople histórico con sql_first."""
    mezcla = parse_sas_code(
        "libname gob odbc; proc sql; create table work.stage as "
        "select * from gob.ventas; quit; "
        "data gob.destino; set work.stage; nuevo = monto * 2; run;"
    )
    # None → histórico (WORK = tabla temp del server con sql_first).
    assert classify_placement(mezcla, sql_first=True).placement == "sql_pushdown"
    assert (
        classify_placement(mezcla, sql_first=True, work_as_db=None).placement
        == "sql_pushdown"
    )
    # dataframe → WORK es memoria: mezclar BD con WORK baja los datos.
    d = classify_placement(mezcla, sql_first=True, work_as_db=False)
    assert d.placement == "hybrid"
    assert d.evidence["work_as_temp_table"] is False

    solo_work = parse_sas_code(
        "libname gob odbc; proc sql; create table work.b as "
        "select * from work.a; quit;"
    )
    assert (
        classify_placement(solo_work, sql_first=True, work_as_db=False).placement
        == "pandas"
    )

    # El guard sin BD sobrevive: work_as_db=True sin librefs BD no inventa
    # infraestructura.
    sin_bd = parse_sas_code("data work.b; set work.a; neto = monto * 2; run;")
    d = classify_placement(sin_bd, sql_first=True, work_as_db=True)
    assert d.placement == "pandas"
    assert d.evidence["work_as_temp_table"] is False


def test_proc_que_dependen_del_orden_se_quedan_en_pandas() -> None:
    """Una tabla SQL no tiene orden: un PROC SORT materializado como ORDER BY no
    garantiza que el consumidor lea en ese orden, y el DATA step siguiente
    procesa BY-grupos confiando en eso."""
    parse = parse_sas_code(
        "libname gob odbc; proc sort data=gob.ventas out=gob.ordenado; by total; run;"
    )
    d = classify_placement(parse, sql_first=True)
    assert d.placement == "hybrid"
    assert any("orden de filas" in r for r in d.reasons)
    assert d.evidence["order_dependent_procs"] == ["sort"]


def test_libref_local_no_es_ambiguous_ni_habilita_pushdown() -> None:
    """Un prefijo que el usuario resolvió como ruta/Excel en B4b cuenta como
    archivo: mezclado con BD el nodo es hybrid (pandas hasta llevarlo a una
    tabla), y sin BD es pandas — nunca vuelve a ambiguous ni empuja a SQL."""
    codigo = (
        "proc sql; create table gob.destino as "
        "select * from src.clientes; quit;"
    )
    parse = parse_sas_code(codigo)
    sin_resolver = classify_placement(parse, {"GOB"}, sql_first=True)
    assert sin_resolver.placement == "ambiguous"

    d = classify_placement(parse, {"GOB"}, sql_first=True, local_librefs={"SRC"})
    assert d.placement == "hybrid"
    assert any("SRC" in r for r in d.reasons)
    assert d.evidence["local_librefs"] == ["SRC"]

    solo_local = parse_sas_code(
        "proc sql; create table work.stage as select * from src.clientes; quit;"
    )
    assert (
        classify_placement(solo_local, set(), sql_first=True, local_librefs={"SRC"}).placement
        == "pandas"
    )


def test_libref_confirmado_como_bd_gana_sobre_local() -> None:
    """Si un prefijo figura en ambos sets (estado viejo + corrección), BD gana:
    es la respuesta que habilita conexión y la que el traductor debe honrar."""
    parse = parse_sas_code(
        "proc sql; create table gob.b as select * from gob.a; quit;"
    )
    d = classify_placement(parse, {"GOB"}, sql_first=True, local_librefs={"GOB"})
    assert d.placement == "sql_pushdown"


# ── Statements que el parser no veía ────────────────────────────────────────

def test_dataset_sas_referenciado_por_ruta_citada() -> None:
    """`FROM '/x/base.sas7bdat'`: words() blanquea los strings, así que la
    dependencia de archivo no llegaba a file_reads ni a lineage."""
    parse = parse_sas_code(
        "libname gob odbc; proc sql; create table gob.t as "
        "select * from '/sasdata/pre/BD_CIERRE.sas7bdat'; quit;"
    )
    assert parse.dataset_files == ["/sasdata/pre/BD_CIERRE.sas7bdat"]
    assert "/sasdata/pre/BD_CIERRE.sas7bdat" in parse.file_reads
    # Sin decisión del usuario es una INGESTA: hay que leer el archivo con
    # pandas y subirlo, porque ningún servidor SQL sabe leer .sas7bdat.
    d = classify_placement(parse, sql_first=True)
    assert d.placement == "hybrid"
    assert any("archivos" in r for r in d.reasons)


def test_dataset_declarado_tabla_deja_de_ser_archivo() -> None:
    """B4e: el usuario dice que ese `.sas7bdat` ya está en la base. Entonces no
    hay ingesta — es una tabla más y el bloque corre entero del lado del
    server."""
    ruta = "/sasdata/pre/BD_CIERRE.sas7bdat"
    parse = parse_sas_code(
        "libname gob odbc; proc sql; create table gob.t as "
        f"select * from '{ruta}'; quit;",
        {ruta: "GOB.BD_CIERRE"},
    )
    # La ruta sigue siendo evidencia de dónde salió la tabla…
    assert parse.dataset_files == [ruta]
    # …pero no es un archivo que leer.
    assert parse.file_reads == []
    assert {f"{r.libref}.{r.table}" for r in parse.inputs} == {"GOB.BD_CIERRE"}
    assert classify_placement(parse, sql_first=True).placement == "sql_pushdown"


def test_dataset_declarado_tabla_del_lado_de_la_escritura() -> None:
    """`DATA '/x/salida.sas7bdat'` escribe: como tabla, es un output."""
    ruta = "/sasdata/res/SALIDA.sas7bdat"
    parse = parse_sas_code(
        f"libname gob odbc; data '{ruta}'; set gob.a; run;",
        {ruta: "GOB.SALIDA"},
    )
    assert parse.file_writes == []
    assert {f"{r.libref}.{r.table}" for r in parse.outputs} == {"GOB.SALIDA"}


def test_la_decision_b4e_se_resuelve_una_vez_y_queda_escrita(tmp_path) -> None:
    """El nombre de la tabla se deriva UNA vez —al aplicar la entrevista— y
    queda en el yaml: quien lo lee después (enrich, plan, prompt) no re-deriva
    ni vuelve a interpretar el texto libre del usuario."""
    import json

    from sas_migrator.core import dataset_files

    state = tmp_path / "state"
    (state / "nodes").mkdir(parents=True)
    for nid, code in (
        ("A", "proc sql; create table gob.t as select * from "
              "'/sasdata/pre/BD_CIERRE.sas7bdat'; quit;"),
        ("B", "data '/sasdata/pre/BD_CIERRE.sas7bdat'; set gob.t; run;"),
        ("C", "proc sql; create table gob.u as select * from "
              "'/otra/carpeta/bd_mdt_511.sas7bdat'; quit;"),
    ):
        (state / "nodes" / f"{nid}.json").write_text(
            json.dumps({"id": nid, "code": code}), encoding="utf-8"
        )

    refs = dataset_files.scan(state)
    assert [r.stem for r in refs] == ["bd_mdt_511", "BD_CIERRE"]
    # Un archivo que un nodo lee y otro escribe es "both": el plan tiene que
    # declararlo de los dos lados.
    por_stem = {r.stem: r for r in refs}
    assert por_stem["BD_CIERRE"].access == "both"
    assert por_stem["BD_CIERRE"].node_ids == ["A", "B"]
    assert por_stem["bd_mdt_511"].access == "read"
    assert por_stem["bd_mdt_511"].folder == "carpeta"

    # El override por archivo admite las dos formas: solo la base (la tabla
    # conserva el nombre del archivo) o BASE.TABLA completo.
    entries = dataset_files.resolve(refs, "TABLAS", {"BD_MDT_511": "GOBGENER"})
    assert [(e["table"], e["access"]) for e in entries] == [
        ("GOBGENER.BD_MDT_511", "read"),
        ("TABLAS.BD_CIERRE", "both"),
    ]

    # El lector solo entrega las entradas si la estrategia las respalda: sin
    # respuesta escrita, todo se comporta como siempre (archivo).
    import yaml

    (state / "placement_decisions.yaml").write_text(
        yaml.safe_dump({"dataset_file_tables": entries}), encoding="utf-8"
    )
    assert dataset_files.effective_tables(state) == {}
    (state / "placement_decisions.yaml").write_text(
        yaml.safe_dump({"dataset_file_strategy": "db_table",
                        "dataset_file_tables": entries}),
        encoding="utf-8",
    )
    assert dataset_files.effective_tables(state) == {
        "/otra/carpeta/bd_mdt_511.sas7bdat": "GOBGENER.BD_MDT_511",
        "/sasdata/pre/BD_CIERRE.sas7bdat": "TABLAS.BD_CIERRE",
    }


def test_dos_archivos_homonimos_caen_en_la_misma_tabla_y_se_pueden_separar(
    tmp_path,
) -> None:
    """El nombre de la tabla sale del archivo: la misma base en dos carpetas se
    fusiona en silencio. Puede ser correcto o pueden ser dos datasets
    distintos — y calificar con la carpeta es lo ÚNICO que los separa, porque
    el nombre pelado los mueve a los dos."""
    import json

    from sas_migrator.core import dataset_files

    state = tmp_path / "state"
    (state / "nodes").mkdir(parents=True)
    (state / "nodes" / "A.json").write_text(
        json.dumps({"id": "A", "code":
            "proc sql; create table gob.x as select * from "
            "'/sas/SINTESIS/PreSintesis/holding_c.sas7bdat'; "
            "create table gob.y as select * from "
            "'/sas/02_CNSI/02_PRE_SINTESIS/holding_c.sas7bdat'; quit;"}),
        encoding="utf-8",
    )
    refs = dataset_files.scan(state)
    assert len(refs) == 2
    assert dataset_files.collisions(refs) == {
        "HOLDING_C": [
            "/sas/02_CNSI/02_PRE_SINTESIS/holding_c.sas7bdat",
            "/sas/SINTESIS/PreSintesis/holding_c.sas7bdat",
        ]
    }

    # Sin excepción, las dos rutas apuntan a la misma tabla.
    assert {e["table"] for e in dataset_files.resolve(refs, "TABLAS")} == {
        "TABLAS.HOLDING_C"
    }

    # El nombre pelado mueve a LOS DOS: es lo que hace, y por eso no alcanza.
    pelado = dataset_files.resolve(refs, "TABLAS", {"HOLDING_C": "GOBGENER"})
    assert {e["table"] for e in pelado} == {"GOBGENER.HOLDING_C"}

    # Calificado con la carpeta, solo uno.
    separados = dataset_files.resolve(
        refs, "TABLAS", {"PRESINTESIS/HOLDING_C": "TABLAS.HOLDING_C_PRE"}
    )
    assert {e["path"].split("/")[-2]: e["table"] for e in separados} == {
        "PreSintesis": "TABLAS.HOLDING_C_PRE",
        "02_PRE_SINTESIS": "TABLAS.HOLDING_C",
    }


def test_la_clave_del_override_admite_toda_la_cola_de_la_ruta() -> None:
    """Dos homónimos pueden compartir hasta la carpeta contenedora
    (`Carga_CI/511_HOGARES` y `15_SI_HOG/511_HOGARES`, caso real): ahí un solo
    segmento no separa nada y hace falta la cola más larga. Gana la clave más
    específica que el usuario haya escrito."""
    from sas_migrator.core.dataset_files import DatasetFileRef, override_keys, qualified_table

    ref = DatasetFileRef(path="/sas/GEM/Carga_CI/511_HOGARES/bd_mdt_511.sas7bdat")
    assert override_keys(ref) == [
        "SAS/GEM/CARGA_CI/511_HOGARES/BD_MDT_511",
        "GEM/CARGA_CI/511_HOGARES/BD_MDT_511",
        "CARGA_CI/511_HOGARES/BD_MDT_511",
        "511_HOGARES/BD_MDT_511",
        "BD_MDT_511",
    ]
    otro = DatasetFileRef(path="/sas/GEM/15_SI_HOG/511_HOGARES/bd_mdt_511.sas7bdat")

    # El nombre pelado alcanza a los dos: es su función.
    pelado = {"BD_MDT_511": "GOBGENER"}
    assert qualified_table(ref, "TABLAS", pelado) == "GOBGENER.BD_MDT_511"
    assert qualified_table(otro, "TABLAS", pelado) == "GOBGENER.BD_MDT_511"

    # La cola larga separa, y le gana al pelado escrito en la misma frase.
    mixto = {"BD_MDT_511": "GOBGENER", "CARGA_CI/511_HOGARES/BD_MDT_511": "TABLAS.MDT_CARGA"}
    assert qualified_table(ref, "TABLAS", mixto) == "TABLAS.MDT_CARGA"
    assert qualified_table(otro, "TABLAS", mixto) == "GOBGENER.BD_MDT_511"


def test_proc_datasets_append_declara_origen_y_destino() -> None:
    """El APPEND va en un statement propio, no en el del PROC: ni la tabla
    destino (`base=`) ni la fuente (`data=`) llegaban a lineage."""
    parse = parse_sas_code(
        "libname gob odbc; proc datasets; "
        "append base=gob.acumulada data=work.nuevo force; run;"
    )
    assert {f"{r.libref}.{r.table}" for r in parse.outputs} == {"GOB.ACUMULADA"}
    assert {f"{r.libref}.{r.table}" for r in parse.inputs} == {"WORK.NUEVO"}


def test_alter_table_es_una_escritura_a_la_tabla() -> None:
    """Sin registrarlo, `PROC SQL; alter table gob.t add PROC CHAR; QUIT;` no
    declaraba ninguna referencia a datos y el nodo salía `utility` — de ahí que
    la traducción agregara la columna al DataFrame en vez de a la tabla."""
    parse = parse_sas_code(
        "libname gob odbc; proc sql; alter table gob.t add PROC CHAR; quit;"
    )
    assert {f"{r.libref}.{r.table}" for r in parse.outputs} == {"GOB.T"}
    assert classify_placement(parse, sql_first=True).placement == "sql_pushdown"


# ── Placement por bloque ────────────────────────────────────────────────────

def test_split_code_segments_corta_en_fronteras_proc_y_data() -> None:
    code = (
        "libname gob odbc;\n"
        "proc sql; create table gob.a as select * from gob.b; quit;\n"
        "data gob.c; set gob.a; run;\n"
    )
    tramos = split_code_segments(code)
    assert [t[1].split()[0].lower() for t in tramos] == ["libname", "proc", "data"]


def test_split_no_corta_dentro_de_comentarios_ni_strings() -> None:
    code = (
        "proc sql;\n"
        "/* proc sort viejo, comentado */\n"
        "create table gob.a as select * from gob.b where t = 'PROC X';\n"
        "quit;\n"
    )
    assert len(split_code_segments(code)) == 1


def test_una_ingesta_de_archivo_no_arrastra_los_update_a_pandas() -> None:
    """El caso S2_01_Inicio, reducido: bloque 1 lee un .sas7bdat (pandas
    inevitable), bloques 2 y 3 son SQL puro contra una tabla del server."""
    code = (
        "libname tablas odbc;\n"
        "proc sql;\n"
        "create table tablas.bd as select * from '/sasdata/pre/BD_CIERRE.sas7bdat';\n"
        "quit;\n"
        "proc sql; delete from tablas.bd where anio = 2002; quit;\n"
        "proc sql; update tablas.bd set cagente = '53' where cagente in ('7','7.1');\n"
        "quit;\n"
    )
    segs = classify_segments(code, sql_first=True)
    por_placement = [s.placement for s in segs if s.kind != "preambulo"]
    assert por_placement == ["hybrid", "sql_pushdown", "sql_pushdown"]
    assert any("archivos" in r for s in segs for r in s.reasons)
    # El nodo se resume como hybrid — pero ahora eso significa "tiene bloques de
    # los dos tipos", no "algo tocó un archivo, mandá todo a memoria".
    assert node_placement_from_segments(segs) == "hybrid"


def test_con_la_decision_b4e_no_queda_bloque_de_ingesta() -> None:
    """El mismo nodo, con el `.sas7bdat` declarado tabla: el bloque 1 deja de
    ser una ingesta y el nodo entero corre en la base."""
    ruta = "/sasdata/pre/BD_CIERRE.sas7bdat"
    code = (
        "libname tablas odbc;\n"
        "proc sql;\n"
        f"create table tablas.bd as select * from '{ruta}';\n"
        "quit;\n"
        "proc sql; delete from tablas.bd where anio = 2002; quit;\n"
    )
    segs = classify_segments(
        code, sql_first=True, dataset_tables={ruta: "TABLAS.BD_CIERRE"}
    )
    assert [s.placement for s in segs if s.kind != "preambulo"] == [
        "sql_pushdown",
        "sql_pushdown",
    ]
    assert node_placement_from_segments(segs) == "sql_pushdown"
    assert not any("archivos" in r for s in segs for r in s.reasons)


def test_libname_del_preambulo_vale_para_todos_los_bloques() -> None:
    """Los LIBNAME viven en el preámbulo y no se repiten: sin propagarlos, el
    primer PROC SQL vería su libref como desconocido y el nodo caería en
    ``ambiguous``."""
    code = (
        "libname gob odbc;\n"
        "proc sql; create table gob.a as select * from gob.b; quit;\n"
    )
    segs = classify_segments(code, sql_first=True)
    assert [s.placement for s in segs] == ["utility", "sql_pushdown"]


def test_nodo_enteramente_sql_se_resume_como_pushdown() -> None:
    code = (
        "libname gob odbc;\n"
        "proc sql; delete from gob.t where anio = 2002; quit;\n"
        "proc sql; update gob.t set x = 1 where y = 2; quit;\n"
    )
    assert node_placement_from_segments(classify_segments(code, sql_first=True)) == (
        "sql_pushdown"
    )
