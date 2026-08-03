"""Preflight del workspace — lo que `sas-migrator doctor` verifica antes de correr.

Una corrida real dura horas y gasta tokens. Todo lo que puede estar mal antes
de la primera llamada al LLM —falta el `.egp`, el `project_config.yaml` no
parsea, la credencial del proveedor configurado no está en ningún `.env`, el
extra de un paso posterior no está instalado— se puede saber en un segundo.
Descubrirlo en la fase 2, después de contestar la entrevista inicial, es el
peor momento posible.

Los chequeos son de solo lectura y no tocan la red: verifican presencia y
forma, no que el servidor conteste. La única excepción deliberada es que NO se
valida la key contra el API — eso cuesta una llamada y el error del proveedor
ya es claro cuando llega.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from importlib.util import find_spec
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # solo para anotar; en runtime la config se importa perezosa
    from sas_migrator.core.config import ProjectConfig

OK = "ok"
WARN = "warn"
FAIL = "fail"


@dataclass
class Check:
    """Un chequeo con su veredicto y, si falló, cómo arreglarlo.

    ``hint`` no es opcional por cortesía: un chequeo que dice "falta X" sin
    decir dónde ponerlo deja al usuario en la misma cacería que el error que
    vino a evitar.
    """

    name: str
    status: str
    detail: str = ""
    hint: str = ""


@dataclass
class Report:
    workspace: Path
    checks: list[Check] = field(default_factory=list)

    @property
    def failures(self) -> list[Check]:
        return [c for c in self.checks if c.status == FAIL]

    @property
    def warnings(self) -> list[Check]:
        return [c for c in self.checks if c.status == WARN]

    @property
    def ok(self) -> bool:
        """Sin FAIL. Los WARN no bloquean: describen lo que faltará más tarde."""
        return not self.failures


# ── Chequeos individuales ────────────────────────────────────────────────────


def check_workspace(workspace: Path) -> list[Check]:
    """Estructura mínima: el directorio, `input/egp/` y exactamente un `.egp`."""
    ws = Path(workspace)
    if not ws.is_dir():
        return [
            Check(
                "workspace",
                FAIL,
                f"{ws} no existe o no es un directorio",
                f"`sas-migrator init -w {ws}` lo crea, o pasá --workspace con la "
                "ruta correcta.",
            )
        ]

    checks = [Check("workspace", OK, str(ws.resolve()))]
    egp_dir = ws / "input" / "egp"
    if not egp_dir.is_dir():
        checks.append(
            Check(
                "input/egp/",
                FAIL,
                "no existe",
                f"`sas-migrator init -w {ws}` crea la estructura; después copiá "
                f"el .egp en {egp_dir}.",
            )
        )
        return checks

    egps = sorted(egp_dir.glob("*.egp"))
    if not egps:
        checks.append(
            Check("input/egp/", FAIL, "sin archivos .egp", f"Copiá el .egp en {egp_dir}.")
        )
    elif len(egps) > 1:
        # No es un error: `run --egp` desempata. Sin el flag, `start` falla.
        checks.append(
            Check(
                "input/egp/",
                WARN,
                f"{len(egps)} archivos .egp: {', '.join(p.name for p in egps)}",
                "Con más de uno hay que elegir: sas-migrator run --egp <ruta>.",
            )
        )
    else:
        checks.append(Check("input/egp/", OK, egps[0].name))

    docs = ws / "input" / "docs"
    # El `.gitkeep` que deja `init` no es documentación de negocio: contarlo
    # anunciaba un archivo que nadie puso.
    doc_files = [p for p in docs.iterdir() if p.name != ".gitkeep"] if docs.is_dir() else []
    if doc_files:
        checks.append(Check("input/docs/", OK, f"{len(doc_files)} archivo(s)"))
    return checks


def check_references(workspace: Path) -> list[Check]:
    """`input/data/` es el ground truth de la cascada de validación (fase 7)."""
    data = Path(workspace) / "input" / "data"
    files = sorted(data.glob("*.csv")) + sorted(data.glob("*.xlsx")) if data.is_dir() else []
    if not files:
        # La entrevista inicial preguntó si existían referencias (Q-003) y la
        # respuesta se archivaba sin que nadie la leyera. Si el usuario dijo
        # que SÍ hay, la carpeta vacía es una promesa incumplida — se dice.
        prometio = _user_said_references_exist(workspace)
        detalle = (
            "En la entrevista inicial dijiste que SÍ existen archivos de "
            "referencia: copialos a input/data/ para que la fase 7 valide "
            "contra ellos."
            if prometio
            else "La cascada de la fase 7 compara contra las salidas SAS; sin "
            "ellas la validación queda sin ground truth."
        )
        return [Check("input/data/", WARN, "sin referencias", detalle)]
    return [Check("input/data/", OK, f"{len(files)} referencia(s)")]


def _user_said_references_exist(workspace: Path) -> bool:
    from sas_migrator.core.utils.fsio import load_yaml

    doc = load_yaml(Path(workspace) / "state" / "initial_interview.yaml") or {}
    for block in doc.get("blocks", []) or []:
        for a in block.get("answers", []) or []:
            if str(a.get("question_id")) == "Q-003":
                return str(a.get("value") or "").strip().lower().startswith(
                    ("sí", "si", "solo")
                )
    return False


def check_config(workspace: Path) -> list[Check]:
    """`project_config.yaml`: que exista, que parsee, y que tenga lo de fase 7."""
    from sas_migrator.core.config import CONFIG_FILENAME, load_project_config

    path = Path(workspace) / CONFIG_FILENAME
    if not path.exists():
        return [
            Check(
                CONFIG_FILENAME,
                WARN,
                "no existe — aplican defaults neutros",
                "`sas-migrator init` lo escribe comentado. Sin BD configurada "
                "la fase 7 no puede verificar tablas.",
            )
        ]
    try:
        config = load_project_config(workspace)
    except Exception as exc:  # yaml inválido o campo que no valida
        return [
            Check(
                CONFIG_FILENAME,
                FAIL,
                f"no se pudo leer: {exc}",
                "Corregí el YAML; el modelo de referencia es el que escribe "
                "`sas-migrator init` en un workspace nuevo.",
            )
        ]

    checks = [Check(CONFIG_FILENAME, OK, str(path))]
    if config.db.connection_url:
        checks.append(Check("db", OK, "connection_url explícita"))
    elif config.db.default_server:
        checks.append(Check("db", OK, f"default_server={config.db.default_server}"))
    else:
        checks.append(
            Check(
                "db",
                WARN,
                "sin db.default_server ni db.connection_url",
                "La fase 7 (verify_tables + cascada) la necesita. Las fases 0-6 corren igual.",
            )
        )
    checks.append(_check_macro_params(workspace, config))
    return checks


def _macro_vars_del_egp(workspace: Path) -> list[str]:
    """Las macro vars que ESTE .egp hereda del entorno, si ya se extrajo.

    Salen del código de los nodos (``state/nodes/``), la MISMA fuente que usa
    el planner para decidir qué sube a la celda ``parameters``. Antes de la
    extracción la lista está vacía y el chequeo solo puede decir "vacío";
    después puede nombrarlas, que es la diferencia entre un aviso y una
    instrucción.

    Leía ``analysis_evidence.json``, que es un recorte para leer —las 20 más
    frecuentes—: nombraba 20 de las 21 que pedía un proyecto real, y la que
    faltaba (``&Analista``) es exactamente la que después no tenía valor.

    Las credenciales quedan fuera: su destino es ``os.environ``, no este YAML
    —que se commitea—. Es la regla que ya aplican el planner y el ensamblador,
    y por eso los tres la leen del MISMO módulo (``core.macro_params``): una
    segunda copia acá podía pedir un nombre que allá quedaba en ``None``.
    """
    from sas_migrator.core.macro_params import usage_counts

    try:
        # Alfabético: es una lista para leer en pantalla, y el orden de las
        # más usadas primero no le dice nada a quien va a declararlas.
        return sorted(usage_counts(Path(workspace) / "state"), key=str.lower)
    except Exception:
        return []  # artefacto a medio escribir: no es asunto del preflight


def _check_macro_params(workspace: Path, config: ProjectConfig) -> Check:
    """``run.macro_params`` contra lo que el .egp realmente pide.

    La comparación ignora mayúsculas, igual que el ensamblador (``notebook.py``
    → celda ``parameters``): en SAS ``&Year`` y ``&YEAR`` son la misma variable
    y declarar una alcanza. Las dos reglas tienen que moverse juntas — si acá
    pasara un nombre que allá queda en ``None``, el chequeo estaría mintiendo.

    Cuenta como declarado lo que el usuario dictó en la entrevista B4
    (``state/macro_params.yaml``): reclamar un valor que ya dio convertiría el
    aviso en ruido, y es el mismo valor que el planner va a escribir.
    """
    from sas_migrator.core.macro_params import declared_values

    declaradas = declared_values(Path(workspace) / "state", config.run.macro_params)
    conocidas = {str(k).lower() for k in declaradas}
    faltan = [v for v in _macro_vars_del_egp(workspace) if v.lower() not in conocidas]
    resumen = ", ".join(f"{k}={v}" for k, v in sorted(declaradas.items()))

    if declaradas and not faltan:
        return Check("run.macro_params", OK, resumen)
    remedio = (
        "Sin valor, el notebook falla al ejecutar diciendo cuál falta, en vez "
        "de correr con un período equivocado."
    )
    if faltan:
        return Check(
            "run.macro_params",
            WARN,
            (f"{resumen} — falta(n) " if declaradas else "vacío — el .egp usa ")
            + ", ".join(faltan),
            f"Declaralas en project_config.yaml → run.macro_params. {remedio}",
        )
    return Check(
        "run.macro_params",
        WARN,
        "vacío",
        "Las macro vars que el .egp heredaba del entorno (período, trimestre) "
        f"van acá; se nombran solas después de la fase 2. {remedio}",
    )


def check_credential(workspace: Path) -> list[Check]:
    """La credencial del proveedor que la config elige, buscada donde de verdad se busca."""
    import os

    from sas_migrator.core.config import load_project_config

    try:
        config = load_project_config(workspace)
    except Exception:
        return []  # ya lo reportó check_config; no duplicar el ruido

    from sas_migrator.llm.runtime import caller_injected

    if caller_injected():
        return [Check("llm", OK, "caller inyectado — no se usa credencial")]

    provider = config.llm.provider
    from sas_migrator.llm.env import USER_ENV, load_env

    load_env(workspace)

    var = "ANTHROPIC_API_KEY" if provider == "anthropic" else "ANTHROPIC_FOUNDRY_API_KEY"
    checks: list[Check] = [Check("llm.provider", OK, f"{provider} · modelo {config.llm.model}")]
    # Peculiaridades del proveedor/modelo que se descubren caras en producción:
    # mejor un WARN acá que un cache_read=0 medido después de 95 llamadas.
    if provider == "foundry":
        checks.append(
            Check(
                "llm (foundry)",
                WARN,
                "prompt caching es beta en Foundry y no hay Batch API",
                "Si el cache no rinde (ver `status`), consultá la habilitación "
                "del recurso de Azure; el flujo funciona igual, solo más caro.",
            )
        )
    if "haiku" in config.llm.model.lower():
        checks.append(
            Check(
                "llm.model",
                WARN,
                "Haiku exige prefijos ≥4096 tokens para cachear",
                "Un system corto no cachea y cada nodo re-paga el prompt entero. "
                "El system de traducción con few-shot ya supera el mínimo; para "
                "el resto de tareas considerá un modelo con mínimo 1024.",
            )
        )
    if os.environ.get(var):
        checks.append(Check(var, OK, "definida"))
    else:
        from sas_migrator.llm.env import describe_sources

        checks.append(
            Check(
                var,
                FAIL,
                "no definida",
                # El ✓ dice "se leyó", no "define la variable": sin aclararlo, un
                # .env existente que no la define parece contradecir el error.
                f"{describe_sources()}\n(✓ = el archivo se leyó, no que "
                f"definiera {var})\nUna key por máquina, desde cualquier "
                f"carpeta: {USER_ENV}",
            )
        )
    if provider == "foundry":
        resource = os.environ.get("ANTHROPIC_FOUNDRY_RESOURCE") or config.llm.foundry_resource
        if resource:
            checks.append(Check("foundry_resource", OK, resource))
        else:
            checks.append(
                Check(
                    "foundry_resource",
                    FAIL,
                    "no definido",
                    "llm.foundry_resource en project_config.yaml (no es secreto) "
                    "o ANTHROPIC_FOUNDRY_RESOURCE en el entorno.",
                )
            )
    return checks


# Módulo importable → (etiqueta, extra que lo trae, para qué, bloquea)
_DEPS = [
    ("langgraph", "graph", "orquestación de fases", True),
    ("langgraph.checkpoint.sqlite", "graph", "checkpoint (resume/rewind)", True),
    ("anthropic", "llm", "llamadas LLM de una corrida real", True),
    ("dotenv", "llm", "lectura de .env", False),
    ("sqlalchemy", "db", "verify_tables y cascada (fase 7)", False),
    ("nbclient", "notebook", "ejecución de notebooks (fase 7)", False),
    ("mcp", "mcp", "servidor MCP (serve)", False),
]


def check_dependencies(*, stub: bool = False) -> list[Check]:
    """Extras instalados. Un extra faltante se ve al importar, en mitad de la fase."""
    checks: list[Check] = []
    for module, extra, purpose, blocking in _DEPS:
        try:
            present = find_spec(module) is not None
        except (ImportError, ValueError):
            present = False
        if present:
            continue
        # En modo stub el extra `llm` no bloquea: es justamente el modo que corre
        # el pipeline completo sin proveedor (CI, smoke test).
        if stub and extra == "llm":
            blocking = False
        checks.append(
            Check(
                module,
                FAIL if blocking else WARN,
                f"no instalado — {purpose}",
                f'pip install -e ".[{extra}]"',
            )
        )
    if not checks:
        checks.append(Check("extras", OK, "todos instalados"))
    return checks


REQUIREMENTS_FILE = "requirements.txt"


def check_target_env(workspace: Path) -> list[Check]:
    """¿El entorno local puede EJECUTAR los notebooks generados?

    Se mide contra ``output/requirements.txt`` —lo que el ensamblador vio que
    las traducciones importan DE VERDAD— y no contra
    ``translation.allowed_imports``, que es una lista blanca de PERMISOS.

    La diferencia no es cosmética: la allowlist default permite matplotlib,
    pyreadstat y scipy, así que un workspace recién creado disparaba el warning
    aunque ningún notebook las tocara — y encima antes de que exista una sola
    traducción. Un chequeo que siempre se queja deja de leerse.
    """
    reqs = Path(workspace) / "output" / REQUIREMENTS_FILE
    if not reqs.is_file():
        # Todavía no hay traducciones: no hay contrato que verificar. Decirlo
        # es mejor que callar, porque el chequeo reaparece más tarde.
        return [
            Check(
                "entorno destino",
                OK,
                f"se evalúa contra output/{REQUIREMENTS_FILE} (aún sin ensamblar)",
            )
        ]

    try:
        lines = reqs.read_text(encoding="utf-8").splitlines()
    except OSError as exc:  # pragma: no cover - permisos/disco
        return [Check("entorno destino", WARN, f"no se pudo leer {reqs}: {exc}")]

    required = sorted({
        line.strip() for line in lines if line.strip() and not line.startswith("#")
    })
    missing = []
    for name in required:
        try:
            if find_spec(name) is None:
                missing.append(name)
        except (ImportError, ValueError):
            missing.append(name)
    if not missing:
        return [
            Check("entorno destino", OK, f"{len(required)} librería(s) instaladas")
        ]
    return [
        Check(
            "entorno destino",
            WARN,
            f"sin instalar localmente: {', '.join(missing)}",
            f"Los notebooks las importan (output/{REQUIREMENTS_FILE}) y la fase "
            f"7 los ejecuta acá: pip install {' '.join(missing)}",
        )
    ]


def check_state(workspace: Path) -> list[Check]:
    """Migración en curso: decir que existe evita un `run` que arranca de cero."""
    from sas_migrator.service.session import CHECKPOINT_FILE

    ckpt = Path(workspace) / "state" / CHECKPOINT_FILE
    if not ckpt.exists():
        return [Check("checkpoint", OK, "sin migración iniciada")]
    return [
        Check(
            "checkpoint",
            OK,
            "hay una migración en curso",
            "`resume` la retoma; `run` arranca de cero sobre el mismo estado.",
        )
    ]


def run_checks(workspace: Path, *, stub: bool = False) -> Report:
    """Corre todos los chequeos. ``stub=True`` omite los que solo importan al LLM."""
    ws = Path(workspace)
    checks = check_workspace(ws)
    if any(c.status == FAIL and c.name == "workspace" for c in checks):
        return Report(ws, checks)  # sin directorio, el resto no tiene sentido
    checks += check_config(ws)
    checks += check_references(ws)
    if not stub:
        checks += check_credential(ws)
    checks += check_dependencies(stub=stub)
    checks += check_target_env(ws)
    checks += check_state(ws)
    return Report(ws, checks)


def credential_report(workspace: Path) -> Report:
    """Solo la credencial — el preflight que corre `run` antes de gastar nada."""
    return Report(Path(workspace), check_credential(Path(workspace)))
