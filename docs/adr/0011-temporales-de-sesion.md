# ADR-0011 — Las tablas temporales son decisión del usuario, y viven en una conexión de sesión

## Contexto

Con `default_target: sql`, un dataset WORK que nace de la base
(`CREATE TABLE EJEC_CGR AS SELECT * FROM GOBGENER.EJECUCION WHERE AÑO=&Year`)
puede materializarse de dos maneras: como tabla temporal `#tmp` del server
operada en SQL, o bajado a DataFrame y operado en pandas. Hasta acá esa
elección la hacía el LLM caso a caso, sin regla ni chequeo. Consecuencias
medidas en una corrida real (Proc_Salidas_Gob_REV / NB-02):

- El MISMO SAS se tradujo de dos maneras distintas en el mismo notebook
  (nodo 4a: DataFrame + `#tmp`; nodo 5a: DataFrame + inline de la fuente).
- 7 de 12 temporales quedaron con el bug de scope de conexión:
  `to_sql("#tmp_x", engine, ...)` toma una conexión del pool y la devuelve;
  el SQL siguiente corre en OTRA conexión y muere con
  `Invalid object name '#tmp_x'` — una `#local` de SQL Server vive solo en la
  sesión que la creó. El propio archivo de traducción afirmaba «mismo
  engine.begin» mientras el código emitido no lo cumplía: una regla que solo
  vive en el prompt no es una regla.

## Decisión

1. **La estrategia la elige el usuario, no el LLM**: tarjeta B4d:temp-tables
   (`Q-B4d-2`, refinación de Q-B4d-1) con dos estrategias — `session_sql`
   (recomendada con target sql) y `dataframe` — y «decidir nodo por nodo».
   Se persiste en `placement_decisions.yaml` (`temp_table_strategy` global +
   `temp_table_overrides` solo con los nodos que difieren); el lector único
   es `config.effective_temp_table_strategy` (config recomienda, entrevista
   manda). El plan la transporta (global + campo por target relevante, guard
   condicional tipo `file_imports`) hasta el prompt y los chequeos.
2. **`session_sql` = una conexión de sesión por notebook, llamada
   `work_conn`** — espejo de la sesión WORK de SAS: el bootstrap emite
   `work_conn = engine.connect().execution_options(isolation_level="AUTOCOMMIT")`
   solo si algún nodo la usa, y TODO SQL que nombra una `#` corre por ella.
   - El nombre NO es `conn` a propósito: las celdas usan
     `with engine.begin() as conn:`, que rebindea y cierra ese nombre al
     salir del `with` — la sesión moriría en el primer nodo.
   - AUTOCOMMIT evita el autobegin de SQLAlchemy 2.x (un
     `work_conn.execute()` abriría transacción implícita y un
     `with work_conn.begin():` posterior lanza `InvalidRequestError`) y
     replica la semántica statement-a-statement de los pasos SAS. Una `#tmp`
     es de sesión, no de transacción: no se pierde nada.
   - Re-ejecutabilidad de celda: `DROP TABLE IF EXISTS #x` antes de cada
     `SELECT ... INTO #x` — el chequeo `_DROP_TABLE` abre su única excepción
     para nombres `#`.
3. **`dataframe` = WORK vuelve a ser memoria del proceso**: el clasificador
   lo recibe como `work_as_db=False` (desacoplado de `sql_first`), los nodos
   que mezclan BD+WORK caen a `hybrid`, y las tablas `#` quedan prohibidas en
   el código del nodo.
4. **La regla es código, no solo prompt**: el ensamblador rechaza
   `temp_table_wrong_conn` (SQL sobre `#` con `engine` en la misma llamada —
   el bug exacto de los 7 nodos) y `temp_table_forbidden` (`#`/`work_conn`
   bajo dataframe); la auditoría cubre el resto por heurística de texto
   (segunda red, también sobre nodos degradados).

## Consecuencias

- Una sola materialización por dataset en todo el notebook; la incoherencia
  4a/5a deja de ser posible sin que un chequeo la nombre.
- Una conexión viva por notebook mientras corre el kernel (solo en notebooks
  que usan temporales). El alcance de WORK sigue siendo el notebook — igual
  que antes (`queries_notebook_nodes`, `work_inputs` no cambian).
- El e2e sqlite no ejecuta `SELECT INTO #` (no lo soporta): los evals de
  session_sql validan por regex (`session-tmp-write`, `dataframe-inline`) y
  el stub no emite `#` — el harness no finge ser SQL Server.
- Estados legados sin la decisión: `""` en el YAML cae al default de config
  (`session_sql` = comportamiento histórico); traducciones persistidas que
  hoy fallan el chequeo nuevo se re-traducen solas al retomar
  (`_load_valid_translations`).
