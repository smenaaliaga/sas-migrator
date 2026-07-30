# Changelog

Cambios visibles para quien usa `sas-migrator`. Formato basado en
[Keep a Changelog](https://keepachangelog.com/es/1.1.0/); versionado
[PEP 440](https://peps.python.org/pep-0440/) (`2.0.0a1` = alpha 1 de la 2.0.0).

Regla: aquí entran solo cambios que le importan al usuario del CLI —
comandos, flags, comportamiento, formatos de salida, fixes. Los refactors
internos viven en los commits y las decisiones en `docs/adr/`.

## [Unreleased]

### Added
- El `PROC IMPORT` viaja entero al traductor. Antes solo se extraía la ruta del `DATAFILE=`: de qué hoja leer, en qué formato y con qué encabezados quedaba en el código, y el modelo tenía que deducirlo del SAS crudo. Ahora `DBMS=`, `SHEET=`, `RANGE=`, `GETNAMES=` y `DATAROW=` se leen en el análisis, quedan en `nodes_index.json` y llegan al traductor como dato, no como conjetura — un `SHEET="TCONS"` se convierte en `sheet_name="TCONS"` y no en la primera hoja del libro.
- Los `.xlsb` (Excel binario) cuentan como archivos de datos: se perfilan en la fase 3 y se leen con `engine="pyxlsb"`, que pandas no infiere solo. Eran el formato de todos los libros que importaba una migración real y quedaban afuera sin que nadie lo dijera.
- La entrevista acepta «Es un archivo Excel» al preguntar por un prefijo sin confirmar. Para el destino del nodo es lo mismo que una ruta de archivos —ninguno es una base de datos—, pero la respuesta queda escrita en `placement_decisions.yaml` y el traductor recibe la lista: esas tablas son hojas de un libro y se leen con `pd.read_excel`, no con una conexión.
- Las consultas de inspección que se migran van a un notebook propio (`NB-NN_consultas_inspeccion.ipynb`) en vez de repartirse por los notebooks de sus flujos: no alimentan a nadie, así que mezclarlas con la cadena de producción solo agrega ruido. Va al final, para no correr la numeración del resto, y por eso `run_all` lo ejecuta último. Se quedan en el notebook de su flujo las que leen alguna tabla `WORK`: esa tabla muere con el notebook que la creó, y moverlas las rompería.

### Changed
- Las consultas de inspección de Enterprise Guide se deciden en UNA pregunta y no en una por consulta. En una migración real eran 28 preguntas idénticas seguidas, con el mismo default, sobre nodos que el análisis ya había probado que no alimentan a nadie. Ahora se elige entre excluirlas todas, migrarlas todas o revisarlas de a una; recién esa tercera opción abre una tarjeta por consulta con su SQL. Es el mismo criterio que ya seguía el bloque de base de datos: preguntar por causa raíz y no por nodo afectado.
- Revisando de a una, cada respuesta queda guardada apenas se contesta. Antes las N preguntas viajaban en una sola tarjeta y no se guardaba nada hasta terminarlas todas: un Ctrl-C en la pregunta 20 tiraba las 19 anteriores, aunque el mensaje prometiera retomar donde estabas.
- Los flujos se eligen por su nombre: `Salidas Gobierno (12 nodos) · ProcessFlowContainer-8iloVuuXSe8CJiAb` en vez de arrancar por el id. El id del `.egp` es el único identificador estable, así que no se oculta, pero es ruido para decidir y estaba ocupando el lugar donde se lee.
- La pregunta de alcance ya no repite la lista de flujos como evidencia: cada flujo viene en las opciones con su nombre y su conteo, y leer dos veces lo mismo no informa más. La evidencia ahora dice dónde está el detalle (`flow_summary.json`).

### Fixed
- Lo que está entre comillas tampoco declara un libref. Es el mismo problema que los comentarios, un nivel más abajo: un string es dato y puede parecerse a cualquier sintaxis sin serlo. En una migración real el hostname del file server —`SERVER_NAME="SRVSPCFILES.BCCH.LOCAL"`, copiado en 8 nodos— calzaba el patrón `LIBREF.TABLA`, y la entrevista preguntaba si el dominio corporativo `BCCH` era una base de datos; el nombre de un archivo exportado (`…\s50_p_d.xlsb`) hacía lo mismo con `S50_P_D`. Ahora los detectores de sintaxis —`LIBREF.TABLA`, `LIBNAME`, `CONNECT TO`— leen el código sin comentarios ni strings, y las 11 tarjetas de esa migración quedaron en 9. Los detectores que necesitan el texto citado siguen viéndolo entero: la URL de un `PROC HTTP`, la ruta de un `PROC IMPORT`, las rutas y credenciales hardcodeadas que reporta el análisis, y las macro variables —`"&Password_PASSWORD"` sigue contando como macro, porque en SAS las comillas dobles la resuelven.
- Lo que está comentado en el SAS ya no cuenta como código. Todo lo que el análisis detecta leyendo el fuente —librefs y tablas, LIBNAME, macro variables, números mágicos, code smells, constructs, hosts HTTP, tablas de destino de la auditoría— ignora los comentarios `/* … */` y `* … ;`. Un comentario es prosa y puede parecerse a cualquier cosa: en una migración real las secciones estaban numeradas en romanos (`/*IIi.PROPONE CLASIFICACIONES…*/`) y eso calzaba el patrón `LIBREF.TABLA`, así que la entrevista terminaba preguntando si los «prefijos» `II`, `III` y `IV` eran bases de datos o rutas de archivos. Los comentarios siguen viajando enteros al código que se traduce: se ignoran para detectar, no se borran.
- Un nodo cuyo código no viene en el `.egp` ya no se presenta como una tarea nativa de Enterprise Guide, ni recomienda traducirlo a mano. Son dos casos distintos bajo la misma pantalla: la tarea nativa (un asistente point-and-click) esconde su lógica en la configuración y describirla recupera un paso real; un `CodeTask` declarado en `project.xml` cuyo `code.sas` no está en el ZIP está vacío en el origen, y apretar Enter comprometía al usuario a describir de memoria un nodo que no ejecutó nada. Ahora el segundo caso se titula «Nodo sin código en el .egp», su evidencia dice qué fuente faltó (el `code.sas`, o el SQL de la consulta que tampoco se pudo recuperar del log de la última corrida) y el default es excluirlo. En la migración que lo motivó eran 3 de 4 tarjetas.
- El `.gitkeep` de `input/data/` ya no llega a la entrevista. Ese marcador lo escribe `init` para que la estructura de carpetas sobreviva un commit; la fase 3 lo perfilaba como si fuera un dato de la migración, así que aparecía en `file_mapping.json` con confianza 0.0 y había que confirmarlo, o leer por qué se descartó. Ahora la fase 3 perfila solo archivos de datos (`.csv`, `.xlsx`, `.xls`, `.parquet`, `.tsv`, `.txt`) — el mismo criterio que ya usaba el profiler por línea de comandos —, y de paso quedan fuera los `~$…` que Excel deja mientras tenés el archivo abierto.
- La entrevista no pregunta por archivos que el matcher ya resolvió: los que marcó `needs_confirmation: false` no se ofrecen a confirmar como si fueran datos migrables dudosos. Tampoco desaparecen: quedan como evidencia de «¿falta algún archivo de entrada?», que es justo la pregunta que puede desmentirlo.

## [2.0.0a2] - 2026-07-29

### Added
- `sas-migrator init` crea el workspace de una migración: `input/{egp,data,docs}`, `state/`, `output/`, un `project_config.yaml` comentado, `.env.example` y un `.gitignore`. Con `--egp <ruta>` copia además el proyecto a `input/egp/`. Armarlo era 100% a mano y el único hint que había —«copiá `project_config.example.yaml`»— era imposible de seguir con el comando instalado global: ese archivo vivía en la raíz del repo y no viajaba en el wheel. Ahora el template va dentro del paquete. No pisa nada (lo que ya existe se reporta y se deja igual) y no escribe `.env`: la credencial la pone el usuario.
- `init` escribe el proveedor de LLM que la máquina puede usar, mirando qué credencial hay a mano (`ANTHROPIC_API_KEY` o `ANTHROPIC_FOUNDRY_API_KEY`, en el entorno o en cualquiera de los `.env`), y copia el recurso de Azure si `ANTHROPIC_FOUNDRY_RESOURCE` está declarado. Con una sola key de Foundry en la máquina, cada workspace nuevo nacía con `provider: anthropic` y `doctor` lo bloqueaba de entrada — por una credencial que el usuario sí tenía, para el otro backend. Sin credencial a la vista no se adivina nada.
- El `project_config.yaml` que escribe `init` viene con la configuración de LLM recomendada en vez de un solo modelo para todo: un modelo base barato y el fuerte reservado para traducción, verificación y diagnóstico, con su tope de salida, razonamiento y esfuerzo por tarea. El default anterior era el anti-patrón que el propio archivo desaconsejaba, y su `max_tokens` quedaba justo en el borde donde una traducción grande se corta por `max_tokens` y va a la cola humana. El archivo además queda ordenado por urgencia —primero lo que bloquea una corrida— y los ajustes que casi nadie toca van comentados con su default, en vez de mezclados con lo que hay que completar.
- La traducción muestra progreso por nodo: anuncia el arranque (`→ [3/27] CodeTask-x …`) y el cierre con su duración y el acumulado (`✔ [3/27] CodeTask-x: ok · 94s · 3/27 listos`). Un nodo grande son varios minutos: avisar solo al terminar dejaba la consola muda todo ese rato.
- Cada notebook dice de qué Process Flow del .egp salió, con su nombre y su id. El nombre del archivo es posicional (`NB-NN_<slug>`): si cambia el alcance, la numeración corre y saber qué flujo era un notebook obligaba a cruzar artefactos a mano.
- Una traducción que cubre una fracción del nodo se rechaza en vez de aceptarse: se compara qué tablas crea el SAS contra cuáles nombra el Python, y si faltan demasiadas el nodo se reintenta con la lista de faltantes y, si no se recupera, va a needs_human como `incomplete_translation`. Antes un nodo de 152 KB de SAS traducido al 3% pasaba todos los chequeos y llegaba al notebook: parsea, no tiene patrones prohibidos, los imports resuelven.
- Aunque el nodo pase, las tablas de salida que no aparecen en la traducción quedan anotadas en sus `warnings` y en la auditoría: 65 de 66 ya no pasa en silencio.
- `translation.default_target` en `project_config.yaml` elige dónde corre el procesamiento por default: `sql` (nuevo default) o `pandas` (comportamiento anterior). Con `sql`, `WORK` es un schema temporal del servidor —una tabla temp, no memoria del proceso— así que mezclar tablas de la base con datasets `WORK` ya no obliga a bajar los datos al cliente, y solo la lógica *procedural* de un DATA step (`retain`, `lag`, `first.`/`last.`, `do`, arrays) lo hace. En una migración real de 84 nodos, 49 pasan a resolverse en la base y ninguno queda en pandas puro; antes eran 0 y 19. Se puede volver a `pandas` por proyecto para flujos que de verdad trabajan sobre `.sas7bdat` en disco.
- `llm.thinking` y `llm.effort` en `project_config.yaml`, con su variante por tarea (`thinking_by_task` / `effort_by_task`) como el resto de las opciones del LLM. Ausentes no se mandan y rige el default del modelo — que no es el mismo entre familias: hasta ahora cambiar `model` de Haiku a Sonnet activaba el razonamiento sin que nada lo dijera. Un valor inválido falla al cargar la config, no en la primera llamada.

### Changed
- `doctor` dice qué macro vars necesita ESTE `.egp` en vez de avisar que `run.macro_params` está vacío: `vacío — el .egp usa ANIO, C_WTW, Codigo, Cuenta, TRIM…`. Ya venía sabiéndolas desde la fase 2 —son las que suben a la celda `parameters` de cada notebook— y no las decía, así que completarlas obligaba a cruzar artefactos a mano. Con algunas declaradas, reclama solo las que faltan; las credenciales quedan fuera, que su lugar es `os.environ` y no un archivo que se commitea.
- `doctor` mide el entorno de ejecución contra `output/requirements.txt` —lo que los notebooks importan de verdad— y no contra `translation.allowed_imports`, que es una lista blanca de permisos. Todo workspace nuevo nacía advirtiendo que faltaban matplotlib, pyreadstat y scipy antes de que existiera una sola traducción, y en una migración real mandaba a instalar scipy, que ningún notebook usaba. Antes de ensamblar no hay contrato que verificar y el chequeo lo dice.
- El lugar donde corre cada nodo se decide bloque por bloque, no de una vez para todo el nodo. Un nodo que ingesta un `.sas7bdat` en su primer `PROC SQL` y después le hace treinta `UPDATE` a una tabla del servidor ya no se traduce entero a pandas: la ingesta va con pandas —ningún servidor SQL sabe leer ese formato— y los `UPDATE` se quedan siendo `UPDATE`. En el nodo que motivó el cambio, 76 de 83 bloques pasan a resolverse en la base; antes el nodo completo bajaba la tabla a memoria y sus `UPDATE` terminaban como asignaciones sobre un DataFrame. `nodes_index.json` trae el detalle en `placement_segments`.
- Los PROC cuyo resultado es un *orden* de filas (`sort`, `rank`, `transpose`) se quedan en pandas incluso con `default_target: sql`: una tabla SQL no tiene orden, así que materializar un `ORDER BY` no garantiza que el consumidor lea en ese orden — y el DATA step siguiente procesa BY-grupos confiando en eso.
- Un nodo que falla un chequeo estático ya no desaparece del notebook: se emite igual, precedido de un aviso con el chequeo que falló, la confianza del traductor, el veredicto del verificador y los supuestos que tomó. Antes se descartaba en silencio y el `.ipynb` no dejaba ver que faltaba nada — en una corrida real 55 de 72 nodos traducidos (8 h 53 min de LLM) terminaron en 7 notebooks que eran título e imports. El notebook puede romper al ejecutar; eso se ve, un notebook incompleto no. Los dos casos que no se pueden emitir tal cual (no parsea, o vino vacío) dejan el código original en el aviso y una celda que levanta `NotImplementedError`.
- Cada nodo del notebook lleva su etiqueta de confianza, el veredicto del verificador y el construct SAS del que salió. Eso se venía guardando en `state/` desde siempre y nunca llegaba al notebook, que es donde el revisor mira.
- Si la entrevista confirma librefs como base de datos, se escribe `state/db_connections.yaml` aunque la pregunta de "¿conectar el resultado?" haya quedado en no; las conexiones así deducidas quedan marcadas `assumed: true`. Las dos preguntas son independientes y esa contradicción es alcanzable: sin el archivo, los notebooks no definían `engine` y todo nodo que lo usara se caía.
- El `engine` del notebook cae a la conexión por defecto del proyecto cuando nadie exporta `SASMIG_DB_URL`, con el supuesto anotado en la celda, en vez de morir con `KeyError` en la primera celda. Y si el plan aprobado manda a algún nodo a empujar SQL, el notebook define `engine` aunque la entrevista no haya dejado conexiones.
- `run` anuncia «corrida de migración» en vez de «modo REAL»: el modo por defecto no necesita jerga.
- El análisis (fase 2) muestra progreso por Process Flow con el mismo formato que la traducción, y respeta `llm.max_workers` en vez de ir siempre de a uno. Eran varios minutos de consola muda: lo único que se veía terminar era el analizador determinista, que no llama al LLM. Lo que queda en disco no depende del número de workers.
- El log de una corrida marca cada fase: `▶ Fase N · <nombre>` al arrancar y `✅ Fase N completada` al pasar el gate, con el detalle indentado adentro. El cierre lo emite el gate en el momento — antes lo imprimía el cliente al recibir el resultado, y como una llamada encadena varias fases, el ✅ de una salía después del arranque de la siguiente.
- Cada tarea que usa el LLM declara con qué se está llamando la primera vez que corre: `LLM · translation: claude-sonnet-5 · max_tokens 128,000 · thinking adaptive · effort xhigh`. Sale de las mismas variables que viajan en el request, así que no puede quedar desactualizado, y cubre las siete tareas sin que ninguna tenga que acordarse de anunciarse.
- El cierre de fase informa el gasto acumulado de la corrida (llamadas, tokens de entrada y salida, costo estimado) cuando cambió desde el gate anterior. Hasta ahora eso solo se veía corriendo `status` después.
- La fase 2 resume en dos líneas en vez de narrar cada paso del parser. Se van los «Cargando…», el banner de ANÁLISIS COMPLETADO que repetía lo ya dicho, y el tamaño en KB de cada índice; queda lo accionable, incluidos los librefs que faltan confirmar. Los JSON de resumen del ledger y de la auditoría dejan de salir por consola dentro de una corrida: son la interfaz de máquina de esos scripts y siguen saliendo cuando se los invoca sueltos.
- Los nodos grandes se parten en tramos de 40 KB de SAS en vez de 120 KB. El techo no lo fijaba la ventana de contexto sino la resistencia del modelo: entraba entero en el prompt y devolvía una traducción abreviada, que ningún `stop_reason` reporta. Un tramo más chico es una tarea que el modelo sí termina.
- Interpolar el NOMBRE de una tabla en un SQL ahora está permitido (`f"... FROM TABLAS.BD_R{ANIO}{TRIM}"`) y solo se rechaza el VALOR interpolado. La regla anterior era insatisfacible para los nodos donde el SAS arma el nombre con una macro var, y el modelo la esquivaba escribiendo el mismo string sin la `f` — que pasaba el chequeo y mandaba las llaves literales a la base. Esa forma ahora también se detecta.

### Fixed
- Un dataset SAS referenciado por ruta entre comillas (`FROM '/sasdata/.../BD_CIERRE.sas7bdat'`) ahora se ve: era una dependencia de archivo que no llegaba a lineage ni al preflight, así que nada avisaba que el flujo necesitaba ese archivo. En una migración real había 35.
- `PROC DATASETS; append base=... data=...;` declara su tabla destino y su fuente. El `APPEND` va en un statement propio y no lo miraba nadie: 1188 acumulaciones de una migración real —el patrón canónico de escritura de ese flujo— eran invisibles para el linaje.
- `ALTER TABLE` cuenta como escritura a la tabla. Un bloque `PROC SQL; alter table tablas.T add PROC CHAR; QUIT;` no declaraba ninguna referencia a datos y se clasificaba como utilitario, y por eso la traducción agregaba la columna al DataFrame en vez de a la tabla — el `to_sql` posterior fallaba si la tabla real no la tenía.
- Un item de `needs_human` cuyo nodo se arregló sale de la cola en vez de bloquear el gate para siempre. Registrar era un upsert —actualizaba lo que seguía fallando— pero nada cerraba lo que dejó de fallar: una corrida que arreglaba 55 nodos los dejaba igual como pendientes, y el único camino era editar el YAML a mano. Se cierra solo lo que la corrida volvió a mirar y salió bien; un nodo que ni se intentó sigue pendiente.
- Una corrida en la que el verificador pide revisar algún nodo ya no rompe el gate de la fase 6: la auditoría emitía una categoría de hallazgo que su propio esquema no aceptaba, así que el artefacto quedaba inválido. Con 16 pedidos de revisión, la fase entera quedaba bloqueada por algo que ni siquiera era un problema del código traducido.
- Las heurísticas semánticas de la auditoría se aplican solo al código de los notebooks, no al texto de los títulos y avisos: un aviso que menciona «PROC COMPARE» ya no cuenta como si el Python hubiera traducido la comparación.
- Conexión externa con SDK ya se puede responder: «2 bcchapi» en una línea vale, y responder solo el paquete tras el aviso completa la elección en vez de degradarla en silencio a replicar con requests.
- El tic `ANIO = ANIO` del traductor se cura solo (y queda declarado en warnings) en vez de quemar reintentos y caer a needs_human — era el 65% de los rechazos de una corrida real.
- Una lista devuelta como string JSON (`cells='["..."]'`) se repara en el acto en vez de agotar los reintentos de validación con el mismo error.
- Un campo que arranca como JSON y termina en sintaxis XML de tool call (`'{"sas_construct": …}</parameter><parameter name="confidence">low'`) también se repara: se lee el primer valor JSON completo y se descarta la cola. El modelo se cambia de sintaxis a mitad de una respuesta y se traga los campos que seguían; antes eso mandaba el nodo entero a needs_human por un glitch de serialización.
- La consola deja de inundarse con `SyntaxWarning: invalid escape sequence` del código traducido: una regex en string no-raw disparaba tres advertencias por cada pasada de parseo y ahogaba el progreso por nodo. El notebook conserva el literal, así que la advertencia reaparece al ejecutarlo — cuando sí se puede hacer algo.
- `rewind --phase N` repetido vuelve a ejecutar la fase: sobre un historial ya rebobinado antes, rebobinar no corría nada y devolvía el bloqueo anterior como si la fase se hubiera rehecho.
- Un `max_tokens` grande (>16000) ya no hace fallar todos los nodos al instante: el SDK veta requests no-streaming largos y ahora ese camino usa streaming; si el veto llegara igual, se reporta como bug accionable en vez de `validation_retries_exhausted`.
- Un nodo traducido bien ya no se descarta del notebook por dos falsos positivos del chequeo de nombres sin definir: un `for i, (name, group) in ...` dentro de una función, y el patrón `if 'x' in locals():` con el que la traducción consume un DataFrame que puede venir de otro nodo. En una corrida real esto tiró 4 nodos válidos, entre ellos el que inicializa la tabla base de todo el flujo.

## [2.0.0a1] - 2026-07-28

### Added
- Comando `doctor`: chequea entorno, credenciales y peculiaridades del proveedor LLM antes de gastar tokens.
- Comando `reset`: empezar de cero sin borrar a mano lo que no se puede regenerar.
- Rewind: rehacer una fase descarta los resume pendientes en vez de reanudar sobre estado viejo.
- Verificador LLM: un segundo par de ojos sobre cada traducción antes de aceptarla.
- Presupuesto de corrida: el gasto en tokens tiene acumulado visible y tope configurable; los descartes quedan registrados con motivo (ADR-0010).
- Modelo LLM configurable por tarea; backend Claude vía Foundry se elige por config y la credencial por entorno.
- Traducción en paralelo: los nodos ya no se traducen de a uno en fila.
- Query Builder: el SQL que EG generó sobrevive en el log de ejecución.
- Las macro vars van a la celda de parámetros: el período no se congela en el código traducido.
- Logging liviano por celda en los notebooks generados.
- `docs/ARQUITECTURA.md`: el sistema explicado de lo general a cada archivo.

### Changed
- El config rechaza claves desconocidas con nombre y apellido, en vez de ignorarlas.
- Las conexiones externas por HTTP se preguntan al usuario, no se adivinan.
- Entrevista: las preguntas van de a una; las 7 consultas de EG son una decisión repetida, no siete entrevistas.
- Fase 7 dividida en tres sub-nodos y fase 9 reanudable: un interrupt ya no obliga a re-correr trabajo hecho.
- Los gates son predicados puros: el gate 6 ya no ejecuta la auditoría como efecto secundario.
- La allowlist de imports es un contrato declarado, no el azar del venv.
- El split de nodos grandes usa el tokenizador, no regex sobre el crudo.
- Retry con memoria: una ronda de corrección con fallas completas, no cuatro rondas ciegas.
- El código SAS se guarda como array de líneas en los artefactos, no como string ilegible.
- Dependencias con piso verificado y techo de major en `pyproject.toml`.

### Fixed
- Un `529 Overloaded` del proveedor ya no tira abajo una fase de horas.
- El SAS ya no se trunca en silencio (producía traducciones que cubrían el 13% del nodo); los prompts nunca mandan JSON roto.
- El `.env` del repo no se leía desde otro cwd y el error no lo decía; la credencial del comando global ya no depende del cwd.
- Un kill a mitad de escritura ya no deja artefactos truncados; un artefacto ilegible bloquea el gate con motivo en vez de crashearlo.
- Re-ejecutar una fase ya no duplica la cola `needs_human`.
- Un hueco en los datos ya no se rellena en silencio entregando números equivocados.
- El cliente LLM reporta usage fresco y truncado visible, con tope por tarea.
- Los ejemplos del README no corrían: el workspace es opción, no posicional; migrar no exige flag.

## [2.0.0a0] - 2026-07-26

Línea base de la v2: pipeline completo de migración SAS EG → Python
(etapas 0–6 del plan canónico) — parser de .egp, grafo LangGraph con
checkpoints y gates, traducción LLM con cascada de validación, harness
de integración con .egp reales y eval set recorded.
