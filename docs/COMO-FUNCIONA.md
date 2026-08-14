# Cómo funciona sas-migrator

El documento completo del agente: qué hace, cómo decide, qué produce y dónde
mirar cuando algo se detiene. El diseño (invariantes, capas, ADRs) vive en
[ARQUITECTURA.md](ARQUITECTURA.md); esto es el funcionamiento.

Regla de este documento: **sin números volátiles**. No se citan conteos que
cambian solos (tests, líneas de código); los invariantes que sí se citan
(fases, tareas LLM, prompts, claves de config) los vigila
`tests/unit/test_docs_drift.py` — si el código cambia y este documento no, el
build falla.

---

## 1. Qué es y qué entrega

`sas-migrator` migra proyectos de **SAS Enterprise Guide** (`.egp`) a
**notebooks de Python**, con un agente LLM que analiza, traduce y documenta —
y un humano que decide. De un `.egp` produce:

- `output/NB-NN_<flujo>.ipynb` — un notebook por Process Flow, en orden
  topológico, más un notebook aparte para las consultas de inspección.
- `output/run_all.py` — orquestador de ejecución completa.
- `output/requirements.txt` — lo que los notebooks importan de verdad.
- `output/docs/` — README, LINEAGE, DECISIONS, IMPROVEMENTS y RUNBOOK
  escritos por el doc-writer con las decisiones reales de la corrida.
- `state/` — todos los artefactos intermedios, auditables y en texto plano.

El principio rector: **nunca silencio**. Lo que el agente no puede resolver no
se degrada ni se inventa: cae a la cola `needs_human`, bloquea el gate de su
fase y se muestra en `status` con su motivo.

## 2. El recorrido: fases 0–9 y sus gates

El pipeline es un grafo de LangGraph con un **gate** entre cada fase: un
predicado puro sobre `state/` que valida schema y sustancia. No existe camino
a la fase N+1 que no pase por el gate N.

| Fase | Qué hace | Artefactos clave |
|---|---|---|
| 0 Intake | Inventario de `input/` | `intake.json` |
| 1 Entrevista inicial | Tres preguntas de contexto de negocio | `initial_interview.yaml` |
| 2 Extracción + análisis | Abre el `.egp` (ZIP con `project.xml` UTF-16), extrae nodos/código/aristas, clasifica, y el code-analyst LLM revisa flujo por flujo | `nodes/*.json`, `flow_graph.json`, `flow_summary.json`, `extraction_residue.json`, `nodes_index.json`, `db_evidence.json`, `http_evidence.json`, `analysis_reviews/`, `improvements_proposed.yaml` |
| 3 Profiling + matching | Perfila `input/data/` y el LLM matchea archivo↔nodo | `profile_report.json`, `file_mapping.json` |
| 4 Entrevista post-análisis | Todas las decisiones humanas (ver §4) | los YAML de decisión |
| 5 Plan | Join determinista de análisis + decisiones; el usuario lo aprueba | `translation_plan.json` |
| 6 Generación | Traducción nodo a nodo + verificador + ensamblado + auditoría | `translations/`, `translation_review.json`, notebooks, `node_translation_audit.json` |
| 7 Verificación y ejecución | Verifica tablas destino, **pausa sagrada** (autorización explícita), ejecuta con nbclient, valida contra referencias | `table_verification.json`, `execution_report.json`, `validation_report.json` |
| 8 Documentación | El doc-writer escribe los cinco documentos, uno por llamada | `output/docs/` |
| 9 Cierre e iteraciones | Cierra el lote; `iterate` re-traduce nodos puntuales y re-valida | `iteration_log` |

La **extracción nunca pisa el criterio ganado**: re-extraer un `.egp`
re-injerta las descripciones del analista y las notas de traducción que ya
existían. Y el **residuo de extracción** cuadra el `.egp` contra los nodos
extraídos: lo que no se pudo explicar bloquea el gate 2 en vez de perderse.

## 3. Los artefactos

Todo vive en `<workspace>/state/` como JSON/YAML de texto plano, escrito con
el escritor atómico de `core/utils/fsio.py` (temp + `os.replace`, siempre LF):
un corte a mitad de escritura nunca deja un artefacto a medias.

Dos familias:

- **Derivados** — se recalculan solos (índices, plan, notebooks). Un `rewind`
  no los borra; la fase los reconstruye o los retoma.
- **De decisión humana** — solo se recuperan volviendo a contestar:
  `initial_interview.yaml`, `post_analysis_interview.yaml`,
  `ignored_nodes.yaml`, `placement_decisions.yaml`, `db_connections.yaml`,
  `api_connections.yaml`, `approved_improvements.yaml`, `cell_logging.yaml`,
  `macro_params.yaml`, `translation_batches.yaml`,
  `preprocess_playbook.yaml`. Son exactamente los que el aviso de `reset`
  pone adelante antes de confirmar.

Además: `translations/<id>.json` y `analysis_reviews/<pfd>.json` son los
artefactos **ganados** (costaron llamadas LLM) — `rewind` avisa cuántos va a
retomar y `--fresh` los descarta; `llm_trace.jsonl` registra cada llamada; y
`checkpoint.sqlite` guarda solo el control de flujo del grafo (el contenido
siempre está en los archivos, auditable).

## 4. Las entrevistas

Las preguntas **no las genera un LLM**: cada tarjeta es una función
determinista de `state/` que solo aparece cuando hay evidencia que la
amerite. La mecánica es `interrupt()` de LangGraph: la corrida se detiene en
la tarjeta, la respuesta queda en el checkpoint, y un Ctrl-C es una pausa
(`resume` retoma en la misma pregunta), nunca una pérdida.

Reglas del sistema:

- **Toda pregunta tiene un consumidor.** Cada respuesta escribe un artefacto
  que otra fase lee; un test de contrato
  (`tests/unit/test_interview_contract.py`) exige declararlo. Una pregunta
  sin efecto se elimina.
- **Enter siempre avanza** por el camino recomendado, y una respuesta
  inválida re-pregunta solo la culpable, conservando el resto.
- **Política antes que ítems**: los bloques con muchas tarjetas idénticas
  (consultas de inspección, nodos sin código, prefijos dudosos, mejoras de
  riesgo bajo) ofrecen primero una decisión en bloque; «revisar de a uno»
  sigue siendo el default.
- **El lote acota las preguntas**: con traducción por lotes, cada tarjeta
  acotada dice de qué lote habla; lo no elegido queda diferido, nunca
  descartado.
- «No, detener aquí» del cierre **detiene de verdad**: las decisiones quedan
  persistidas, el gate 4 corta con el motivo y `resume` lo honra una vez.

Los bloques de la fase 4, en orden: alcance/lote → mapping de datos →
consultas de inspección → nodos sin código → preprocesamiento → macro params
(pide el **valor**) → base de datos (qué es cada prefijo → dónde corre →
cómo se materializan los WORK que nacen de la base → si conectamos) → APIs
HTTP → mejoras M-xxx → logging por celda → cierre.

Sin interacción: `run --answers-file guion.yaml` (el esqueleto lo genera
`sas-migrator answers-template`); un valor inválido en el guion corta en el
acto nombrando la pregunta. Lo ya decidido se consulta con
`sas-migrator decisions`.

## 5. La capa LLM

Siete tareas, cada una con su contrato Pydantic de salida:

| Tarea | Fase | Unidad | Prompt |
|---|---|---|---|
| `analysis_reviews` | 2 | un Process Flow | `analysis_pfd.md` |
| `improvements` | 2 | global | `analysis_improvements.md` |
| `matching` | 3 | batch de perfiles | `matching.md` |
| `translation` | 6/9 | un nodo (o tramo) | `translation_system.md` + `patterns_sas_pandas.md` + `patterns_sas_tsql.md` + few-shots |
| `verify` | 6 | un nodo (o tramo) | `verify_system.md` |
| `mismatch_diagnosis` | 7 | los tests fallidos | `mismatch_diagnosis.md` |
| `docs` | 8 | UN documento por llamada | `doc_writer.md` |

Los few-shots (`fewshot/01-pandas-merge.md`, `02-pushdown-idempotente.md`,
`03-utility-macro.md`, `04-proc-http-api.md`, `05-session-tmp.md`,
`06-tabla-creada.md`) enseñan el
formato exacto y engordan el prefijo cacheable. El system de traducción son tres bloques con
breakpoint de cache cada uno (contrato+patrones / few-shots / contexto del
proyecto): cambiar el contexto no invalida el prefijo compartido.

Mecánica de una traducción:

1. El nodo llega con su código SAS **completo** (nunca recortado); sobre
   `translation.max_code_chars` se parte entre bloques PROC/DATA, cada tramo
   avisado. Un bloque indivisible mayor al techo → `needs_human`.
2. El user lleva un header JSON (estrategia, datasets, macro params, deps) +
   la nota del analista + la descripción del usuario si existe. El detalle de
   las dependencias prioriza a las que producen algo de `input_datasets` antes
   de aplicar el tope `translation.max_deps_in_context`, y trae el nombre real
   de la variable que cada una dejó en el notebook: recortar por el orden del
   plan dejaba afuera al único productor y el modelo adivinaba el nombre.
3. Los tics que se deducen del AST se **reparan** antes de juzgar, no se
   reintentan: la autoasignación `X = X`, el módulo de la allowlist que el
   código usa (`pyreadstat.read_sas7bdat(...)`) sin declararlo en `imports`, el
   `import` escrito dentro de una celda —que se mueve a `imports`— y la ruta
   absoluta copiada del SAS. Reintentar la
   traducción entera por una línea deducible cuesta lo mismo que la traducción
   entera — y en un nodo grande cuesta más: el reintento re-emite todas las
   celdas y puede volver cubriendo menos que el intento que se tiró. Los
   autofixes corren también sobre lo ya guardado en `state/translations/`, así
   que endurecer una regla no re-traduce lo que puede repararse.
4. La salida pasa el **chequeo estático** (sintaxis, imports contra la
   allowlist, patrones prohibidos, secretos, parámetros pisados, cobertura de
   salidas, paramstyle SQL, tablas inventadas…); los motivos de rechazo vuelven
   **todos juntos** como instrucción del reintento, y cada intento rechazado
   queda con su código en `state/translations/rejected/`. El chequeo de
   **nombres sin definir** no corre acá sino en el ensamblado, que ve el
   notebook entero — y esa etapa no reintenta, así que lo que llega ahí roto
   se queda roto.
5. El **verificador independiente** compara SAS contra traducción (por
   tramos si el nodo se partió); `revise` dispara una re-traducción con los
   issues como nota. Nunca bloquea: si él falla, la traducción queda
   `unverified` a la vista de la auditoría.

Los dos topes que gobiernan un nodo grande van **acoplados**:
`translation.max_code_chars` decide en cuántos tramos se parte, y
`llm.max_calls_per_node` cuenta TODA llamada del nodo — una por tramo. Bajar el
primero sin subir el segundo hace que el nodo agote su presupuesto en la
primera pasada y caiga en `node_budget_exhausted` sin haber reintentado nada.

Lo que el traductor recibe incluye los **comentarios del SAS original** —el
código va verbatim al prompt— y el contrato le pide devolverlos como comentario
Python arriba del código que los implementa: son la única trazabilidad línea a
línea que le queda al revisor, y sin ellos una celda es SQL pelado que nadie
puede juzgar contra la intención del negocio. La `business_rule` del nodo, en
la misma línea de razonamiento, **encabeza el nodo en el notebook** en vez de
morir en `state/`.

Presupuestos y robustez: tope global de la corrida
(`llm.max_run_cost_usd`, reanudable), tope por nodo
(`llm.max_calls_per_node` → `needs_human` sin frenar a los demás), escalada
opcional de modelo (`llm.escalation_by_task`), errores de API aislados por
nodo, prompt cache con TTL de 1 hora (`llm.cache_ttl`) tarifado por TTL real,
y respuestas mal formadas que se reparan en ambos modos declarándolo en
`warnings` y en el trace. Cada llamada queda en `state/llm_trace.jsonl` con
modelo real, hash de prompt (system + revisión de plantillas de user), usage
y costo.

## 6. La decisión pandas vs SQL

**No la toma el LLM.** El clasificador determinista
(`core/parser/placement.py`) asigna a cada nodo uno de seis placements —
`sql_passthrough`, `sql_pushdown`, `pandas`, `hybrid`, `ambiguous`,
`utility` — y el plan lo convierte en estrategia. El traductor **copia** la
estrategia recibida; si devuelve otra, `strategy_mismatch` la rechaza.

- Con `translation.default_target: sql` (default), `WORK` es un schema
  temporal del servidor y solo la lógica procedural de un DATA step
  (`retain`, `lag`, `first.`/`last.`, `do`, arrays) baja los datos a pandas.
- La entrevista B4b cierra el circuito: un prefijo que el usuario confirma
  como BD vale igual que un LIBNAME (queda en `placement_decisions.yaml`, que
  enrich consume), y al aplicar la entrevista el índice y sus
  `placement_segments` se recalculan con esa información — con los mismos
  flags (`sql_first`) que la Fase 2. Si el usuario se corrige en un lote
  posterior, la respuesta nueva gana y todo se recomputa.
- La preferencia SQL-vs-pandas es del usuario, no del YAML: la tarjeta B4d
  (solo si hay nodos que trabajan íntegramente sobre tablas) pregunta dónde
  corre ese procesamiento, dice cuántos nodos cambian con la respuesta y
  cuántos NO (archivos/Excel, PROCs de orden, passthrough), y su decisión
  (`execution_target` en `placement_decisions.yaml`) gana sobre
  `translation.default_target`. Todo lector pasa por
  `config.effective_default_target`.
- **Las tablas temporales también son decisión del usuario.** La tarjeta
  B4d:temp-tables (solo con target SQL y datasets WORK que nacen de la base y
  se vuelven a cruzar en SQL) pregunta cómo se materializan:
  `session_sql` — tabla temporal `#tmp` en la conexión de sesión del notebook
  — o `dataframe` — `pd.read_sql` una vez y pandas de ahí en adelante, con el
  SQL posterior inlineando la fuente. La decisión (global +
  excepciones por nodo en `placement_decisions.yaml`) viaja por el plan al
  prompt de cada nodo relevante y al chequeo estático; todo lector pasa por
  `config.effective_temp_table_strategy`. Con `dataframe`, WORK vuelve a ser
  memoria del proceso para el clasificador. La causa raíz es real: sin
  decisión, el traductor materializó el mismo dataset de dos maneras en el
  mismo notebook, y 7 de 12 temporales quedaron creadas en una conexión del
  pool y consultadas en otra.
- **Un `.sas7bdat` citado por ruta también se pregunta.** `FROM
  '/sasdata/.../BD_CTSI_CIERRE.sas7bdat'` puede ser un archivo que hay que
  ingestar con pandas o una tabla que la migración de datos ya subió, y el
  código no lo dice. La tarjeta B4e (solo si el flujo cita alguno) pregunta
  cuál de las dos, y con «ya son tablas» pide la base —una para todos, con
  excepciones `archivo -> BASE` en texto libre—. La resolución
  (`dataset_file_strategy` + `dataset_file_tables` en
  `placement_decisions.yaml`) hace tres cosas: el parser deja de contar esas
  rutas como archivos (el nodo puede correr entero en la base), las tablas
  entran al catálogo de su alias en `db_connections.yaml`, y el plan las
  declara en `input_datasets`/`output_datasets` y se las pasa al prompt. El
  chequeo estático cierra el círculo: leer de disco una ruta declarada tabla
  es `dataset_file_is_table`. Sin respuesta, todo se comporta como antes
  (archivo) — una corrida vieja no cambia de significado. Como el nombre de la
  tabla sale del archivo, la tarjeta avisa cuando dos archivos distintos
  caerían en el mismo nombre y muestra la cola de ruta que los separa
  (`PreSintesis/holding_c -> TABLAS.HOLDING_C_PRE`); los que solo difieren en
  mayúsculas se avisan aparte, porque para la base son un solo nombre y
  ninguna excepción los separa.
- Un nodo MIXTO (bloques SQL y bloques pandas) viaja al traductor con su
  veredicto por bloque (`## Reparto por bloque (parser v2)` en el user): el
  corte SQL/pandas no se adivina — un bloque `sql_pushdown` corre en la BD
  aunque el resto del nodo sea pandas.
- Un libref que la entrevista no resolvió (`ambiguous`) cae a la estrategia
  de `translation.ambiguous_strategy` (default pandas — siempre ejecuta) y el
  plan declara el costo nodo por nodo en `assumptions`.
- El SQL generado usa **un solo estilo de parámetros**: el valor va
  INTERPOLADO en el string como literal controlado (`{int(ANIO)}` para
  números, `'{fuente}'` para strings) y el statement corre con
  `conn.execute(text(sql))`. Los binds `:nombre`, el `?` posicional y
  `exec_driver_sql` están prohibidos y los rechazan `forbidden_pattern` /
  `sql_paramstyle` — mezclar estilos compila y revienta recién contra la base.
- **Los valores faltantes no se traducen literales.** Un carácter faltante de
  SAS es blanco, así que `WHERE T2.COL=""` tras un OUTER JOIN captura la fila
  sin match; en SQL Server esa fila es NULL y `NULL = ''` es UNKNOWN, con lo
  que la condición descarta justo lo que el SAS incluía y la tabla sale vacía
  sin error. La regla del prompt exige `IS NULL OR = ''` (o un `NOT EXISTS`)
  y aplicarla a todas las celdas del nodo. Es una regla de traducción, no un
  chequeo estático: distinguir el lado externo de un JOIN pide parsear SQL, y
  un falso positivo acá manda a la cola humana un nodo que estaba bien — el
  que la ataja en segunda instancia es el verificador LLM.
- El código generado **nunca gestiona conexiones**: recibe un `engine` que
  el ensamblador inyecta desde `SASMIG_DB_URL` (autenticación AD integrada,
  sin credenciales en el código) y — con estrategia `session_sql` y nodos que
  usan temporales — una conexión de sesión `work_conn` (AUTOCOMMIT, espejo de
  la sesión WORK de SAS: las `#tmp` viven ahí y mueren con el kernel).
  `pyodbc` solo existe dentro del migrador y no está en la allowlist de
  imports de las traducciones. La cadena pyodbc canónica se emite como un
  bloque `config_db` legible (un atributo ODBC por línea, editable a mano) y
  el `engine` lleva `pool_pre_ping=True` + `fast_executemany=True`; el
  connection string incluye `MARS_Connection=Yes` porque `work_conn` intercala
  lecturas pandas con statements sobre `#tmp` en la misma conexión, y sin MARS
  SQL Server corta con "Connection is busy with results for another command".
- **Ningún SQL lleva bind `:param`, y el `SELECT ... INTO #x` es el motivo
  original.** pyodbc ejecuta un statement con binds vía `sp_prepexec`, y la
  `#tmp` creada ahí muere con ese scope — la celda "funciona" y la siguiente
  revienta con "Invalid object name #x". La excepción nació para ese
  statement y terminó siendo la regla: dos formas de pasar parámetros en el
  mismo notebook ERAN el bug, y con el valor puesto en el string el revisor
  lee la consulta que de verdad corrió. Los valores son macro vars del SAS
  (celda `parameters`), no input externo, así que no hay inyección que un
  bind estuviera tapando.
- Las funciones SAS **sin equivalente** en pandas/stdlib (SOUNDEX, SPEDIS)
  tienen helpers de catálogo (`_soundex`, `_spedis`, fieles a la doc oficial
  y validados contra sus ejemplos numéricos): el traductor los llama por
  nombre, el ensamblador inyecta la definición en la celda de configuración
  solo si algún nodo la usa, y el chequeo de nombres los reconoce. Nada de
  "celdas utility previas" asumidas: cualquier otra función se define en el
  propio nodo o se declara con `NotImplementedError`.
- La semántica de escritura replica al SAS: reemplazo = `DELETE FROM` sin
  WHERE + append (nunca `DROP TABLE` ni `if_exists="replace"`); acumulación =
  append con su warning. Hacerlo idempotente es una mejora M-xxx que aprueba
  el usuario, jamás decisión del traductor. Las excepciones a `replace` —y al
  `DROP TABLE`— son las tablas **sin DDL previo que preservar**: una
  **temporal** del servidor (nombre con `#`, que además usa `DROP TABLE IF
  EXISTS #x` para hacer re-ejecutable la celda) y una tabla que **el propio
  flujo crea**. Estas últimas las resuelve el plan en `created_tables`: una
  tabla de librería que ningún nodo leyó antes del que la produce con
  `CREATE TABLE lib.t AS` / `DATA lib.t` no es un insumo de la base — la arma
  el proceso en cada corrida (el caso real: `TABLAS.SIFMI`, que sale de una
  planilla de controles). Ahí `DELETE FROM` no tiene qué vaciar y revienta la
  primera corrida, así que la tabla se CREA (`if_exists="replace"`, o
  `DROP TABLE IF EXISTS` + `SELECT ... INTO` si el dato ya está en la base) y
  el SQL que el SAS corre después va contra la tabla creada, en el mismo
  orden. El veredicto no sale del catálogo de `db_connections.yaml`: ese se
  arma con los librefs que el código nombra, así que una tabla creada por el
  flujo figura ahí igual que una que existe de verdad.
- El `#` va literal en el SQL; el único nombre de tabla interpolado que el
  chequeo de `DROP TABLE` acepta es una variable que un loop de la misma
  celda recorre sobre literales `#` — la traducción del `drop table a, b, c`
  de PROC SQL. Todo SQL que nombra una `#`
  corre por `work_conn`; usar `engine` ahí es el chequeo
  `temp_table_wrong_conn` (una `#tmp` no sobrevive el cambio de conexión del
  pool). El acumulado (append) con la fuente en una `#tmp` es server-side —
  `INSERT INTO base (cols) SELECT cols FROM #tmp` por `work_conn`, con la
  lista de columnas explícita — nunca un round-trip por pandas
  (`pd.read_sql` + `to_sql(append)`) solo para reinyectar lo que ya está en
  la base.
- El SQL con parámetros corre por el `execute` de una conexión que la celda
  abre — nunca por `params=` de `pd.read_sql`, que además de reintroducir los
  binds toma otra conexión del pool y saca la lectura de la sesión del SQL de
  alrededor (el mismo agujero por el que una `#tmp` creada con `engine` no
  sobrevive). La forma es `sql = f"... WHERE AÑO = {int(ANIO)}"` + `with
  engine.connect() as conn:` + `res = conn.execute(text(sql))` +
  `pd.DataFrame(res.fetchall(), columns=list(res.keys()))`; una lectura SIN
  parámetros sigue siendo `pd.read_sql(text(sql), engine)`. Mezclar estilos
  —`:param`, `?` posicional, `exec_driver_sql`, `params=`— es
  `forbidden_pattern` / `sql_paramstyle`.
- Las tablas de la base son las del catálogo de `db_connections.yaml` más las
  que el plan declara como salida. Nombrar `ALIAS.OTRA_COSA` es `unknown_table`
  y vuelve al modelo: un dataset WORK que dejó otro nodo está en memoria o en
  una `#tmp`, y el SQL que lo trata como tabla permanente falla recién contra
  la base. El chequeo se calla cuando el nombre lo arma una macro var, tanto
  pegada al literal (`ALIAS.dbo.BD_R{ANIO}`) como en lugar del nombre entero
  (`ALIAS.dbo.{tabla}`): no hay con qué validarlo de antemano.

## 7. Ejecución y validación numérica

La fase 7 son tres sub-nodos: **verify** (¿existen las tablas destino?),
**authorize** (la pausa sagrada — el default recomendado es NO ejecutar) y
**execute+validate**. La ejecución usa `nbclient`, reescribe los notebooks
con sus outputs como evidencia y es idempotente por hash del código: un
notebook ya PASS con el mismo código se saltea (protección contra
re-escrituras a la base tras un corte). La cascada compara las tablas
generadas contra las referencias de `input/data/`; los FAIL van al
diagnóstico LLM (`mismatch_diagnosis`), que clasifica por causa probable
(encoding, rounding, null_semantics, collation, row_order, type_coercion,
missing_transform, unknown) y propone el fix concreto.

## 8. Recuperación y lotes

Tres niveles, del más suave al más drástico:

- **`resume`** — continúa el checkpoint: retoma la entrevista en la misma
  pregunta, re-evalúa un gate bloqueado (tras resolver los `needs_human` o
  corregir el artefacto) o abre el lote siguiente si el anterior cerró.
- **`rewind --phase N`** — mueve el punto de ejecución sin borrar `state/`;
  avisa qué artefactos ganados va a retomar la fase; `--fresh` los descarta y
  `-n <id>` acota a nodos puntuales. Respalda el checkpoint en `.bak`.
- **`reset`** — borra todo lo derivado, con confirmación que nombra las
  decisiones que habrá que volver a contestar.

**Lotes**: la entrevista pregunta qué Process Flows se traducen AHORA; el
resto queda **diferido** y `resume` abre el lote siguiente. El plan sigue
cubriendo el proyecto entero (la numeración `NB-NN` no se mueve), la
auditoría distingue diferido de excluido, y las mejoras de flujos diferidos
vuelven a ofrecerse cuando su flujo entra.

La cola **`needs_human`** (`state/needs_human.yaml`) es el sustituto del
silencio: cada item lleva fase, tarea, nodo, motivo y detalle; bloquea el
gate de su fase hasta marcarse `resolved: true`. Motivos frecuentes:
`static_check_failed`, `incomplete_translation`, `node_code_too_large`,
`node_budget_exhausted`, `api_error`, `output_truncated`, `refusal`,
`batches_unreadable`.

## 9. El CLI de referencia

| Comando | Qué hace |
|---|---|
| `init` | Scaffolding del workspace + config recomendada según credencial disponible |
| `doctor` | Preflight sin red: workspace, config, credencial, extras, referencias prometidas, entorno destino |
| `run` | La corrida completa; `--stub` (sin LLM), `--answers-file`, `--yes`; confirma si ya hay una migración en curso |
| `resume` / `rewind` / `reset` | Recuperación (§8) |
| `status` | El tablero: fases, gate bloqueado, needs_human, lotes, costo (con % de cache), confianza, tarjeta pendiente y **siempre** un «Próximo paso». Declara los artefactos ilegibles. `--json` para scripts |
| `decisions` | Todo lo ya decidido, en una pantalla |
| `answers-template` | El esqueleto del guion de respuestas de este workspace |
| `iterate` | Fase 9: re-traducir nodos puntuales y re-validar |
| `serve` | El servidor MCP por stdio |

Salida estable para scripts: `0` ok · `1` bloqueado · `2` uso/entorno ·
`130` interrumpido.

## 10. El servidor MCP

`sas-migrator serve` expone la migración como tools MCP (stdio):
`start_migration`, `status`, `get_pending_question`, `answer`,
`approve_plan`, `authorize_execution`, `iterate`. Son un espejo 1:1 de
`MigrationSession` — la MISMA capa que usa el CLI (ADR-0005): un solo camino
de código, dos superficies. El proyecto **no consume** servidores MCP.

## 11. Configuración (`project_config.yaml`)

Todas las claves del schema (los defaults del schema son la configuración
recomendada que escribe `init`). Un typo en cualquier clave es un error al
cargar, nunca un default silencioso.

**`llm:`** — `provider` (solo `foundry`: la API directa de Anthropic salió
del proyecto), `model`, `models_by_task`,
`thinking`, `thinking_by_task`, `effort`, `effort_by_task`, `max_workers`,
`max_tokens`, `max_tokens_by_task`, `max_validation_retries`, `cache_ttl`
(1h | 5m), `max_transport_retries`, `max_calls_per_node`,
`escalation_by_task`, `analysis_excerpt_chars`, `analysis_total_chars`,
`stream_threshold_tokens`, `structured_mode` (auto | native | tool),
`foundry_resource`, `max_run_cost_usd`, `prices`.

**`translation:`** — `allowed_imports` (lista blanca del chequeo estático),
`verify` (off | low | all), `cell_logging`, `default_target` (sql | pandas),
`temp_table_strategy` (session_sql | dataframe; la entrevista B4d gana),
`dataset_file_strategy` (db_table | file: qué es un `.sas7bdat` citado por
ruta; es la recomendación que ofrece la tarjeta B4e, y la respuesta manda),
`max_code_chars`, `max_retries`, `max_deps_in_context`, `ambiguous_strategy`
(pandas | hybrid | sql_pushdown), `data_root` (carpeta del workspace a la que
se reescriben las rutas absolutas del SAS; default `data`).

**`db:`** — `default_server`, `default_port`, `default_driver`,
`trust_server_certificate`, `connection_url`.

**`run:`** — `macro_params` (valores de las macro vars; la entrevista B4
gana).

**`parser:`** — `extra_db_engines`, `ignore_db_engines`.

**`audit:`** — `env_secret_markers`, `runtime_df_checks`.

Las credenciales **nunca** van en este archivo: `ANTHROPIC_FOUNDRY_API_KEY`
por entorno o `.env`. `foundry_resource` sí, que es infraestructura.

## 12. Límites conocidos

- La calidad de traducción fuera de los evals grabados solo se mide en el
  harness nightly opt-in con un `.egp` real (los desvíos van a un backlog, no
  rompen el build).
- El e2e de base de datos corre contra sqlite; SQL Server real es opt-in
  (LocalDB).
- La estimación de costo previa a la corrida no existe: el costo se ve en
  `status` a medida que se gasta (el presupuesto global corta antes de
  excederse).
- Un nodo cuyo bloque PROC/DATA indivisible supera `translation.max_code_chars`
  requiere partirse a mano en el `.egp`.
- La entrevista no tiene «volver atrás» en vivo: corregir una respuesta es
  `rewind --phase 4` (re-pregunta todo; `answers-template` + `--answers-file`
  lo hace barato).

---

Mantenimiento de este documento: cambio visible para el usuario → entrada en
`CHANGELOG.md` **y** la sección correspondiente de este archivo, en el mismo
commit. `tests/unit/test_docs_drift.py` vigila que las tareas LLM, los
prompts, las claves de config y los ADRs citados sigan siendo los reales.
