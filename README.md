# sas-migrator v2

Migrador de proyectos SAS Enterprise Guide (`.egp`) a Python, orquestado con LangGraph. Reingeniería de la version 1.

## Instalación

```bash
python -m venv .venv
.venv\Scripts\python.exe -m pip install -e ".[dev,graph,cli,mcp,db,notebook,llm]"
```

El extra `llm` trae el SDK de Anthropic, que es también el cliente de Azure AI
Foundry (`AnthropicFoundry`): solo hace falta para corridas reales; los tests y
el modo stub no lo usan.

### Dejar `sas-migrator` a mano

`pip install -e` deja el ejecutable en `.venv\Scripts\sas-migrator.exe`, que
solo está en el PATH con el venv activo. Tres formas, de más simple a más
cómoda:

```powershell
# 1. Activar el venv (por sesión de terminal)
D:\Projects\sas-migrator-v2\.venv\Scripts\Activate.ps1
sas-migrator --help

# 2. Sin activar nada: ruta completa al exe (sirve en scripts y tareas)
D:\Projects\sas-migrator-v2\.venv\Scripts\sas-migrator.exe --help

# 3. Global y aislado, disponible desde cualquier carpeta (recomendado)
python -m pip install --user pipx
python -m pipx install --editable "D:\Projects\sas-migrator-v2[graph,cli,mcp,db,notebook,llm]"
```

`python -m pipx`, no `pipx` a secas: `pip install --user` deja el ejecutable en
`...\Roaming\Python\Python3xx\Scripts`, que no suele estar en el PATH. Como
módulo funciona igual. (`python -m pipx ensurepath` lo agrega, pero para esto
no hace falta: el comando instalado va a `~\.local\bin`, que pipx sí pone en el
PATH.)

`--editable` mantiene el comando apuntando al repo: `git pull` y el comando
queda actualizado, sin reinstalar. Solo hay que reinstalar si cambian los entry
points de `pyproject.toml` — o los extras que querés instalados.

El workspace por defecto es el directorio actual, así que con el comando en el
PATH lo habitual es pararse en la migración y omitir `--workspace`:

```powershell
sas-migrator init -w D:\Migraciones\mi_proyecto --egp C:\ruta\proyecto.egp
cd D:\Migraciones\mi_proyecto
sas-migrator doctor
sas-migrator run
sas-migrator status
```

### Credenciales

El backend es **Azure AI Foundry**, y la credencial viene del entorno — nunca
de `project_config.yaml`, que se commitea. Son dos variables:

| Variable | Qué es |
|---|---|
| `ANTHROPIC_FOUNDRY_API_KEY` | La key del recurso: portal de Azure → recurso de AI Foundry → *Keys and Endpoint*. Secreta. |
| `ANTHROPIC_FOUNDRY_RESOURCE` | El `<resource>` de `https://<resource>.services.ai.azure.com`. No es secreto: puede ir en `llm.foundry_resource` de la config. |

**Global, una vez por máquina** — y sí, es un archivo: `~/.sas-migrator/.env`
(en Windows, `C:\Users\<vos>\.sas-migrator\.env`). No hay keyring ni registro,
es un `.env` común; se lee desde cualquier carpeta, así que no hay que
duplicarlo por migración:

```powershell
mkdir "$HOME\.sas-migrator" -Force
@"
ANTHROPIC_FOUNDRY_API_KEY=<tu-key>
ANTHROPIC_FOUNDRY_RESOURCE=<tu-recurso>
"@ | Out-File "$HOME\.sas-migrator\.env" -Encoding utf8
```

Si preferís que la key no viva en ningún archivo, una variable de usuario de
Windows (`setx ANTHROPIC_FOUNDRY_API_KEY "<tu-key>"`, efectiva en la terminal
siguiente) también es global y le gana a todos los `.env`.

**Por migración**, si un proyecto usa otra cuenta: `init` deja un
`.env.example` en el workspace; copiarlo a `<workspace>/.env` y completarlo.
Pisa a la credencial global.

Gana el primero que defina la variable: entorno del proceso →
`<workspace>/.env` → el primer `.env` subiendo desde el directorio actual
(sirve trabajando dentro del repo) → `~/.sas-migrator/.env`.

Si falta la credencial, el error lista los `.env` que se consultaron y si
existían — no hay que adivinar cuál se leyó. `sas-migrator doctor` lo dice antes
de arrancar, no en la fase 2.

Una corrida real además necesita `db.default_server` en la config (lo usa la
fase 7 para `verify_tables`) y referencias en `input/data/`.

## Estructura del workspace

La escribe `sas-migrator init` (ver más abajo); armarla a mano también sirve:

```
mi_migracion/
├── project_config.yaml      # config del proyecto, comentada para completar
├── .env.example             # → copiar a .env con la credencial
├── .gitignore               # state/ y output/ son derivados: no se versionan
├── input/
│   ├── egp/proyecto.egp     # el .egp a migrar
│   ├── data/*.csv           # referencias SAS (ground truth de la cascada)
│   └── docs/                # documentación de negocio opcional
├── state/                   # artefactos por fase (los escribe el runtime)
└── output/                  # notebooks generados
```

El template de `project_config.yaml` vive en el paquete
(`src/sas_migrator/templates/`), así que viaja en el wheel: `init` funciona con
el comando instalado global, sin el repo a mano.

## Uso

Hay tres frentes y **uno solo** ejecuta: CLI y MCP son clientes delgados de
`MigrationSession`, la misma sesión in-process. Elegir frente no cambia lo que
corre, solo cómo se contestan las entrevistas.

### CLI

Once comandos, y no hay más. `--workspace` (`-w`) es una opción, no un
posicional; sin ella se usa el directorio actual. El camino normal es
**`init` → `doctor` → `run` → contestar → `status`**; en una migración grande
ese camino se recorre **una vez por lote** (ver [Lotes](#lotes)).

| Comando | Para qué | Grupo |
|---|---|---|
| `init` | Crear el workspace: carpetas, `project_config.yaml`, `.env.example` | Corrida |
| `doctor` | Verificar que el workspace pueda correr (no toca la red) | Corrida |
| `run` | Corrida completa desde la fase 0 | Corrida |
| `iterate` | Iteración post-migración (fase 9) | Corrida |
| `resume` | Retomar donde quedó: entrevista, gate bloqueado o lote siguiente | Recuperación |
| `rewind` | Rehacer una fase desde cero | Recuperación |
| `reset` | Borrar lo derivado y empezar de cero (pide confirmación) | Recuperación |
| `status` | Tablero: fases, lotes, gate bloqueado, needs_human, costo, qué sigue | Inspección |
| `decisions` | Lo ya decidido, en una pantalla (solo lectura) | Inspección |
| `answers-template` | Esqueleto del guion de `--answers-file` de este workspace | Integración |
| `serve` | Servidor MCP por stdio sobre el workspace | Integración |

Códigos de salida, estables para scripts y CI: **0** ok · **1** bloqueado (gate,
chequeo de `doctor`, iteración) · **2** error de uso o de entorno · **130**
interrumpido con Ctrl-C. Los errores van a **stderr**, así que
`status --json | jq` no se ensucia.

```bash
# Crear el workspace (el .egp es opcional: sin él, queda copiarlo a mano)
sas-migrator init -w mi_migracion --egp C:/ruta/proyecto.egp

# Antes de gastar tiempo y tokens: estructura, config, credencial, extras
sas-migrator doctor -w mi_migracion

# Corrida real: entrevistas + LLM. Es el default — migrar no exige un flag.
sas-migrator run -w mi_migracion

# Corrida determinista sin LLM ni entrevistas (CI, smoke test)
sas-migrator run -w mi_migracion --stub

# Reanudar donde quedó: entrevista a medio contestar, gate resuelto o lote siguiente
sas-migrator resume -w mi_migracion

# Rehacer una fase DESDE CERO (resume la continúa; rewind la reinicia)
sas-migrator rewind -p 6 -w mi_migracion
sas-migrator rewind -p 6 --fresh -w mi_migracion         # y re-traducir todo el lote
sas-migrator rewind -p 6 -n CodeTask-3 -w mi_migracion   # solo ese nodo

# Tablero de estado, o JSON para scriptear
sas-migrator status -w mi_migracion
sas-migrator status -w mi_migracion --json

# Lo ya decidido (alcance, lotes, prefijos, conexiones, mejoras, plan)
sas-migrator decisions -w mi_migracion

# Iteración post-migración (Fase 9): re-traduce esos nodos y re-valida
sas-migrator iterate "corregir el redondeo de montos" -w mi_migracion -n CodeTask-3
sas-migrator iterate --resume -w mi_migracion            # retoma un ciclo cortado

# Guion de respuestas de ESTE workspace (para --answers-file)
sas-migrator answers-template -w mi_migracion -o respuestas.yaml
```

`run` anuncia en la primera línea si es una corrida de migración o un ensayo
(`▶ corrida de migración` / `▶ modo STUB`) y se
detiene en la primera pregunta de entrevista: una corrida arrancada por error
no gasta más que las fases 0–1. Salvo con `--stub`, chequea la credencial antes de
arrancar (`--no-check` lo saltea): faltarla es el fallo más caro de descubrir
tarde, porque pega en la fase 2 con la entrevista inicial ya contestada.

Sobre un workspace que ya tiene migración en curso, `run` arranca **de cero**
—el comando para continuar es `resume`—, así que pide confirmación antes. Con
`--stub`, `--answers-file` o `--yes` no pregunta: un script no puede contestar
un prompt.

Ctrl-C a mitad de una entrevista es una pausa, no un accidente: lo contestado
queda en el checkpoint y `resume` retoma en la misma pregunta.

### `init`

```bash
sas-migrator init                                  # el directorio actual
sas-migrator init -w mi_migracion                  # crea la carpeta si no existe
sas-migrator init -w mi_migracion --egp C:/ruta/proyecto.egp
```

Crea `input/{egp,data,docs}`, `state/`, `output/`, y escribe
`project_config.yaml` (comentado, con todas las claves y sus defaults),
`.env.example` y `.gitignore`. Con `--egp` **copia** el proyecto a `input/egp/`
—el original no se mueve—; sin él, la carpeta queda vacía y `doctor` lo dice.

Si el entorno declara `ANTHROPIC_FOUNDRY_RESOURCE` (los mismos `.env`, el
mismo orden), lo escribe en `llm.foundry_resource` — es lo único del config
que cambia entre máquinas, y sin él `doctor` bloquea el workspace recién
creado. Al terminar lista lo que falta, en orden, y manda a `doctor`.

No pisa nada: lo que ya existe se reporta `ya existía` y se deja igual, así que
correrlo de nuevo sobre un workspace a medio armar es seguro y no hay `--force`.
Tampoco escribe `.env`: el archivo con la credencial lo crea el usuario.

### `doctor`

```bash
sas-migrator doctor -w mi_migracion         # todo lo que una corrida real necesita
sas-migrator doctor -w mi_migracion --stub  # solo lo que el modo stub necesita
```

Chequea, de solo lectura y sin red: `input/egp/` con exactamente un `.egp`,
referencias en `input/data/`, que `project_config.yaml` parsee y tenga BD,
`run.macro_params`, la key y el recurso de Foundry —buscados en los mismos
`.env` y en el mismo orden que una corrida real—, los extras
instalados, si ya hay una migración en curso (para no mandar a `run`, que
arranca de cero) y el **entorno destino**: las librerías que los notebooks
generados importan (`output/requirements.txt`), porque la fase 7 los ejecuta
acá. Sale 1 si algo bloquea; los `⚠` no bloquean: describen lo que faltará más
tarde (sin `input/data/` la cascada de la fase 7 queda sin ground truth, sin
`macro_params` el notebook falla al ejecutar). Cada chequeo que no pasa dice
cómo arreglarlo.

### `status`

Además de la fase actual muestra las 10 fases con su estado (`✅` pasada, `▶`
acá, `·` pendiente), la línea de **lotes** (cerrados, el que está en curso con
sus flujos, y los flujos pendientes con cuántos nodos son), los errores del
gate que bloquea, la cola `needs_human` —con el `detail` que distingue un item
de otro y la ruta del YAML donde se resuelven—, el resumen de llamadas LLM del
`llm_trace.jsonl`, el **costo** acumulado con qué porcentaje del input se leyó
de cache, la confianza de las traducciones y los veredictos del verificador, la
tarjeta de entrevista pendiente y el próximo comando a correr. Los items de
`needs_human` no se imprimen dos veces: el gate los colapsa a un renglón, y un
artefacto ilegible se declara arriba —`⚠ Artefactos ilegibles`— en vez de
verse como «no hay datos» justo cuando el gate bloquea por él.

`--json` devuelve lo mismo por clave (`batches`, `needs_human`, `llm`, `cost`,
`translation`, `gate_errors`, `pending_card`, `problems`) para scriptear.

`resume` vs `rewind`: las respuestas de entrevista viven en el checkpointer, no
en `state/`. `resume` retoma donde iba; `rewind --phase N` descarta el tramo y
vuelve a preguntar desde el inicio de la fase N (las fases anteriores no se
recalculan: sus artefactos en `state/` quedan). `rewind` respalda el checkpoint
en `.bak` salvo `--no-backup`.

Rebobinar mueve el punto de **ejecución**, no borra `state/`: las fases que
retoman lo ya hecho —la 2 sus análisis, la 6 sus traducciones— vuelven a correr
sin pedirle nada al LLM si sus artefactos siguen ahí, porque un `.json` válido
es trabajo hecho y no pueden saber que salió de un plan viejo. `rewind` avisa
cuántos va a retomar; `--fresh` los descarta todos y `-n <id>` (repetible)
acota a nodos puntuales.

No hay comando para saltar a una fase sin rehacerla: los gates son topología
del grafo, no disciplina. No existe arista hacia la fase N+1 que no pase por el
gate N.

### `decisions`

```bash
sas-migrator decisions -w mi_migracion
```

Solo lectura: alcance, lotes, prefijos de BD, conexiones, macro params, mejoras
y plan, todo en una pantalla. `status` muestra la tarjeta **pendiente**; esto
muestra lo ya decidido, que hasta la fase 8 (`DECISIONS.md`) no se veía en
ningún lado. Para cambiar algo, `rewind --phase 4` re-abre la entrevista.

### Lotes

Una migración grande no entra en una corrida: la entrevista pregunta qué
Process Flows se traducen **ahora** y el resto queda **diferido** —distinto de
excluido, que es definitivo—. Cuando el lote cierra, `status` lo dice y
`resume` abre el siguiente con los flujos que faltan; la migración no está
completa hasta que no queden flujos pendientes.

El plan sigue cubriendo el proyecto entero, así que la numeración `NB-NN` de
los notebooks no se mueve entre lotes; la auditoría distingue diferido de
excluido; y las mejoras de un flujo diferido vuelven a ofrecerse cuando su
flujo entra. Un lote nuevo además **revalida lo entregado**: si una regla del
chequeo estático cambió, los nodos de lotes anteriores que ya no la pasan se
re-traducen, y la fase 6 los cuenta aparte para que el avance del lote no
mienta.

Sin `state/translation_batches.yaml` no hay lotes: el pipeline se comporta como
antes, con todo el proyecto en scope.

### Empezar de cero

```bash
sas-migrator reset --workspace mi_migracion               # pide confirmación
sas-migrator reset --workspace mi_migracion --keep-output # conserva los notebooks
sas-migrator reset --workspace mi_migracion --yes         # sin preguntar (CI)
```

Borra `state/` (artefactos y checkpoint) y `output/`; **nunca** toca `input/`
ni `project_config.yaml`. Antes de preguntar muestra el inventario y, aparte,
los artefactos de decisiones humanas que se pierden —las entrevistas, los
nodos excluidos, las mejoras aprobadas— porque el conteo de archivos no mide lo
que cuesta un reset: volver a contestar, no volver a calcular.

Se niega a correr si el directorio no tiene `input/egp/`: es la única defensa
contra ejecutarlo parado en la carpeta equivocada.

### Corridas no interactivas

Cualquier corrida no interactiva (CI, replay de una migración) acepta un guion
YAML de respuestas — con `default: recommended`, las tarjetas no listadas toman
el camino recomendado. Lo aceptan `run`, `resume` y `rewind`:

```bash
sas-migrator run --workspace mi_migracion --answers-file respuestas.yaml
```

```yaml
default: recommended
answers:
  B2-scope:queries:                    # las consultas de inspección, de una vez
    Q-B2-4Q: "Excluir todas"
  B1-initial:
    Q-001: "Síntesis mensual de cuentas nacionales"
```

El esqueleto no hay que escribirlo a mano ni descubrir los `card_id` corriendo
la entrevista: `answers-template` lo genera con las tarjetas de **este**
workspace, sus opciones comentadas y el default recomendado ya puesto.

```bash
sas-migrator answers-template -w mi_migracion                  # a stdout
sas-migrator answers-template -w mi_migracion -o respuestas.yaml
```

Sirve aunque el análisis todavía no haya corrido: las tarjetas cuyo artefacto
aún no existe se omiten, y en la corrida caen al camino recomendado. Una
respuesta inválida corta en el acto en vez de girar.

### Chat (MCP)

```bash
sas-migrator serve --workspace mi_migracion   # servidor MCP por stdio
```

Un servidor por workspace. Tools: `start_migration`, `status`,
`get_pending_question`, `answer`, `approve_plan`, `authorize_execution`,
`iterate`. La ejecución de notebooks **siempre** exige autorización explícita
(default recomendado: NO ejecutar).

Es el frente que conviene para la entrevista post-análisis: las tarjetas llegan
como JSON tipado (con el SQL de cada consulta en `context`) y se contestan en
lenguaje natural en vez de tipear números. Para registrarlo en un host MCP:

```json
{
  "mcpServers": {
    "sas-migrator": {
      "command": "D:/Projects/sas-migrator-v2/.venv/Scripts/sas-migrator.exe",
      "args": ["serve", "--workspace", "D:/Migraciones/mi_proyecto"]
    }
  }
}
```

`answer` toma la tarjeta entera de una: `card_id` más una lista
`[{question_id, value}]`. Una tarjeta que agrupa N nodos —las consultas de
Enterprise Guide— se responde en **una** llamada con N pares, no en N llamadas.

### Python in-process

Lo que envuelven los otros dos. Sirve para scriptear una corrida entera o
inspeccionar el estado sin levantar nada:

```python
from pathlib import Path
from sas_migrator.service import MigrationSession

s = MigrationSession(Path("mi_migracion"))
result = s.start(stub_mode=False)          # .resume() / .rewind_to_phase(6)
while (card := s.pending()) is not None:
    result = s.answer({
        "card_id": card.card_id,
        "answers": [{"question_id": q.id, "value": q.recommended_default}
                    for q in card.questions],
        "free_text": "",
    })
print(result.status, result.phase, result.gate_errors)
```

## Fases y gates

| Fase | Qué hace | Gate bloquea si |
|---|---|---|
| 0 Intake | Valida workspace y config | falta estructura |
| 1 Entrevista inicial | Contexto de negocio (tarjetas B1) | respuestas requeridas sin contestar |
| 2 Análisis SAS | Extracción .egp + parser v2 + revisión LLM flujo por flujo (retoma los ya analizados) | residuo sin explicar, nodos sin revisar, needs_human |
| 3 Profiling + matching | Perfila datos y los cruza con datasets SAS | needs_human |
| 4 Entrevista post-análisis | Alcance y lote (B2), librerías→BD (B4b), dónde corre cada nodo y sus temporales (B4d), `.sas7bdat` por ruta (B4e), mejoras M-xxx | decisiones faltantes, needs_human |
| 5 Plan de traducción | Plan por nodo + aprobación explícita | `user_approved != true` |
| 6 Generación | Traducción LLM del lote + **ensamblador determinista** | chequeos estáticos, needs_human |
| 7 Validación | verify BD → **pausa sagrada** → nbclient → cascada vs referencia | notebook FAIL, mismatch, needs_human |
| 8 Documentación | Los cinco documentos de `output/docs/` (README, LINEAGE, DECISIONS, IMPROVEMENTS, RUNBOOK), uno por llamada | artefactos faltantes |
| 9 Cierre e iteraciones | Cierra el lote; `iterate` re-traduce nodos puntuales y re-valida | validación no re-corrida |

## Tests

```bash
# Suite rápida (CI en cada push): unit + golden + evals recorded
.venv\Scripts\python.exe -m pytest tests/ -q --basetemp=.pytest_tmp

# Evals live (mismos asserts contra el LLM real)
ANTHROPIC_FOUNDRY_API_KEY=... pytest tests/evals -q

# Harness contra un .egp real (integración; escribe backlog JSON)
SASMIG_REAL_EGP=C:/ruta/proyecto.egp pytest tests/integration -q
```

Tres velocidades: la suite rápida corre en CI por push (`ci.yml`); las evals
live y el harness real corren en el nightly (`nightly.yml`) o a mano.

- Regenerar schemas tras tocar modelos:
  `PYTHONIOENCODING=utf-8 python -m sas_migrator.core.utils.generate_schemas`
- Regenerar snapshots golden intencionalmente: `UPDATE_SNAPSHOTS=1 pytest tests/golden`

## Observabilidad

Cada llamada LLM real queda en `state/llm_trace.jsonl` (task, hash del prompt,
outcome, intentos, duración, tokens). `sas-migrator status` imprime el agregado
(llamadas, ok, needs_human, errores, tiempo total) y `--json` lo devuelve por
task. Del mismo trace sale el **costo**: cuánto se gastó y qué porcentaje del
input se leyó de cache (`cost` en el JSON), que es lo que dice si el prompt
cache está funcionando. Desde Python, el mismo resumen: 

```python
from sas_migrator.llm.trace import summarize
summarize(Path("mi_migracion/state"))
```

## Documentos

- `docs/COMO-FUNCIONA.md` — **el documento completo**: qué hace, cómo decide,
  qué produce y dónde mirar cuando algo se detiene (fases, artefactos,
  entrevistas, capa LLM, pandas vs SQL, config clave por clave).
- `docs/ARQUITECTURA.md` — el diseño, de lo general a cada archivo:
  invariantes, topología del grafo, core determinista, capa LLM, índice de ADRs.
- `docs/adr/` — decisiones de arquitectura numeradas (frontera core,
  interrupts, frontera MCP, LLM y ensamblador, ejecución y validación,
  observabilidad, sub-nodos de la fase 7, economía de la corrida, temporales de
  sesión).
- `CHANGELOG.md` — lo visible para quien usa el CLI, versión por versión.
- `PROGRESS.md` — bitácora por etapa.
- `PREGUNTAS.md` — decisiones abiertas/resueltas.

Los dos primeros no envejecen en silencio: `tests/unit/test_docs_drift.py`
verifica que las claves de config, los prompts y los ADRs que citan sigan
existiendo, así que doc desactualizada es build rojo.
