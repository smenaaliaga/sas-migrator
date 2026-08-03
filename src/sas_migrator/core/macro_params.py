"""Macro variables que el .egp NO define, y de dónde sale su valor.

En SAS ``&Year`` se resolvía FUERA del .egp —autoexec, prompt de EG, sesión del
analista—, así que su valor no está en ningún artefacto extraído. En Python no
hay equivalente: o alguien lo declara, o el notebook nace con ``Year = None`` y
aborta al ejecutar diciendo qué parámetro falta.

Tres lugares tienen que contestar exactamente lo mismo —la entrevista B4 que
pide los valores, el ``doctor`` que avisa cuáles faltan y el planner que los
transporta a la celda ``parameters``—, y una segunda copia de la regla es una
respuesta que puede divergir de la primera: la entrevista podía pedir una
variable que el planner descartaba, o callar una que el notebook iba a exigir.
Por eso la regla vive acá, en una sola función, igual que ``macro_vars_in_code``
vive en el análisis y la usan los tres.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sas_migrator.core.analysis.analyze import (
    macro_vars_declared_in_code,
    macro_vars_in_code,
)
from sas_migrator.core.utils.fsio import load_yaml
from sas_migrator.core.utils.node_io import load_node

# Artefacto donde la entrevista B4 deja los valores que el usuario dictó. No
# se escribe en ``project_config.yaml``: las decisiones de entrevista viven en
# ``state/`` (y `reset` sabe que ahí hay respuestas humanas que se pierden).
DECLARED_FILE = "macro_params.yaml"

# Fragmentos que delatan una macro var con credenciales. Estas NUNCA suben a
# la celda de parámetros: el notebook se commitea y se comparte, así que su
# destino es os.environ (misma regla que ya aplica el traductor y que el
# scanner de secretos exige en el ensamblado).
_CREDENTIAL_HINTS = ("user", "pass", "pwd", "uid", "token", "secret", "key", "cred", "auth")


def is_credential_macro(variable: str) -> bool:
    """¿La macro var parece una credencial? Ante la duda, sí."""
    name = variable.strip().lstrip("&").lower()
    return any(hint in name for hint in _CREDENTIAL_HINTS)


def macro_params_of_code(code: str) -> set[str]:
    """Macro vars de ESTE código cuyo valor tiene que poner el proyecto.

    Quedan afuera dos grupos, por razones opuestas: las credenciales porque su
    destino es ``os.environ`` y no un YAML que se commitea, y las que el propio
    código declara con ``%LET`` porque su valor ya está en el .egp — pedirlas
    sería pedir un dato que el proyecto ya tiene, y el traductor chocaría
    después con el chequeo de parámetros pisados.
    """
    propias = {v.lower() for v in macro_vars_declared_in_code(code)}
    return {
        v
        for v in macro_vars_in_code(code)
        if not is_credential_macro(v) and v.lower() not in propias
    }


def _node_codes(state_dir: Path, scope: set[str] | None = None) -> list[str]:
    """Código de los nodos del lote (todos si ``scope`` es None)."""
    codes: list[str] = []
    for path in sorted((Path(state_dir) / "nodes").glob("*.json")):
        if scope is not None and path.stem not in scope:
            continue
        node = load_node(path)
        if node is not None:
            codes.append(node.get("code", "") or "")
    return codes


def usage_counts(state_dir: Path, scope: set[str] | None = None) -> dict[str, int]:
    """variable → cuántos nodos del lote la usan, con UNA sola grafía.

    En SAS ``&Year`` y ``&YEAR`` son la misma variable y declarar una alcanza
    (el ensamblador busca sin distinguir mayúsculas). Contarlas por separado
    pediría dos veces lo mismo; se conserva la grafía del primer nodo que la
    usa —recorridos por id— para que el replay produzca el mismo texto.
    """
    counts: dict[str, int] = {}
    grafia: dict[str, str] = {}
    for code in _node_codes(state_dir, scope):
        for var in sorted(macro_params_of_code(code)):
            clave = var.lower()
            grafia.setdefault(clave, var)
            counts[clave] = counts.get(clave, 0) + 1
    return {grafia[k]: n for k, n in counts.items()}


def pending_macro_vars(
    state_dir: Path,
    scope: set[str] | None = None,
    declared: dict[str, Any] | None = None,
) -> list[tuple[str, int]]:
    """[(variable, nodos que la usan)] SIN valor declarado, más usadas primero.

    Es la lista de lo que va a quedar en ``None`` en la celda ``parameters`` si
    nadie hace nada: ni más (una credencial no se declara acá) ni menos (callar
    una que el notebook va a exigir convierte el aviso en una trampa).
    """
    if declared is None:
        declared = declared_values(state_dir)
    conocidas = {str(k).lower() for k in declared}
    return sorted(
        (
            (var, n)
            for var, n in usage_counts(state_dir, scope).items()
            if var.lower() not in conocidas
        ),
        key=lambda item: (-item[1], item[0].lower()),
    )


def interview_values(state_dir: Path) -> dict[str, Any]:
    """Lo que el usuario dictó en la entrevista B4 (``state/macro_params.yaml``)."""
    doc = load_yaml(Path(state_dir) / DECLARED_FILE) or {}
    valores = doc.get("macro_params") or {}
    return {str(k): v for k, v in valores.items()} if isinstance(valores, dict) else {}


def declared_values(
    state_dir: Path, config_values: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Valores declarados para las macro vars, de las dos fuentes que hay.

    ``project_config.yaml → run.macro_params`` es la declaración del proyecto;
    ``state/macro_params.yaml`` es lo que el usuario dictó en la entrevista y
    gana, porque es lo último que dijo. Las credenciales se filtran incluso si
    alguien las declaró por error: los dos archivos se commitean.
    """
    state_dir = Path(state_dir)
    if config_values is None:
        from sas_migrator.core.config import load_project_config

        config_values = load_project_config(state_dir.parent).run.macro_params
    merged = {**(config_values or {}), **interview_values(state_dir)}
    return {str(k): v for k, v in merged.items() if not is_credential_macro(str(k))}
