"""Ensamblador determinista de notebooks con nbformat.

El contrato clave de v2: el traductor (LLM o stub) produce ``NodeTranslation``
—código sin headers ni anclas— y ESTE módulo construye el notebook, calcula
``cell_index`` desde los índices reales al ensamblar (nunca a mano) y escribe
``sas_python_mapping.json`` correcto por construcción.

Chequeos estáticos por nodo ANTES de escribir. Un fallo NO descarta el nodo:
lo emite marcado (celda markdown con el motivo + ``degraded`` en el mapping) y
lo devuelve como ``NodeAssemblyFailure`` para que el caller lo registre en
needs_human. Un notebook que puede romper al ejecutar es preferible a uno
silenciosamente incompleto: lo primero se ve, lo segundo no (ver ADR-0006 §3).
Los chequeos:

- ``ast.parse`` de cada celda (sintaxis);
- imports resolubles vía ``importlib.util.find_spec`` (sin importar);
- patrones prohibidos: ``to_parquet``, ``duckdb``, binds ``:param`` en el SQL
  (el valor va interpolado como literal controlado: pyodbc ejecuta todo
  statement con binds vía sp_prepexec y ahí una ``#tmp`` no sobrevive),
  ``{var}`` en un string SQL sin la ``f``, y ``DROP TABLE`` /
  ``to_sql(if_exists="replace")`` sobre una tabla con DDL que preservar — las
  temporales (``#tmp``) y las que el propio flujo crea (``created_tables``
  del plan) sí lo admiten;
- tablas inventadas: una referencia ``ALIAS.TABLA`` cuyo alias está declarado
  en ``db_connections.yaml`` pero cuya tabla no está en su catálogo;
- strategy del NodeTranslation debe coincidir con la del target del plan;
- relleno que aparenta funcionar: placeholders, ``except:`` desnudo,
  autoasignación, DataFrame vacío bajo guardia, ``WHERE 1=1`` sin predicados;
- escritura fila a fila (``iterrows()`` + ``execute``/``to_sql``).

``check_node_translation`` es local al nodo, así que lo corre TAMBIÉN la fase
6 apenas traduce, con reintento: un nodo que no pasa nunca llega al disco.
El chequeo de nombres sin definir (``core.validation.symbols``) necesita el
notebook entero y solo puede correr acá, al ensamblar.

Convención de rutas (única): ``notebook_path`` es SIEMPRE relativo a la raíz
del workspace con prefijo ``output/`` — tanto en el plan como en el mapping.
"""

from __future__ import annotations

import ast
import importlib.util
import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import nbformat

from sas_migrator.core.assembly.sas_helpers import SAS_HELPERS, helpers_usados
from sas_migrator.core.models.translation import (
    MappingEntry,
    NodeTranslation,
    SasPythonMapping,
)
from sas_migrator.core.utils.pysource import parse_generated, strip_comments
from sas_migrator.core.validation.symbols import bound_names, undefined_in_cells

BASELINE_IMPORTS = ("import pandas as pd", "import numpy as np")

# Válvula de escape AUDITABLE para el chequeo de escritura fila a fila: hay
# casos legítimos (SPs por fila, APIs sin batch). El comentario deja rastro
# greppeable y el motivo a la vista del revisor; sin motivo no vale.
_ESCAPE_ROW_LOOP = re.compile(r"#\s*sas-migrator:\s*permitir-loop-filas\s*[—-]\s*\S")

# Default de librerías de terceros permitidas en el código DESTINO. La fuente
# de verdad configurable es `translation.allowed_imports` (project_config.yaml);
# este frozenset la espeja para los callers sin config (stubs, tests). Validar
# contra el entorno del MIGRADOR era el bug: los notebooks corren en OTRO
# entorno, documentado por output/requirements.txt.
DEFAULT_ALLOWED_IMPORTS = frozenset({
    "matplotlib", "numpy", "openpyxl", "pandas", "pyreadstat", "pyxlsb", "requests",
    "scipy", "sqlalchemy",
})
# drop table / if_exists=replace: destruyen DDL (permisos, índices) — el
# reemplazo estilo SAS se replica con DELETE FROM sin WHERE + INSERT. Se
# buscan sobre el fuente SIN comentarios: tres nodos reales cayeron porque un
# comentario decía "no usar drop table". La forma exigida (\b y \s+) evita
# que "backdrop_tables" cuente. Excepción espejo de la de `_replace_write`:
# una tabla TEMPORAL del server (`#tmp`) no tiene DDL que destruir, y el
# `DROP TABLE IF EXISTS #x` previo al `SELECT ... INTO #x` es lo que hace
# re-ejecutable la celda — sin él, la segunda corrida muere con "there is
# already an object named #x". El lookahead cubre ambas formas (`#x` directo
# y `IF EXISTS #x`) para que el backtracking no lo esquive. La llave (`{`)
# también se exime ACÁ pero no queda impune: el nombre interpolado lo juzga
# `_drop_interpolado_no_temporal` por AST, que sí puede ver si la variable
# recorre literales `#...`.
FORBIDDEN_SUBSTRINGS = ("to_parquet", "duckdb")
_DROP_TABLE = re.compile(r"(?i)\bdrop\s+table\b(?!\s+(?:if\s+exists\s+)?[#{])")
# Referencia a una tabla temporal del server dentro de un literal SQL. Se usa
# para los chequeos de estrategia de temporales: una `#tmp` vive en UNA sesión
# DBAPI, así que todo SQL que la nombre debe correr por la conexión de sesión
# del notebook (`work_conn`), nunca por `engine` (otra conexión del pool).
_SQL_TEMP_TABLE_REF = re.compile(r"(?i)\b(?:from|join|into|update|table|exists)\s+#")
# Forma de sentencia, no palabra suelta: un print(f"insert completado: {n}")
# contiene "insert " y no es SQL. Se exige el par verbo+cláusula.
_SQL_STATEMENT = re.compile(
    r"(?is)\b(select\b.*?\bfrom\b|insert\s+into\b|update\b.*?\bset\b|delete\s+from\b)"
)
# Bind :nombre en posición de parámetro (el lookbehind descarta 'HH:mm',
# 'https:' y '::' — ahí el char previo es alfanumérico o ':').
_BIND_PARAM = re.compile(r"(?<![:\w]):[A-Za-z_]\w*")
# Literal entre comillas simples dentro de un SQL: se neutraliza antes de
# buscar binds o placeholders posicionales — lo que va adentro es dato, no
# sintaxis.
_QUOTED_SQL_LITERAL = re.compile(r"'[^']*'")
# Centinelas para aplanar un f-string CONSERVANDO la posición de cada
# interpolación: el texto que rodea a un `{...}` se lee igual, pero lo que se
# interpola no se puede juzgar como si fuera literal.
_PLACEHOLDER = "\x00"
_NOMBRE_PLACEHOLDER = "\x01"

# Scanner de secretos (hardening Etapa 6): antes era una regla de prompt —
# ahora es código. Un secreto literal en una celda es fallo de ensamblado.
_SECRET_PATTERNS = (
    re.compile(r"(?i)\b(password|passwd|pwd)\s*=\s*['\"][^'\"]{3,}['\"]"),
    re.compile(r"sk-ant-[A-Za-z0-9_-]{8,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{16,}"),
)


@dataclass
class NodeAssemblyFailure:
    node_id: str
    reason: str  # syntax_error | unresolvable_import | import_in_cell | forbidden_pattern | strategy_mismatch | empty_translation | secret_detected | absolute_path | placeholder_stub | bare_except | swallowed_exception | self_assignment | empty_frame_guard | sql_no_op | row_by_row_write | undefined_name | unknown_table | temp_table_wrong_conn | temp_table_forbidden | dataset_file_is_table
    detail: str
    emitted: bool = True  # el nodo igual fue al notebook, marcado como degradado


# Los dos únicos chequeos cuyo nodo NO se puede emitir tal cual: uno no parsea
# y el otro no tiene código que emitir. Los otros 14 producen Python válido —
# dudoso, pero válido— y el nodo va al notebook con su banner.
NON_EMITTABLE_KINDS = frozenset({"syntax_error", "empty_translation"})


# ── Chequeos estáticos ──────────────────────────────────────────────────────

def _import_root_names(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:  # import relativo: irresoluble en un notebook
                names.add(".")
            elif node.module:
                names.add(node.module.split(".")[0])
    return names


# El VALOR de un SQL que va a la base viaja interpolado como literal
# controlado (`WHERE AÑO = {int(ANIO)}`, `WHERE FUENTE = '{fuente}'`), no como
# bind `:param`. Es la decisión del proyecto y tiene tres motivos:
#
#   1. pyodbc ejecuta TODO statement con binds vía sp_prepexec, y una `#tmp`
#      creada dentro de ese scope muere al salir — la celda corre "bien" y la
#      siguiente revienta con "Invalid object name #x" (pasó en producción en
#      NB-02 de Proc_Salidas_Gob_REV). La regla nació como excepción para el
#      `SELECT ... INTO #x` y terminó siendo el patrón: dos formas de pasar
#      parámetros en el mismo notebook era la fuente del bug.
#   2. El revisor lee el SQL con el valor puesto. Un `:trim` con el dict tres
#      líneas más abajo obliga a reconstruir a mano qué consulta corrió.
#   3. Los valores son macro vars del SAS (celda `parameters`), no input
#      externo: no hay superficie de inyección que un bind estuviera tapando.
#
# El NOMBRE de un objeto ya iba interpolado por obligación (`TABLAS.BD_R{ANIO}
# {TRIM}`: ningún driver parametriza identificadores), así que ahora hay UNA
# sola forma de armar SQL. Lo que sigue prohibido es `{var}` en un string SIN
# la `f` (ver `_sql_with_dead_placeholder`): las llaves llegan literales a la
# base.


def _sql_con_binds(tree: ast.AST) -> str | None:
    """Primer bind ``:param`` dentro de un statement SQL, o None.

    Espejo de la regla de arriba: el valor va interpolado, así que un bind es
    el fallo. Se mira el texto del literal (constante o partes constantes de
    un f-string) SIN los literales entre comillas, para que un `'Total :x'` o
    un `'12:30'` del propio SQL no cuenten como parámetro.
    """
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            flat = node.value
        elif isinstance(node, ast.JoinedStr):
            flat = "".join(
                v.value
                for v in node.values
                if isinstance(v, ast.Constant) and isinstance(v.value, str)
            )
        else:
            continue
        if not _SQL_STATEMENT.search(flat):
            continue
        m = _BIND_PARAM.search(_QUOTED_SQL_LITERAL.sub("''", flat))
        if m:
            return m.group(0)
    return None



# `{var}` en un string SQL que NO es f-string: nadie lo sustituye y las llaves
# viajan literales a la base. Es la forma que toma el chequeo anterior cuando el
# modelo lo esquiva en vez de satisfacerlo — pasó en producción con
# S8_wtw - Copy, y el SQL roto llegó al notebook entregado.
_DEAD_PLACEHOLDER = re.compile(r"\{[A-Za-z_]\w*\}")


def _sql_with_dead_placeholder(tree: ast.AST) -> str | None:
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        # Las partes constantes de un f-string llegan acá sin sus llaves (esas
        # son FormattedValue), así que un f-string legítimo nunca cae en esto.
        if not _SQL_STATEMENT.search(node.value):
            continue
        match = _DEAD_PLACEHOLDER.search(node.value)
        if match:
            return match.group(0)
    return None


# DROP con el nombre interpolado. El SAS dropea WORK de a listas
# (`drop table a, b, c`) y la traducción natural es un loop sobre los nombres
# — que la regex `_DROP_TABLE` no puede juzgar porque el `#` queda escondido
# en la variable (3 intentos de un nodo real murieron así). Acá se resuelve
# por AST: el loop es legítimo si TODOS los literales que la variable recorre
# son temporales `#...`. Cualquier otra forma (variable libre, lista
# computada, un literal sin `#`) se rechaza: la piedad dejaría pasar un DROP
# de tabla permanente escondido detrás de una variable.
_DROP_ANTES_DE_INTERPOLACION = re.compile(r"(?i)\bdrop\s+table\s+(?:if\s+exists\s+)?$")
_DROP_CON_LLAVES_MUERTAS = re.compile(r"(?i)\bdrop\s+table\s+(?:if\s+exists\s+)?\{")


def _elementos_iterables(expr: ast.expr, tree: ast.AST) -> list[ast.expr] | None:
    """Elementos de un iterable literal, siguiendo UN nivel de indirección
    (``tmps = [...]`` y después ``for t in tmps:``)."""
    if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
        return list(expr.elts)
    if isinstance(expr, ast.Name):
        for sub in ast.walk(tree):
            if (
                isinstance(sub, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == expr.id for t in sub.targets)
                and isinstance(sub.value, (ast.List, ast.Tuple, ast.Set))
            ):
                return list(sub.value.elts)
    return None


def _valores_iterados(tree: ast.AST) -> dict[str, list[ast.expr]]:
    """Nombre de loop → expresiones que recorre.

    Cubre ``for t in [...]`` y el desempaquetado ``for a, b in [(x, y), ...]``,
    que es como el modelo escribe el append de N temporales con su lista de
    columnas al lado (``for tmp, cols in [("#a", cols_bd), ("#b", cols_ag)]``).
    Sin el desempaquetado, esas dos variables eran nombres libres y el APPEND
    correcto se reportaba como valor interpolado.
    """
    fuera: dict[str, list[ast.expr]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.For):
            continue
        elems = _elementos_iterables(node.iter, tree)
        if elems is None:
            continue
        if isinstance(node.target, ast.Name):
            fuera.setdefault(node.target.id, []).extend(elems)
            continue
        if not isinstance(node.target, (ast.Tuple, ast.List)):
            continue
        for k, destino in enumerate(node.target.elts):
            if not isinstance(destino, ast.Name):
                continue
            componentes: list[ast.expr] = []
            for e in elems:
                if not isinstance(e, (ast.Tuple, ast.List)) or k >= len(e.elts):
                    componentes = []  # el iterable no es uniforme: no se prueba nada
                    break
                componentes.append(e.elts[k])
            if componentes:
                fuera.setdefault(destino.id, []).extend(componentes)
    return fuera


def _literales_iterados(nombre: str, tree: ast.AST) -> list[str] | None:
    """Literales string que ``nombre`` toma en un ``for`` de ``tree``.

    Devuelve None si el iterable no se resuelve a literales — con varios loops
    sobre el mismo nombre hacen falta TODOS: el que no se prueba manda.
    """
    valores = _valores_iterados(tree).get(nombre)
    if not valores or not all(
        isinstance(v, ast.Constant) and isinstance(v.value, str) for v in valores
    ):
        return None
    return [v.value for v in valores]


def _drop_interpolado_no_temporal(tree: ast.AST) -> str | None:
    """DROP TABLE cuyo nombre interpolado no se prueba temporal, o None."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            # `"DROP TABLE {t}"` sin la `f`: la regex lo eximió por la llave,
            # pero nadie sustituye nada y las llaves viajan a la base.
            if _DROP_CON_LLAVES_MUERTAS.search(node.value):
                return (
                    "DROP TABLE con '{...}' en un string SIN la f: las llaves "
                    "viajan literales a la base. Si el nombre es dinámico va "
                    "la `f`; si es fijo, se escribe literal"
                )
            continue
        if not isinstance(node, ast.JoinedStr):
            continue
        # Pares (parte, la que sigue): el desfase de uno es a propósito, así
        # que las listas tienen largos distintos y `strict` sería un error.
        for parte, siguiente in zip(node.values, node.values[1:], strict=False):
            if not (
                isinstance(parte, ast.Constant)
                and isinstance(parte.value, str)
                and _DROP_ANTES_DE_INTERPOLACION.search(parte.value)
                and isinstance(siguiente, ast.FormattedValue)
            ):
                continue
            expr = siguiente.value
            literales = (
                _literales_iterados(expr.id, tree)
                if isinstance(expr, ast.Name)
                else None
            )
            if not literales or not all(t.startswith("#") for t in literales):
                return (
                    "DROP TABLE con el nombre interpolado por f-string: solo se "
                    "acepta un loop sobre literales de temporales, en la MISMA "
                    "celda — for t in [\"#a\", \"#b\"]: "
                    "work_conn.execute(text(f\"DROP TABLE IF EXISTS {t}\")). "
                    "Para un solo temporal el nombre va literal (#x); una tabla "
                    "permanente jamás se dropea: DELETE FROM sin WHERE + append"
                )
    return None


# El `?` posicional del driver es la otra forma de parametrizar que el modelo
# escribía de memoria (vía `exec_driver_sql`): parsea, pasa todos los chequeos
# y revienta recién contra la base. Con los valores interpolados no queda
# ningún placeholder legítimo en el SQL del proyecto.


_NOMBRE_DROPEADO = re.compile(r"\s*(?:if\s+exists\s+)?([A-Za-z_][\w.\[\]]*)")


def _tabla_dropeada(code: str, pos: int) -> str:
    """Nombre pelado y en MAYÚSCULAS del objeto de un ``DROP TABLE``.

    ``pos`` es el final del match de ``_DROP_TABLE``. Devuelve ``""`` si lo que
    sigue no es un identificador (nombre interpolado: lo juzga
    ``_drop_interpolado_no_temporal``).
    """
    m = _NOMBRE_DROPEADO.match(code, pos)
    return m.group(1).split(".")[-1].strip("[]").upper() if m else ""


def _sql_positional_placeholder(tree: ast.AST) -> str | None:
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            flat = "".join(
                v.value
                if isinstance(v, ast.Constant) and isinstance(v.value, str)
                else _PLACEHOLDER
                for v in node.values
            )
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            flat = node.value
        else:
            continue
        if not _SQL_STATEMENT.search(flat):
            continue
        # Un '?' dentro de un literal SQL ('¿stock?') no es un placeholder.
        if "?" in _QUOTED_SQL_LITERAL.sub("''", flat):
            return " ".join(flat.replace(_PLACEHOLDER, "{…}").split())[:120]
    return None


def _exec_driver_sql_call(tree: ast.AST) -> bool:
    return any(
        isinstance(node, ast.Attribute) and node.attr == "exec_driver_sql"
        for node in ast.walk(tree)
    )


# Un solo camino para el SQL parametrizado: los binds van al `execute` de una
# conexión que la celda abre. `pd.read_sql(..., params=...)` toma OTRA conexión
# del pool —la lectura deja de compartir sesión con el SQL de alrededor, el
# mismo agujero por el que una `#tmp` creada con `engine` no sobrevive— y deja
# dos formas de ejecutar lo mismo en el notebook. La lectura SIN parámetros
# sigue siendo `pd.read_sql(text(sql), engine)`: ahí no hay binds que ubicar.
_READ_SQL_FUNCS = ("read_sql", "read_sql_query")


def _read_sql_con_params(tree: ast.AST) -> str | None:
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        nombre = (
            node.func.attr
            if isinstance(node.func, ast.Attribute)
            else node.func.id
            if isinstance(node.func, ast.Name)
            else ""
        )
        if nombre not in _READ_SQL_FUNCS:
            continue
        for kw in node.keywords:
            if kw.arg == "params":
                claves = [
                    k.value
                    for k in getattr(kw.value, "keys", [])
                    if isinstance(k, ast.Constant) and isinstance(k.value, str)
                ]
                return f"{nombre}(..., params={{{', '.join(claves)}}})" if claves \
                    else f"{nombre}(..., params=...)"
    return None


# Rutas absolutas literales (hardening): el SAS original vive lleno de rutas
# de otro mundo (servidores SAS, unidades de red); el estándar de traducción
# es ruta RELATIVA al workspace + warning. Se detecta sobre los strings del
# AST — no sobre el fuente crudo — para no confundir comentarios ni regex.
_ABS_PATH_PATTERNS = (
    re.compile(r"^[A-Za-z]:[\\/]"),            # C:\... o C:/...
    re.compile(r"^\\{1,2}[\w.$-]+\\"),         # \\servidor\share\... (o \raíz\...)
    re.compile(r"^/(?:[\w.-]+/)+[\w.-]+"),     # /ruta/unix/con/segmentos
)


def _es_ruta_absoluta(text: str) -> bool:
    if "://" in text:  # URLs y connection strings no son rutas de disco
        return False
    return any(p.match(text) for p in _ABS_PATH_PATTERNS)


def _absolute_path_literal(tree: ast.AST) -> str | None:
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if _es_ruta_absoluta(node.value):
                return node.value
    return None


# ── Relleno que aparenta funcionar ──────────────────────────────────────────
#
# Esta familia de chequeos no busca código roto: busca código que corre entero
# y entrega números equivocados sin lanzar nada. Es lo que produce un traductor
# cuando no supo resolver algo y no quiso decirlo. El estándar del proyecto es
# que un hueco sea `raise NotImplementedError(...)` — ruidoso y localizable —,
# nunca un DataFrame vacío ni un `except:` que se traga el fallo.

_PLACEHOLDER_WORDS = re.compile(
    r"(?i)\b(placeholder|marcador de posici[oó]n|por ahora se deja|se completar[ií]a)\b"
)


def _placeholder_comment(src: str) -> str | None:
    """Comentario que anuncia un relleno.

    Se tokeniza en vez de buscar '#' en el texto: así un '#' dentro de un
    string (un literal de SQL, un nombre de columna) no cuenta como comentario.
    """
    import io
    import tokenize

    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(src).readline))
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return None
    for tok in tokens:
        if tok.type == tokenize.COMMENT and _PLACEHOLDER_WORDS.search(tok.string):
            return tok.string.strip()[:100]
    return None


def _is_empty_frame_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call) or node.args or node.keywords:
        return False
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr == "DataFrame"
    return isinstance(func, ast.Name) and func.id == "DataFrame"


def _empty_frame_guard(trees: list[ast.AST]) -> str | None:
    """``x = pd.DataFrame()`` y después ``if len(x) > 0:`` — la rama muere.

    Es el patrón exacto que produce cifras faltantes sin una sola excepción: el
    traductor deja el DataFrame vacío "para que lo cargue el revisor" y el
    resto del nodo se saltea en silencio.

    Solo se marca si el nombre se asigna UNA vez en todo el nodo. Un acumulador
    (``out = pd.DataFrame()`` … ``out = pd.concat(...)``) se reasigna, y ahí el
    guard sí puede entrar: no es este bug.
    """
    assign_count: dict[str, int] = {}
    empty: set[str] = set()
    for tree in trees:
        for node in ast.walk(tree):
            targets: list[ast.expr] = []
            if isinstance(node, ast.Assign):
                targets = list(node.targets)
            elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
                targets = [node.target]
            elif isinstance(node, (ast.For, ast.AsyncFor)):
                targets = [node.target]
            for target in targets:
                for sub in ast.walk(target):
                    if isinstance(sub, ast.Name):
                        assign_count[sub.id] = assign_count.get(sub.id, 0) + 1
            if (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and _is_empty_frame_call(node.value)
            ):
                empty.add(node.targets[0].id)

    suspect = {name for name in empty if assign_count.get(name, 0) == 1}
    if not suspect:
        return None
    for tree in trees:
        for node in ast.walk(tree):
            if not isinstance(node, (ast.If, ast.IfExp)):
                continue
            for sub in ast.walk(node.test):
                if isinstance(sub, ast.Name) and sub.id in suspect:
                    return sub.id
    return None


def _bare_except(tree: ast.AST) -> int | None:
    """``except:`` sin tipo — convierte un fallo real en un dato faltante."""
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler) and node.type is None:
            return node.lineno
    return None


def _is_noise_stmt(stmt: ast.stmt) -> bool:
    """¿La sentencia solo hace ruido (print/log/pass) sin re-lanzar ni marcar?"""
    if isinstance(stmt, ast.Pass):
        return True
    if isinstance(stmt, ast.Expr):
        if isinstance(stmt.value, ast.Constant):
            return True  # docstring/comentario disfrazado
        call = stmt.value
        if isinstance(call, ast.Call):
            func = call.func
            if isinstance(func, ast.Name) and func.id in ("print", "_log"):
                return True
            if isinstance(func, ast.Attribute):
                root = func.value
                if isinstance(root, ast.Name) and root.id in ("logging", "logger", "log"):
                    return True
    return False


def _swallowed_exception(tree: ast.AST) -> int | None:
    """``except Exception as e: print(e)`` — el hueco silencioso REAL de
    producción (CodeTask-jo2ncH7bTsseLYP8): el handler tiene tipo, así que
    ``bare_except`` no lo ve, pero su cuerpo solo imprime y sigue — todos los
    chequeos pasan y el nodo entrega datos incompletos sin fallar.

    Falso positivo curado: un handler que re-lanza (``raise``), retorna, o
    asigna algo (marca el fallo en un dato) NO se marca.
    """
    for node in ast.walk(tree):
        if not isinstance(node, ast.ExceptHandler) or node.type is None:
            continue
        if node.body and all(_is_noise_stmt(s) for s in node.body):
            return node.lineno
    return None


def hoist_cell_imports(nt: NodeTranslation) -> NodeTranslation:
    """Mueve al campo ``imports`` los ``import`` de nivel módulo de las celdas.

    El contrato dice que los imports van en ``imports`` y el chequeo
    ``import_in_cell`` lo hace cumplir. El problema no era la regla sino su
    precio: en Síntesis_M_CR18 el intento que cubría el 98% de S2_06_Bonos
    (194 celdas) se descartó entero por UN ``from pathlib import Path`` en la
    celda 193, y el reintento —que re-emite el nodo completo— volvió con el 24%.
    La regla se cumple igual moviendo la línea, que es lo mismo que hace el
    ensamblador con las que sí vienen declaradas.

    Solo statements de nivel módulo cuyas líneas no comparte ningún otro
    statement (``import os; x = 1`` se queda donde está: borrar la línea se
    llevaría el ``x``). Los imports relativos tampoco suben — en un notebook no
    resuelven, y ``unresolvable_import`` es el chequeo que tiene que verlos.

    Devuelve el mismo objeto si no había nada que mover.
    """
    nuevas: list[str] = []
    subidos: list[str] = []
    imports = list(nt.imports)
    for cell in nt.cells:
        try:
            tree = parse_generated(cell)
        except SyntaxError:
            nuevas.append(cell)
            continue

        def _rango(node: ast.stmt) -> set[int]:
            return set(range(node.lineno, (node.end_lineno or node.lineno) + 1))

        candidatos = [
            node
            for node in tree.body
            if isinstance(node, (ast.Import, ast.ImportFrom))
            and not (isinstance(node, ast.ImportFrom) and node.level)
        ]
        ocupadas: set[int] = set()
        for node in tree.body:
            if node not in candidatos:
                ocupadas |= _rango(node)
        drop: set[int] = set()
        lineas: list[str] = []
        for node in candidatos:
            rango = _rango(node)
            if rango & ocupadas:
                continue  # comparte línea con código: se queda y lo reporta el chequeo
            drop |= rango
            lineas.append(ast.unparse(node))
        if not drop:
            nuevas.append(cell)
            continue
        subidos.extend(lineas)
        imports.extend(l for l in lineas if l not in imports)
        nuevas.append(
            "\n".join(
                l for i, l in enumerate(cell.splitlines(), 1) if i not in drop
            )
        )
    if not subidos:
        return nt
    aviso = (
        "autofix: imports movidos de la celda al encabezado del notebook: "
        + ", ".join(f"'{l}'" for l in dict.fromkeys(subidos))
    )
    return nt.model_copy(
        update={"cells": nuevas, "imports": imports, "warnings": [*nt.warnings, aviso]}
    )


def strip_self_assignments(nt: NodeTranslation) -> NodeTranslation:
    """Elimina líneas ``X = X`` de nivel módulo antes del chequeo estático.

    Es el tic más frecuente del traductor (13 de 20 rechazos de una corrida
    real): "declara" parámetros de macro SAS con una autoasignación que el
    retry con aviso no corrige. Borrarla es semánticamente neutro — si ``X``
    existe la línea es un no-op; si no existe, el NameError salta igual en el
    primer uso real. Solo statements de nivel módulo y de una línea: dentro de
    un bloque, borrar la única sentencia dejaría un cuerpo vacío.

    Devuelve el mismo objeto si no había nada que sacar.
    """
    new_cells: list[str] = []
    removed: list[str] = []
    for cell in nt.cells:
        try:
            tree = parse_generated(cell)
        except SyntaxError:
            new_cells.append(cell)
            continue
        drop = {
            node.lineno
            for node in tree.body
            if isinstance(node, ast.Assign)
            and node.lineno == node.end_lineno
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and isinstance(node.value, ast.Name)
            and node.targets[0].id == node.value.id
        }
        if not drop:
            new_cells.append(cell)
            continue
        lines = cell.splitlines()
        removed.extend(lines[n - 1].strip() for n in sorted(drop))
        new_cells.append("\n".join(l for i, l in enumerate(lines, 1) if i not in drop))
    if not removed:
        return nt
    aviso = (
        "autofix: se eliminaron autoasignaciones sin efecto: "
        + ", ".join(f"'{r}'" for r in removed)
    )
    return nt.model_copy(update={"cells": new_cells, "warnings": [*nt.warnings, aviso]})


# Raíz del árbol de datos del workspace. Es la convención ÚNICA del proyecto:
# la declara el prompt de traducción y la aplica este autofix, así el notebook
# no termina con `Path("data")` en un nodo y `Path("datos")` en el de al lado.
DATA_ROOT_DEFAULT = "data"

_DRIVE = re.compile(r"[A-Za-z]:")


def _quoted(segment: str) -> str:
    return '"' + segment.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _ruta_relativa_expr(text: str, data_root: str) -> str:
    """``/samba/…/INFO_AUX/x.xlsx`` → ``Path("data") / "INFO_AUX" / "x.xlsx"``.

    Se conserva la carpeta contenedora y no el árbol entero: ``INFO_AUX`` o
    ``CONTROLES`` dicen algo de qué es el archivo y desambiguan dos homónimos,
    mientras que ``/samba/BCCH/GEM_DCNI/02_CNSI/…`` es la topología del
    servidor SAS, que no se replica en el workspace. La ruta original no se
    pierde: viaja en ``warnings``.
    """
    partes = [p for p in re.split(r"[\\/]+", text.strip()) if p not in ("", ".", "..")]
    if partes and _DRIVE.fullmatch(partes[0]):
        partes = partes[1:]  # la unidad de Windows no es una carpeta
    if not partes:
        return ""
    segmentos = [data_root]
    if len(partes) >= 2 and partes[-2] != data_root:
        segmentos.append(partes[-2])
    segmentos.append(partes[-1])
    return " / ".join(
        [f"Path({_quoted(segmentos[0])})", *(_quoted(s) for s in segmentos[1:])]
    )


def _rewrite_abs_paths(src: str, data_root: str) -> tuple[str, list[tuple[str, str]]]:
    """Devuelve ``(celda reescrita, [(ruta original, expresión nueva)])``.

    Sustitución TEXTUAL sobre las posiciones del AST, no ``ast.unparse`` del
    árbol completo: la celda conserva sus comentarios y su formato — que en
    este proyecto llevan el comentario del SAS y la regla de negocio.
    """
    try:
        tree = parse_generated(src)
    except SyntaxError:
        return src, []
    # Dentro de una f-string el literal es un TROZO del string, no el string:
    # reemplazarlo por un `Path(...)` produciría basura. No se les registra
    # padre, y sin padre aprobado no se tocan.
    padres: dict[int, ast.AST] = {}
    for padre in ast.walk(tree):
        if isinstance(padre, ast.JoinedStr):
            continue
        for hijo in ast.iter_child_nodes(padre):
            padres[id(hijo)] = padre

    objetivos: list[tuple[ast.Constant, str]] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
            continue
        if not _es_ruta_absoluta(node.value):
            continue
        padre = padres.get(id(node))
        # Solo donde cambiar el str por un Path es seguro: argumento de llamada
        # (`pd.read_excel("/abs/x.xlsx")`) y valor de una asignación simple
        # (`ruta = "/abs/x.xlsx"`). En una concatenación (`"/abs/" + nombre`)
        # un Path revienta la expresión: ahí no se toca y lo rechaza el
        # chequeo, que manda el nodo al reintento con el motivo exacto.
        if not isinstance(padre, (ast.Call, ast.keyword, ast.Assign)):
            continue
        if isinstance(padre, ast.Assign) and padre.value is not node:
            continue
        if isinstance(padre, ast.Call) and node not in padre.args:
            continue
        expr = _ruta_relativa_expr(node.value, data_root)
        if expr:
            objetivos.append((node, expr))
    if not objetivos:
        return src, []

    lineas = src.splitlines(keepends=True)
    cambios: list[tuple[str, str]] = []
    # De atrás hacia adelante: reescribir una posición no invalida las que
    # quedan por delante (empiezan antes en el mismo texto).
    for node, expr in sorted(
        objetivos, key=lambda t: (t[0].lineno, t[0].col_offset), reverse=True
    ):
        primera, ultima = node.lineno - 1, (node.end_lineno or node.lineno) - 1
        if not (0 <= primera <= ultima < len(lineas)):
            continue
        # col_offset del AST cuenta BYTES utf-8, no caracteres: una tilde en un
        # comentario de la misma línea corre el índice.
        cabeza = lineas[primera].encode()[: node.col_offset].decode()
        cola = lineas[ultima].encode()[node.end_col_offset :].decode()
        lineas[primera : ultima + 1] = [cabeza + expr + cola]
        cambios.append((node.value, expr))
    return "".join(lineas), cambios


def relativize_absolute_paths(
    nt: NodeTranslation, data_root: str = DATA_ROOT_DEFAULT
) -> NodeTranslation:
    """Reescribe rutas absolutas literales a rutas relativas con ``pathlib``.

    La regla existe desde siempre —está en el prompt y la hace cumplir el
    chequeo ``absolute_path``—, pero el precio de romperla era un nodo entero:
    en Síntesis_M_CR18, S1_b agotó sus 3 intentos rebotando entre
    ``absolute_path`` (t1, t3) e ``incomplete_translation`` (t2). Cada rechazo
    re-emite un nodo de 19 tablas, y arreglar un extremo rompía el otro. La
    reescritura es mecánica y no necesita al modelo: se hace acá y el intento
    se aprovecha.

    De paso unifica la convención. Los dos nodos del lote que SÍ pasaron el
    gate la inventaron cada uno por su lado (``Path("data") / "CONTROLES"`` y
    ``Path("datos")``), porque el prompt pedía "ruta relativa" sin decir cuál:
    dos árboles de datos distintos en el mismo notebook.

    Devuelve el mismo objeto si no había ninguna ruta absoluta reescribible.
    """
    nuevas: list[str] = []
    cambios: list[tuple[str, str]] = []
    for cell in nt.cells:
        reescrita, hechos = _rewrite_abs_paths(cell, data_root)
        nuevas.append(reescrita)
        cambios.extend(hechos)
    if not cambios:
        return nt
    aviso = "autofix: rutas absolutas reescritas a relativas al workspace: " + ", ".join(
        f"'{orig}' → {expr}" for orig, expr in dict(cambios).items()
    )
    imports = list(nt.imports)
    if "from pathlib import Path" not in imports:
        imports.append("from pathlib import Path")
    return nt.model_copy(
        update={"cells": nuevas, "imports": imports, "warnings": [*nt.warnings, aviso]}
    )


def _self_assignment(tree: ast.AST) -> str | None:
    """``t_sectorizacion = t_sectorizacion``.

    El traductor lo escribe para "declarar" que el nombre viene de otro nodo.
    No declara nada: o el nombre ya existe y la línea sobra, o no existe y esto
    es un NameError disfrazado de contrato.
    """
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and isinstance(node.value, ast.Name)
            and node.targets[0].id == node.value.id
        ):
            return node.targets[0].id
    return None


_WHERE_NOOP = re.compile(r"(?is)\bwhere\s+1\s*=\s*1\b(?!.*?\b(and|or)\b)")


def _sql_no_op(tree: ast.AST) -> str | None:
    """``WHERE 1=1`` sin ningún predicado detrás: el filtro del SAS se perdió."""
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and _WHERE_NOOP.search(node.value)
        ):
            return " ".join(node.value.split())[:100]
    return None


def _calls_iterrows(node: ast.AST) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute) \
                and sub.func.attr in ("iterrows", "itertuples"):
            return True
    return False


def _row_by_row_write(tree: ast.AST) -> str | None:
    """``for _, row in df.iterrows(): conn.execute(INSERT ...)``.

    Un round-trip por fila contra la base. La traducción correcta de un APPEND
    de SAS es una escritura masiva (``to_sql`` fuera del loop, o executemany).
    """
    for node in ast.walk(tree):
        if not isinstance(node, (ast.For, ast.AsyncFor)) or not _calls_iterrows(node.iter):
            continue
        for inner in ast.walk(node):
            if isinstance(inner, ast.Call) and isinstance(inner.func, ast.Attribute) \
                    and inner.func.attr in ("execute", "executemany", "to_sql"):
                return inner.func.attr
    return None


def _replace_write(tree: ast.AST, creadas: set[str] = frozenset()) -> str | None:
    """Tabla de un ``to_sql(..., if_exists="replace")`` que no lo tiene permitido.

    ``replace`` es DROP + CREATE: se lleva índices, permisos y tipos de una
    tabla de negocio, y el reemplazo estilo SAS se replica con ``DELETE FROM``
    sin WHERE + append. Hay dos excepciones, y las dos son tablas sin DDL
    previo que preservar:

    - una tabla TEMPORAL del server (``#tmp`` local, ``##tmp`` global): muere
      con la sesión y es la única forma de materializar un ``WORK.X`` para que
      el DELETE/JOIN corra del lado de la base — justo lo que promete
      ``translation.default_target: sql``, donde WORK es un schema temporal del
      server y no memoria del proceso. Sin esta excepción el nodo quedaba sin
      salida legal: ``4b-Clasif Analiticos Predef_mod`` gastó sus 3 intentos
      contra esta regla traduciendo un ``DELETE ... WHERE EXISTS`` correlacionado
      por 5 columnas contra un dataset WORK, cuya única alternativa era un
      round-trip por fila;
    - una tabla que el propio flujo CREA (``creadas``, del plan): el SAS la
      arma con ``CREATE TABLE lib.t AS`` en cada corrida y no es un insumo que
      exista en la base. Ahí ``DELETE FROM`` no tiene qué vaciar y revienta la
      primera vez.

    El chequeo es por AST y no por substring: ``if_exists="replace"`` en un
    string de ayuda o en un nombre de variable no es una escritura.
    """
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if not (isinstance(node.func, ast.Attribute) and node.func.attr == "to_sql"):
            continue
        # `if_exists` es el 4º posicional de DataFrame.to_sql(name, con, schema,
        # if_exists), aunque en la práctica siempre viaja por nombre.
        valores = [kw.value for kw in node.keywords if kw.arg == "if_exists"]
        if len(node.args) > 3:
            valores.append(node.args[3])
        if not any(
            isinstance(v, ast.Constant) and v.value == "replace" for v in valores
        ):
            continue
        nombre = node.args[0] if node.args else None
        if isinstance(nombre, ast.Constant) and isinstance(nombre.value, str):
            if nombre.value.startswith("#"):
                continue  # tabla temporal del server: no hay DDL que destruir
            if nombre.value.split(".")[-1].upper() in creadas:
                continue  # la crea el flujo: tampoco hay DDL previo
            return nombre.value
        return "<nombre no literal>"
    return None


def _call_uses_engine(call: ast.Call) -> bool:
    """¿Algún argumento (posicional o con nombre) de la llamada es `engine`?"""
    valores = [*call.args, *(kw.value for kw in call.keywords)]
    return any(isinstance(v, ast.Name) and v.id == "engine" for v in valores)


def _temp_table_wrong_conn(tree: ast.AST) -> str | None:
    """Llamada que toca una tabla `#` usando `engine` en vez de `work_conn`.

    Es el bug exacto de 7 de 12 temporales de un notebook real
    (Proc_Salidas_Gob_REV/NB-02): `to_sql("#tmp_x", engine, ...)` toma una
    conexión del pool y la devuelve al terminar; el SQL siguiente corre en
    OTRA conexión y muere con "Invalid object name '#tmp_x'" — una `#local`
    de SQL Server vive solo en la sesión que la creó. Chequeo por llamada
    (AST): el `#` y el `engine` tienen que convivir en la MISMA llamada; el
    SQL transportado en variables lejanas queda para el verificador LLM y la
    auditoría.
    """
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not _call_uses_engine(node):
            continue
        if isinstance(node.func, ast.Attribute) and node.func.attr == "to_sql":
            nombre = node.args[0] if node.args else None
            for kw in node.keywords:
                if kw.arg == "name":
                    nombre = kw.value
            if isinstance(nombre, ast.Constant) and isinstance(nombre.value, str) \
                    and nombre.value.startswith("#"):
                return f"to_sql('{nombre.value}', engine, ...)"
        for flat in _sql_text_literals(node):
            if _SQL_TEMP_TABLE_REF.search(flat):
                return flat.strip().split("\n")[0][:70]
    return None


def _temp_table_usage(tree: ast.AST) -> str | None:
    """Primer uso de una tabla `#` o de `work_conn` en el árbol, o None.

    Para la estrategia `dataframe`: el plan dijo que los WORK bajan a memoria,
    así que ninguna celda del nodo puede crear ni consultar temporales del
    server (ni usar la conexión de sesión, que el bootstrap no va a definir).
    """
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == "work_conn":
            return "work_conn"
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr == "to_sql" and node.args:
            nombre = node.args[0]
            if isinstance(nombre, ast.Constant) and isinstance(nombre.value, str) \
                    and nombre.value.startswith("#"):
                return f"to_sql('{nombre.value}', ...)"
    for flat in _sql_text_literals(tree):
        if _SQL_TEMP_TABLE_REF.search(flat):
            return flat.strip().split("\n")[0][:70]
    return None


# Referencia calificada a una tabla dentro de un literal SQL: `ALIAS.TABLA` o
# `ALIAS.schema.TABLA`. Solo se mira dentro de strings (ahí vive el SQL) y solo
# cuenta si el alias está declarado en db_connections.yaml — de lo contrario
# `pd.read_sql` o `Path.name` darían match.
_TABLE_REF = re.compile(r"\b(\w+)\.(?:(\w+)\.)?(\w+)\b")


def _sql_text_literals(tree: ast.AST) -> list[str]:
    """Los literales de texto del árbol, con las interpolaciones marcadas.

    Las partes constantes de un f-string se aplanan con el mismo centinela que
    usa ``_fstring_sql``, y NO se emiten además por separado: sin eso,
    ``f"FROM TABLAS.BD_R{ANIO}"`` aportaría el fragmento ``"FROM TABLAS.BD_R"``
    y ``BD_R`` pasaría por nombre de tabla completo.
    """
    partes_de_fstring = {
        id(v) for node in ast.walk(tree) if isinstance(node, ast.JoinedStr)
        for v in node.values
    }
    out: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            out.append("".join(
                v.value if isinstance(v, ast.Constant) and isinstance(v.value, str)
                else _PLACEHOLDER
                for v in node.values
            ))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) \
                and id(node) not in partes_de_fstring:
            out.append(node.value)
    return out


def _unknown_table_refs(tree: ast.AST, catalog: dict[str, set[str]]) -> list[str]:
    """Tablas nombradas con un alias declarado que el catálogo no conoce.

    El traductor ve un nodo por vez y no tiene cómo saber si ``COMPARA_PROGRAMA``
    es una tabla de la base o un dataset WORK que dejó otro nodo en memoria. Ante
    la duda inventa la tabla: dos nodos de una corrida real emitieron
    ``FROM GOBGENER.dbo.COMPARA_PROGRAMA`` y ``DELETE FROM
    GOBGENER.dbo.ANALIT_FIJO_CLAS`` contra tablas que no existen, pasaron todos
    los chequeos estáticos y habrían fallado recién contra la base con "invalid
    object name".

    Conservador por diseño: solo mira alias declarados CON catálogo de tablas,
    solo dentro de literales de texto, y se calla si el nombre lo arma una macro
    var (``FROM TABLAS.BD_R{ANIO}``), que no se puede validar de antemano.
    """
    if not catalog:
        return []
    malas: list[str] = []
    for flat in _sql_text_literals(tree):
        for m in _TABLE_REF.finditer(flat):
            tablas = catalog.get(m.group(1).upper())
            if not tablas:
                continue
            # Nombre armado con una macro var: no es validable. Dos formas —
            # el centinela pegado al match (`BD_R{ANIO}`), y el centinela como
            # componente entero (`TABLAS.dbo.{tabla}`), donde el regex se
            # repliega al match de DOS partes y deja el punto en el medio:
            # sin esta segunda rama el esquema se reportaba como tabla
            # fantasma ('TABLAS.dbo' en S2_01 de Síntesis_M_CR18).
            resto = flat[m.end():]
            if resto[:1] in (_PLACEHOLDER, _NOMBRE_PLACEHOLDER):
                continue
            if resto[:1] == "." and resto[1:2] in (_PLACEHOLDER, _NOMBRE_PLACEHOLDER):
                continue
            if m.group(3).upper() in tablas:
                continue
            if m.group(0) not in malas:
                malas.append(m.group(0))
    return malas


def _import_resolvable(name: str, allowed: frozenset[str] | set[str]) -> bool:
    """¿El import es legítimo en el código destino?

    stdlib ∪ allowlist deciden sin mirar el entorno local; ``find_spec`` queda
    como fallback para lo instalado acá que no está declarado (pasa, pero el
    requirements.txt no lo documenta — la allowlist es el contrato).
    """
    if name == ".":
        return False
    if name in sys.stdlib_module_names or name in allowed:
        return True
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _shadowed_parameters(cells: list[str], macro_params: Iterable[str]) -> list[str]:
    """Parámetros del notebook que el nodo se REASIGNA en el ámbito global.

    La celda ``parameters`` define las macro vars del SAS con el valor del
    proyecto (o inyectado por papermill). Un nodo que arriba de todo escribe
    ``Year = 2024`` la tapa: el notebook queda clavado en 2024 diga lo que diga
    ``run.macro_params``, y nadie se entera porque el código corre perfecto.

    Solo el nivel superior de cada celda: una variable local con el mismo
    nombre dentro de un ``def`` no le tapa nada a nadie.
    """
    objetivo = {str(v) for v in macro_params if str(v).strip()}
    if not objetivo:
        return []
    pisados: list[str] = []
    for cell in cells:
        try:
            tree = parse_generated(cell)
        except SyntaxError:
            continue  # ya lo reporta el chequeo de sintaxis, con mejor mensaje
        for stmt in tree.body:
            for name in sorted(bound_names(stmt) & objetivo):
                if name not in pisados:
                    pisados.append(name)
    return pisados


def _dataset_file_read(tree: ast.AST) -> str | None:
    """Lectura de disco de un ``.sas7bdat`` — la ruta ya es una tabla.

    Dos formas, las dos vistas en traducciones reales: la llamada
    (``pyreadstat.read_sas7bdat(...)``, ``pd.read_sas(...)``) y el literal con
    la ruta relativizada (``Path("data") / "02_PRE_SINTESIS" /
    "BD_CTSI_CIERRE.sas7bdat"``). Se busca cualquiera de las dos: el nodo que
    arma la ruta pero lee con otra función igual depende de un archivo que en
    este proyecto no existe.
    """
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            nombre = (
                node.func.attr
                if isinstance(node.func, ast.Attribute)
                else node.func.id
                if isinstance(node.func, ast.Name)
                else ""
            )
            if nombre in ("read_sas", "read_sas7bdat", "read_file"):
                return f"{nombre}(...)"
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and node.value.lower().endswith((".sas7bdat", ".sas7bvew", ".xpt"))
        ):
            return node.value
    return None


def check_node_translation_all(
    nt: NodeTranslation,
    allowed_imports: Iterable[str] | None = None,
    macro_params: Iterable[str] | None = None,
    known_tables: dict[str, set[str]] | None = None,
    *,
    temp_table_strategy: str | None = None,
    dataset_file_tables: Iterable[dict] | None = None,
    created_tables: Iterable[str] | None = None,
) -> list[NodeAssemblyFailure]:
    """TODAS las fallas estáticas del nodo (deduplicadas), no solo la primera.

    Devolver solo la primera obligaba al retry a jugar al gato y al ratón: un
    nodo con 4 problemas gastaba 4 rondas de LLM para enterarse de a uno. Con
    la lista completa se corrige en una.

    ``macro_params``: los del target en el plan. Sin ellos el chequeo de
    parámetros pisados no corre — no es que el nodo no tenga ninguno.

    ``known_tables``: alias de BD → tablas que existen de verdad
    (db_connections.yaml + las que el plan declara como ``output_tables``).
    Sin catálogo el chequeo de tablas inventadas no corre.

    ``temp_table_strategy``: la del nodo según el plan (decisión
    B4d:temp-tables, override por nodo ya resuelto). ``None`` = sin decisión
    (callers legados, stubs): los chequeos de temporales no corren.

    ``dataset_file_tables``: los ``.sas7bdat`` que el nodo cita por ruta y que
    la decisión B4e declaró tablas de la base. Vacío = no hay ninguno
    declarado y leer un archivo es legítimo.

    ``created_tables``: las tablas de librería que ESTE nodo crea de cero
    (``core.planning.created_tables``: nadie las leyó antes). Sobre ellas el
    reemplazo SÍ es DROP + CREATE —``if_exists="replace"``, ``SELECT ... INTO``
    tras un ``DROP TABLE IF EXISTS``— porque no hay DDL previo que preservar y
    el ``DELETE FROM`` de la regla general revienta la primera corrida.
    """
    allowed = frozenset(allowed_imports) if allowed_imports is not None \
        else DEFAULT_ALLOWED_IMPORTS
    # Se comparan por nombre pelado y en mayúsculas: el plan las declara
    # calificadas (``TABLAS.SIFMI``) y el código las nombra como las escribe
    # SQLAlchemy (``to_sql("SIFMI", schema="dbo")``, ``TABLAS.dbo.SIFMI``).
    creadas = {
        parte.upper()
        for t in (created_tables or [])
        for parte in (str(t), str(t).split(".")[-1])
    }
    if not any(cell.strip() for cell in nt.cells):
        return [NodeAssemblyFailure(nt.node_id, "empty_translation", "sin celdas de código")]

    failures: list[NodeAssemblyFailure] = []

    def add(reason: str, detail: str) -> None:
        failure = NodeAssemblyFailure(nt.node_id, reason, detail)
        if failure not in failures:
            failures.append(failure)

    for name in _shadowed_parameters(list(nt.cells), macro_params or []):
        add(
            "shadows_parameter",
            f"el nodo reasigna '{name}', que es un parámetro del notebook "
            f"(macro var &{name} del SAS, definida en la celda 'parameters'). "
            "Se usa tal como viene; darle un valor acá clava el notebook en ese "
            "valor y hace que run.macro_params no sirva para nada",
        )

    sources = list(nt.imports) + list(nt.cells)
    for src in sources:
        # Substrings prohibidos sobre el fuente SIN comentarios (un comentario
        # que menciona drop table no es un DROP TABLE). Los secretos, sobre el
        # fuente CRUDO: una credencial en un comentario sigue siendo un leak.
        code_only = strip_comments(src).lower()
        for token in FORBIDDEN_SUBSTRINGS:
            if token in code_only:
                add("forbidden_pattern", f"patrón prohibido '{token}'")
        for m in _DROP_TABLE.finditer(code_only):
            if _tabla_dropeada(code_only, m.end()) in creadas:
                continue  # tabla que el flujo crea: no hay DDL previo que destruir
            add(
                "forbidden_pattern",
                "DROP TABLE destruye DDL (permisos, índices) — el reemplazo "
                "estilo SAS es DELETE FROM sin WHERE + append. Las excepciones "
                "son una tabla TEMPORAL del server, con el # LITERAL en el SQL "
                "(DROP TABLE IF EXISTS #x antes del SELECT INTO #x, que hace "
                "re-ejecutable la celda; para varios vale un loop sobre "
                "literales #: for t in [\"#a\", \"#b\"]: "
                "...execute(text(f\"DROP TABLE IF EXISTS {t}\"))), y una tabla "
                "que ESTE nodo crea de cero — el plan las declara en "
                "created_tables",
            )
        for pattern in _SECRET_PATTERNS:
            m = pattern.search(src)
            if m:
                add(
                    "secret_detected",
                    f"posible credencial literal en el código: '{m.group(0)[:30]}…' — "
                    "usar variables de entorno",
                )

    for i, cell in enumerate(nt.cells):
        comment = _placeholder_comment(cell)
        if comment is not None:
            add(
                "placeholder_stub",
                f"celda {i}: relleno anunciado en un comentario ({comment}). Un hueco "
                "va como raise NotImplementedError(...) — falla fuerte y se ve — "
                "nunca como valor vacío que el resto del código consume",
            )

    # Una celda con error de sintaxis se reporta y se excluye del análisis AST;
    # las demás celdas se siguen chequeando — el retry recibe el panorama entero.
    trees: list[ast.AST] = []
    cell_trees: list[tuple[int, ast.AST]] = []
    for i, cell in enumerate(nt.cells):
        try:
            tree = parse_generated(cell)
        except SyntaxError as exc:
            add("syntax_error", f"celda {i}: {exc.msg} (línea {exc.lineno})")
            continue
        trees.append(tree)
        cell_trees.append((i, tree))
    for line in nt.imports:
        try:
            trees.append(parse_generated(line))
        except SyntaxError as exc:
            add("syntax_error", f"import inválido '{line}': {exc.msg}")

    # El contrato dice que los imports van en `imports` (el ensamblador los
    # agrega a la celda de configuración, deduplicados). Un import dentro de
    # una celda escapa a ese dedupe y a la allowlist visible del requirements.
    for i, tree in cell_trees:
        if any(isinstance(n, (ast.Import, ast.ImportFrom)) for n in ast.walk(tree)):
            add(
                "import_in_cell",
                f"celda {i}: import dentro de la celda — va en el campo "
                "`imports` del NodeTranslation, no en el código",
            )

    escape_row_loop = any(_ESCAPE_ROW_LOOP.search(c) for c in nt.cells)
    roots: set[str] = set()
    for tree in trees:
        bind = _sql_con_binds(tree)
        if bind is not None:
            add(
                "forbidden_pattern",
                f"bind '{bind}' en el SQL: el valor va INTERPOLADO en el string "
                "como literal controlado (`{int(ANIO)}` para números, "
                "`'{fuente}'` para strings) y el statement se ejecuta con "
                "`conn.execute(text(sql))` — sin dict de parámetros. pyodbc "
                "ejecuta todo statement con binds vía sp_prepexec: una #tmp "
                "creada así muere con ese scope y la celda siguiente revienta "
                "con 'Invalid object name'. Es UNA sola forma de armar SQL en "
                "todo el proyecto, y deja la consulta legible con su valor "
                "puesto para el revisor",
            )
        sql = _sql_with_dead_placeholder(tree)
        if sql is not None:
            add(
                "forbidden_pattern",
                f"'{sql}' en un string SQL que no es f-string: las llaves viajan "
                "literales a la base. Si el nombre es dinámico, poné la `f`; si "
                "es un valor, va como bind param",
            )
        detalle = _drop_interpolado_no_temporal(tree)
        if detalle is not None:
            add("forbidden_pattern", detalle)
        path = _absolute_path_literal(tree)
        if path is not None:
            add(
                "absolute_path",
                f"ruta absoluta literal '{path[:60]}' — el estándar es ruta "
                "relativa al workspace (declarar el cambio en warnings)",
            )
        lineno = _bare_except(tree)
        if lineno is not None:
            add(
                "bare_except",
                f"'except:' desnudo (línea {lineno}) — convierte un fallo real en "
                "un dato faltante silencioso; capturar la excepción concreta o "
                "dejar que propague",
            )
        name = _self_assignment(tree)
        if name is not None:
            add(
                "self_assignment",
                f"'{name} = {name}' no declara nada: si el nombre viene de un nodo "
                "anterior, la línea sobra; si no viene, es un NameError disfrazado",
            )
        sql = _sql_no_op(tree)
        if sql is not None:
            add(
                "sql_no_op",
                f"'WHERE 1=1' sin predicados: {sql} — el filtro del SAS original "
                "se perdió y la consulta trae la tabla entera",
            )
        sql = _sql_positional_placeholder(tree)
        if sql is not None:
            add(
                "sql_paramstyle",
                f"placeholder posicional '?' en el SQL: {sql} — el valor va "
                'INTERPOLADO en el string: f"... WHERE x = {int(x)}" y '
                "conn.execute(text(sql)), sin parámetros del driver",
            )
        if _exec_driver_sql_call(tree):
            add(
                "sql_paramstyle",
                "exec_driver_sql fuerza placeholders posicionales del driver — "
                "el estándar del proyecto es conn.execute(text(sql)) con el "
                "valor interpolado en el string",
            )
        lectura = _read_sql_con_params(tree)
        if lectura is not None:
            add(
                "sql_paramstyle",
                f"{lectura}: no hay `params=` que pasar — el valor va "
                "interpolado en el SQL y la lectura parametrizada corre por el "
                "execute de una conexión que la celda abre: with "
                "engine.connect() as conn: res = conn.execute(text(sql)); df = "
                "pd.DataFrame(res.fetchall(), columns=list(res.keys())). Sin "
                "parámetros, pd.read_sql(text(sql), engine) sigue estando bien",
            )
        lineno = _swallowed_exception(tree)
        if lineno is not None:
            add(
                "swallowed_exception",
                f"except cuyo cuerpo solo imprime/loguea/pasa (línea {lineno}): el "
                "fallo real se vuelve un dato faltante silencioso. Re-lanzar, "
                "capturar la excepción esperada con manejo real, o dejar propagar",
            )
        tabla = _replace_write(tree, creadas)
        if tabla is not None:
            add(
                "forbidden_pattern",
                f"to_sql('{tabla}', if_exists='replace') destruye DDL (índices, "
                "permisos, tipos) de una tabla que ya existe — el reemplazo "
                "estilo SAS es DELETE FROM sin WHERE + append. Sí admiten "
                "replace las tablas sin DDL previo: una TEMPORAL del server "
                "(nombre con '#': to_sql('#tmp_x', work_conn, ...), que muere "
                "con la sesión) y una que ESTE nodo crea de cero, si el plan la "
                "declara en created_tables",
            )
        if dataset_file_tables:
            lectura = _dataset_file_read(tree)
            if lectura is not None:
                destinos = ", ".join(
                    str(d.get("table")) for d in dataset_file_tables if d.get("table")
                )
                add(
                    "dataset_file_is_table",
                    f"el nodo lee un dataset SAS de disco ({lectura}) y el plan "
                    f"dice que esas rutas YA SON TABLAS de la base ({destinos}) "
                    "— decisión del usuario en la entrevista B4e. No hay archivo "
                    "que leer: la ruta se reemplaza por la tabla y el bloque "
                    "corre contra la base",
                )
        if temp_table_strategy == "dataframe":
            uso = _temp_table_usage(tree)
            if uso is not None:
                add(
                    "temp_table_forbidden",
                    f"el plan dice temp_table_strategy=dataframe para este nodo "
                    f"y el código usa una temporal del server: {uso}. Los WORK "
                    "bajan a DataFrame con pd.read_sql; el SQL posterior "
                    "inlinea la consulta fuente o el cruce se hace en pandas",
                )
        elif temp_table_strategy is not None:
            llamada = _temp_table_wrong_conn(tree)
            if llamada is not None:
                add(
                    "temp_table_wrong_conn",
                    f"SQL sobre una tabla '#' ejecutado con `engine`: {llamada}. "
                    "Una #tmp vive en UNA sesión y `engine` toma otra conexión "
                    "del pool — el SELECT siguiente muere con 'Invalid object "
                    "name'. Todo acceso a tablas '#' va por `work_conn` (la "
                    "define la celda de configuración; no la crees ni la "
                    "cierres)",
                )
        for ref in _unknown_table_refs(tree, known_tables or {}):
            alias = ref.split(".")[0].upper()
            add(
                "unknown_table",
                f"'{ref}': el alias {alias} está declarado en db_connections.yaml "
                f"y esa tabla no figura en su catálogo ({len(known_tables[alias])} "
                "tablas conocidas). Si el dato lo dejó otro nodo, está en memoria "
                "(usá el DataFrame) o en una tabla temporal '#tmp' — no en la BD "
                "de negocio. Si la tabla existe de verdad, falta declararla",
            )
        call = _row_by_row_write(tree)
        if call is not None and not escape_row_loop:
            add(
                "row_by_row_write",
                f"'{call}' dentro de un loop de iterrows(): un round-trip por fila. "
                "El APPEND de SAS se traduce con una escritura masiva (to_sql fuera "
                "del loop). Caso legítimo (SP por fila, API sin batch): comentario "
                "'# sas-migrator: permitir-loop-filas — <motivo>' en la celda",
            )
        roots |= _import_root_names(tree)

    frame = _empty_frame_guard(trees)
    if frame is not None:
        add(
            "empty_frame_guard",
            f"'{frame}' se asigna una sola vez, a un DataFrame vacío, y después se "
            "usa como condición: esa rama nunca corre y el nodo entrega números "
            "faltantes sin error. Cargar el dato de verdad o raise NotImplementedError",
        )

    for name in sorted(roots):
        if not _import_resolvable(name, allowed):
            add(
                "unresolvable_import",
                f"import no permitido: '{name}' — no es stdlib ni está en "
                "translation.allowed_imports (project_config.yaml)",
            )
    return failures


def check_node_translation(
    nt: NodeTranslation,
    allowed_imports: Iterable[str] | None = None,
    macro_params: Iterable[str] | None = None,
    known_tables: dict[str, set[str]] | None = None,
    *,
    temp_table_strategy: str | None = None,
    dataset_file_tables: Iterable[dict] | None = None,
    created_tables: Iterable[str] | None = None,
) -> NodeAssemblyFailure | None:
    """Primer fallo estático del nodo, o None si es ensamblable.

    Local al nodo a propósito: así lo puede correr la fase 6 apenas traduce,
    antes de persistir, y usar el ``detail`` como feedback del reintento.
    """
    failures = check_node_translation_all(
        nt, allowed_imports, macro_params, known_tables,
        temp_table_strategy=temp_table_strategy,
        dataset_file_tables=dataset_file_tables,
        created_tables=created_tables,
    )
    return failures[0] if failures else None


# ── Ensamblado ──────────────────────────────────────────────────────────────

def _canonical_nb_rel(notebook_path: str) -> str:
    name = Path(notebook_path).name
    return notebook_path if notebook_path.replace("\\", "/").startswith("output/") \
        else f"output/{name}"


def _title_cell_source(title: str, nb_targets: list[dict]) -> str:
    """Celda de título: nombre del notebook + Process Flow(s) de origen.

    El nombre del archivo es posicional (``NB-NN_<slug>``, NN = orden entre los
    flujos in-scope), así que excluir un flujo renumera a todos los siguientes.
    El ``pfd_id`` del .egp es el único identificador estable, y hasta acá no
    aparecía en ningún artefacto posterior a fase 5: para saber qué flujo era
    un notebook había que cruzar ``flow_summary.node_ids`` contra el plan.

    Con ``output_strategy: single`` un notebook junta varios flujos: se listan
    todos. Planes viejos sin ``pfd_id`` caen al título pelado de antes.
    """
    origins: list[tuple[str, str]] = []
    for target in nb_targets:
        pfd_id = str(target.get("pfd_id") or "")
        origin = (pfd_id, str(target.get("pfd_label") or ""))
        if pfd_id and origin not in origins:
            origins.append(origin)
    if not origins:
        return f"# {title}"
    lines = "\n".join(
        f"Process Flow SAS: **{label or pfd_id}** — `{pfd_id}`" for pfd_id, label in origins
    )
    return f"# {title}\n\n{lines}"


def _parameters_cell(nb_targets: list[dict], values: dict | None = None):
    """Celda de parámetros del notebook, o None si el flujo no usa macro vars.

    Las macro vars de SAS (``&ANIO``) se resuelven fuera del .egp —autoexec del
    servidor, prompts de EG, la sesión del analista—, así que su valor no está
    en ningún artefacto. Fijarlas como literal en medio del código convertiría
    un proceso parametrizado por período en uno que solo sirve para un período.

    Van arriba, en una celda con la tag ``parameters``: es la convención de
    papermill, así que además quedan inyectables desde afuera sin editar el
    notebook.

    El valor se busca SIN distinguir mayúsculas: en SAS el símbolo se guarda
    normalizado, así que ``&Year`` y ``&YEAR`` son la misma variable. En Python
    son dos nombres distintos y las dos se definen —el código traducido usa la
    grafía que traía el SAS—, pero declarar ``Year`` en ``run.macro_params``
    alcanza para las dos. Con búsqueda exacta, un proyecto que escribía las dos
    formas dejaba una en ``None`` y el notebook abortaba pidiendo un parámetro
    que el usuario creía haber declarado.
    """
    nombres = sorted({
        str(v) for t in nb_targets for v in (t.get("macro_params") or []) if str(v).strip()
    })
    if not nombres:
        return None

    declarados = {str(k).lower(): v for k, v in (values or {}).items()}
    lines = [
        "# ========= Parámetros =========",
        "# Variables macro del SAS original. El .egp NO las define (venían del",
        "# entorno SAS): su valor sale de la entrevista B4 o de",
        "# project_config.yaml → run.macro_params, o se inyecta acá",
        "# (celda 'parameters' de papermill).",
        "",
    ]
    lines.extend(
        f"{name} = {declarados[name.lower()]!r}  # &{name}" if name.lower() in declarados
        else f"{name} = None  # &{name} — nadie declaró su valor"
        for name in nombres
    )
    if any(name.lower() not in declarados for name in nombres):
        # Fallar acá y con nombre propio: sin esto el None viaja hasta el filtro
        # y revienta con un TypeError de pandas que no dice qué parámetro falta.
        lines.append("")
        lines.append(
            "faltantes = [n for n, v in "
            + "{" + ", ".join(f'"{n}": {n}' for n in nombres) + "}.items() if v is None]"
        )
        lines.append(
            'if faltantes:\n'
            '    raise ValueError(f"Parámetros sin valor: {faltantes}")'
        )
    cell = nbformat.v4.new_code_cell("\n".join(lines))
    cell.metadata["tags"] = ["parameters"]
    return cell


def _macro_param_names(nb_targets: list[dict]) -> set[str]:
    return {
        str(v) for t in nb_targets for v in (t.get("macro_params") or []) if str(v).strip()
    }


def _declared_input_names(nb_targets: list[dict]) -> set[str]:
    """Nombres que el plan autoriza a usar sin haberlos definido en el notebook.

    ``input_datasets`` dice qué consume el nodo. Un dataset SAS ``WORK.VENTAS``
    llega al Python como ``ventas`` (y a veces como ``work_ventas``): ambas
    formas cuentan. Usar un nombre DECLARADO es legítimo aunque el notebook no
    lo defina — lo trae un paso previo o el flujo anterior. Usar uno que nadie
    declaró ni definió es el bug que buscamos.
    """
    names: set[str] = set()
    for target in nb_targets:
        for dataset in (target.get("input_datasets") or []):
            raw = str(dataset).strip()
            if not raw:
                continue
            names.add(raw.split(".")[-1].lower())
            names.add(raw.replace(".", "_").lower())
    return names


def _names_bound_by_imports(import_lines: list[str]) -> set[str]:
    names: set[str] = set()
    for line in import_lines:
        try:
            tree = parse_generated(line)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names |= {
                    (alias.asname or alias.name.split(".")[0]) for alias in node.names
                }
    return names


def _flag_undefined_names(
    nodes: list[NodeTranslation], known: set[str]
) -> dict[str, NodeAssemblyFailure]:
    """Marca los nodos que usan nombres que el notebook nunca define.

    Recorre en orden de ejecución acumulando lo que cada nodo deja definido. Un
    nodo marcado igual aporta sus definiciones al set: así el nodo siguiente
    se juzga por lo suyo y no arrastra la culpa del anterior — se reporta la
    causa raíz una vez, no una cascada.

    Marca, no filtra: el nodo se emite igual (con banner). Un NameError visible
    al ejecutar es preferible a un notebook al que le falta la mitad del flujo
    sin que se note.
    """
    flagged: dict[str, NodeAssemblyFailure] = {}
    visible = set(known)
    for nt in nodes:
        missing, defined = undefined_in_cells(list(nt.cells), visible)
        visible |= defined | _names_bound_by_imports(list(nt.imports))
        if missing and nt.node_id not in flagged:
            flagged[nt.node_id] = NodeAssemblyFailure(
                nt.node_id, "undefined_name",
                f"usa {len(missing)} nombre(s) que ninguna celda anterior define: "
                f"{', '.join(missing[:8])}"
                + (" …" if len(missing) > 8 else "")
                + ". Si vienen de otro nodo, ese nodo los dejó en la base (hay que "
                "leerlos con pd.read_sql) o no existen",
            )
    return flagged


# Helper `_log` que se define en la celda de configuración cuando el usuario
# aprobó el logging por celda (decisión B5b). El try/except tragado es
# deliberado y vive SOLO acá: un log jamás puede convertir una corrida buena
# en fallida. Los chequeos estáticos no analizan esta celda (solo nt.cells).
_CELL_LOGGING_SNIPPET = '''
# Logging liviano de resultados — aprobado en la entrevista (Fase 4)
_LOG_PATH = Path("log") / "__LOG_FILE__"
_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
def _log(label, value=None):
    """Una línea por celda: imprime y persiste. Jamás rompe la corrida."""
    try:
        if hasattr(value, "shape"):
            detail = f"{value.shape[0]} filas x {value.shape[1]} cols"
        elif isinstance(value, int):
            detail = f"{value} filas"
        elif value is None:
            detail = "ok"
        else:
            detail = str(value)
        line = f"[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] {label}: {detail}"
        print(line)
        with open(_LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(line + "\\n")
    except Exception:
        pass  # el log nunca puede tumbar el notebook
with open(_LOG_PATH, "a", encoding="utf-8") as _fh:
    _fh.write(f"\\n=== corrida {datetime.datetime.now():%Y-%m-%d %H:%M:%S} ===\\n")
'''


def _strip_log_calls(nt: NodeTranslation) -> NodeTranslation:
    """Elimina las llamadas ``_log(...)`` de una traducción (feature OFF).

    Defensa de coherencia para resume: ``state/translations/`` pudo generarse
    con la decisión B5b en ON y el ensamblado correr en OFF — sin esto cada
    ``_log`` caería como undefined_name. Se localizan por AST (statements Expr
    cuyo call es el nombre ``_log``) y se borran sus líneas, conservando el
    resto del texto tal cual.
    """
    changed = False
    cells: list[str] = []
    for cell in nt.cells:
        try:
            tree = parse_generated(cell)
        except SyntaxError:
            cells.append(cell)  # lo reporta el chequeo de sintaxis, no este
            continue
        drop: set[int] = set()
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Expr)
                and isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Name)
                and node.value.func.id == "_log"
            ):
                drop.update(range(node.lineno, (node.end_lineno or node.lineno) + 1))
        if not drop:
            cells.append(cell)
            continue
        changed = True
        kept = [
            line
            for i, line in enumerate(cell.splitlines(keepends=True), start=1)
            if i not in drop
        ]
        new_cell = "".join(kept)
        if new_cell.strip():
            cells.append(new_cell)
    if not changed or not cells:
        return nt  # sin _log, o el nodo era puro _log: que lo diga el chequeo
    return nt.model_copy(update={"cells": cells})


def declare_used_imports(
    nt: NodeTranslation, allowed: Iterable[str] | None = None
) -> NodeTranslation:
    """Declara en ``imports`` los módulos PERMITIDOS que las celdas ya usan.

    El tic: el modelo escribe ``pyreadstat.read_sas7bdat(...)`` —código
    correcto, librería aprobada— y se olvida de poner ``import pyreadstat`` en
    el campo ``imports``. El nodo pasa el chequeo local (que no mira nombres
    libres) y muere recién en el ensamblado por ``undefined_name``, una etapa
    que NO reintenta: 4 de los 7 bloqueos del lote 1 de Síntesis_M_CR18 eran
    esto, con ``attempts: 0``. Reintentar la traducción entera por una línea
    que se deduce del AST es la misma plata tirada que curaba
    ``strip_self_assignments``.

    Conservador por diseño: solo módulos de la allowlist (los que el usuario
    aprobó en ``translation.allowed_imports`` más los SDK de
    ``api_connections.yaml``), solo si el nombre se usa como raíz de un
    atributo (``mod.algo``) y ninguna celda ni import previo lo define. Un
    nombre libre que no es módulo permitido sigue cayendo en
    ``undefined_name``, que es lo que ese chequeo existe para ver.
    """
    permitidos = frozenset(allowed) if allowed is not None else DEFAULT_ALLOWED_IMPORTS
    if not permitidos:
        return nt
    ya = _names_bound_by_imports(list(nt.imports))
    usados: list[str] = []
    for cell in nt.cells:
        try:
            tree = parse_generated(cell)
        except SyntaxError:
            continue  # lo reporta el chequeo de sintaxis, con mejor mensaje
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id in permitidos
                and node.value.id not in ya
                and node.value.id not in usados
            ):
                usados.append(node.value.id)
    if not usados:
        return nt
    # Lo que alguna celda DEFINE con ese nombre no es un módulo faltante: un
    # `requests = ...` local haría que el import lo pise.
    definidos: set[str] = set()
    for cell in nt.cells:
        try:
            tree = parse_generated(cell)
        except SyntaxError:
            continue
        for stmt in tree.body:
            definidos |= bound_names(stmt)
    faltantes = [m for m in usados if m not in definidos]
    if not faltantes:
        return nt
    return nt.model_copy(
        update={"imports": [*nt.imports, *(f"import {m}" for m in faltantes)]}
    )


def _import_aislado(failure: NodeAssemblyFailure | None) -> bool:
    """¿Los imports de este nodo tienen que quedarse en su propia celda?"""
    return failure is not None and failure.reason == "unresolvable_import"


def _needs_engine_bootstrap(nodes: list[NodeTranslation]) -> bool:
    """¿Este notebook consume ``engine`` sin que ningún nodo lo cree?

    ``db_bootstrap`` lo decide el caller con señales de PLAN: hay conexiones
    declaradas en la entrevista, o algún target salió con estrategia de
    pushdown. Ninguna de las dos ve el caso más común: un nodo ``pandas`` que
    igual lee su entrada con ``pd.read_sql(..., engine)`` porque el dataset
    vive en una tabla de la base. En Proc_Salidas_Gob_REV eso dejó 14 nodos
    degradados por ``undefined_name: engine`` en un notebook que usaba
    ``engine`` 45 veces y no lo definía en ninguna.

    La señal se saca del código YA TRADUCIDO, que es lo único que sabe con
    certeza si el notebook toca la base. Derivarla del plan —"algún target
    tiene ``output_tables``"— es más barato y peor: un libref que apunta a una
    carpeta de ``.sas7bdat`` también produce salidas calificadas no-WORK, y
    ahí la celda de bootstrap sin ``SASMIG_DB_URL`` mata el notebook entero en
    la celda 1 para nada.

    Si algún nodo se construye su propio engine, no hace falta el bootstrap:
    manda el nodo, y agregar la celda solo sumaría un ``KeyError`` posible.
    """
    usa = define = False
    for nt in nodes:
        for cell in nt.cells:
            try:
                tree = parse_generated(cell)
            except SyntaxError:
                continue  # ya lo reporta el chequeo de sintaxis
            for sub in ast.walk(tree):
                if not isinstance(sub, ast.Name) or sub.id != "engine":
                    continue
                if isinstance(sub.ctx, ast.Load):
                    usa = True
                else:
                    define = True
    return usa and not define


def _needs_session_bootstrap(nodes: list[NodeTranslation]) -> bool:
    """¿Este notebook consume ``work_conn`` sin que ningún nodo la cree?

    Calco de ``_needs_engine_bootstrap`` para la conexión de sesión de las
    tablas temporales (estrategia session_sql). La señal sale del código YA
    TRADUCIDO: un notebook cuyos nodos no tocan temporales no carga con una
    conexión abierta toda la corrida.
    """
    usa = define = False
    for nt in nodes:
        for cell in nt.cells:
            try:
                tree = parse_generated(cell)
            except SyntaxError:
                continue  # ya lo reporta el chequeo de sintaxis
            for sub in ast.walk(tree):
                if not isinstance(sub, ast.Name) or sub.id != "work_conn":
                    continue
                if isinstance(sub.ctx, ast.Load):
                    usa = True
                else:
                    define = True
    return usa and not define


def _db_bootstrap_source(db_url_default: str, *, session_conn: bool = False) -> str:
    """Celda de configuración: cómo obtiene ``engine`` el notebook.

    El orquestador (ejecución autorizada) sigue mandando vía ``SASMIG_DB_URL``.
    Lo que cambia es qué pasa si nadie la exporta: antes ``KeyError`` en la
    celda 1 y notebook muerto; ahora cae a la cadena canónica del proyecto
    (``core/db/engine.connection_string``), con autenticación integrada y sin
    credenciales en el código. Si el proyecto tampoco define un servidor, el
    caller manda cadena vacía y se conserva el error explícito de antes.

    Para la cadena mssql+pyodbc canónica, la parte ODBC se emite como un
    bloque ``config_db`` multilínea (un atributo por línea): es lo primero que
    un analista edita a mano cuando cambia el servidor o la base, y enterrada
    en una URL de una línea se volvía ilegible (patrón del notebook revisado
    de Proc_Salidas_Gob_REV). ``pool_pre_ping`` evita conexiones muertas del
    pool en notebooks de sesión larga; ``fast_executemany`` acelera los
    ``to_sql`` masivos y solo se emite en la rama pyodbc (otros dialectos —
    ``db.connection_url`` de prueba— no aceptan el kwarg).

    ``session_conn`` (estrategia session_sql con nodos que usan temporales):
    agrega la conexión de sesión ``work_conn`` — espejo de la sesión WORK de
    SAS: las tablas ``#tmp`` viven en ESA conexión y mueren con el kernel. El
    nombre NO es ``conn`` a propósito: las celdas usan ``with engine.begin()
    as conn:``, que rebindea y cierra ese nombre al salir — la sesión moriría
    en el primer nodo. AUTOCOMMIT replica la semántica statement-a-statement
    de los pasos SAS y evita el autobegin de SQLAlchemy 2.x (un
    ``work_conn.execute`` abriría transacción implícita y el siguiente
    ``with work_conn.begin():`` reventaría con ``InvalidRequestError``); una
    ``#tmp`` es de sesión, no de transacción — no se pierde nada.
    """
    prefijo_odbc = "mssql+pyodbc:///?odbc_connect="
    if not db_url_default:
        fuente = (
            "\n# Conexión a BD — la define el orquestador al ejecutar\n"
            'engine = sqlalchemy.create_engine(os.environ["SASMIG_DB_URL"], pool_pre_ping=True)\n'
        )
    elif db_url_default.startswith(prefijo_odbc):
        segmentos = [
            s for s in db_url_default[len(prefijo_odbc):].split(";") if s
        ]
        lineas_odbc = "".join(f'    "{seg};"\n' for seg in segmentos)
        fuente = (
            "\n# Conexión a BD — editable acá; SASMIG_DB_URL (orquestador) tiene\n"
            "# prioridad si está definida (SUPUESTO: verificar servidor y base\n"
            "# antes de correr contra datos reales).\n"
            "config_db = (\n"
            + lineas_odbc
            + ")\n"
            "engine = sqlalchemy.create_engine(\n"
            '    os.environ.get("SASMIG_DB_URL", f"mssql+pyodbc:///?odbc_connect={config_db}"),\n'
            "    pool_pre_ping=True,\n"
            "    fast_executemany=True,\n"
            ")\n"
        )
    else:
        fuente = (
            "\n# Conexión a BD — la fija el orquestador con SASMIG_DB_URL; si no está,\n"
            "# se usa la conexión por defecto del proyecto (SUPUESTO: verificar servidor\n"
            "# y base antes de correr contra datos reales).\n"
            "engine = sqlalchemy.create_engine(\n"
            f"    os.environ.get(\"SASMIG_DB_URL\", {db_url_default!r}),\n"
            "    pool_pre_ping=True,\n"
            ")\n"
        )
    if session_conn:
        fuente += (
            "# Sesión de BD del notebook — espejo de la sesión WORK de SAS: las\n"
            "# tablas temporales #tmp viven en ESTA conexión y mueren al cerrar el\n"
            "# kernel. AUTOCOMMIT: cada statement commitea, como los pasos de SAS.\n"
            'work_conn = engine.connect().execution_options(isolation_level="AUTOCOMMIT")\n'
        )
    return fuente


def _hueco_msg(label: str, failure: NodeAssemblyFailure) -> str:
    """Mensaje del ``NotImplementedError`` de un nodo que no se pudo emitir."""
    return (
        f"{label}: traducción no emitible ({failure.reason}). "
        "El código original quedó en la celda markdown de arriba; "
        "el detalle, en state/needs_human.yaml."
    )


def _node_markdown(
    label: str, nt: NodeTranslation, failure: NodeAssemblyFailure | None, verdict: str
) -> str:
    """Celda markdown que precede a cada nodo.

    ``## {label}`` va SIEMPRE en su propia línea: es el ancla de trazabilidad
    que chequea el audit. Debajo, lo que hasta ahora se persistía y nunca
    llegaba al notebook —confianza, veredicto del verificador, supuestos— y,
    si el nodo falló un chequeo, por qué está marcado.

    ``business_rule`` va PRIMERO y en prosa: es lo único del encabezado que
    dice qué HACE el nodo. Se persistía en ``state/`` y no se renderizaba, así
    que el revisor abría el notebook y leía una lista de constructos SAS
    ("PROC SQL CREATE TABLE encadenados con GROUP BY…") en vez de la regla de
    negocio que el traductor ya había escrito.
    """
    conf = str(getattr(nt.confidence, "value", nt.confidence))
    construct = (nt.traceability.sas_construct or "").strip()
    regla = (nt.traceability.business_rule or "").strip()

    if failure is None:
        partes = [f"confianza: {conf}"]
        if verdict:
            partes.append(f"verificador: {verdict}")
        if construct:
            partes.append(f"SAS: {construct}")
        cabecera = f"## {label}"
        if regla:
            cabecera += f"\n\n{regla}"
        return f"{cabecera}\n\n*{' · '.join(partes)}*"

    linea_conf = f"**Confianza del traductor:** {conf}"
    if verdict:
        linea_conf += f" · **Verificador:** {verdict}"
    bloque = [
        "> ⚠️ **Nodo degradado — revisar antes de ejecutar**",
        f"> **Chequeo fallido:** `{failure.reason}` — {failure.detail}",
        f"> {linea_conf}",
    ]
    if regla:
        bloque.append(f"> **Qué hace:** {regla}")
    if nt.warnings:
        bloque.append("> **Supuestos del traductor:**")
        bloque.append("\n".join(f"> - {w}" for w in nt.warnings))
    if construct:
        bloque.append(f"> **SAS de origen:** {construct}")
    if not failure.emitted:
        bloque.append(
            "> **El código no se pudo emitir** (no parsea o está vacío): queda "
            "abajo, en texto, y la celda levanta `NotImplementedError`."
        )
    partes = [f"## {label}", "\n>\n".join(bloque)]
    if not failure.emitted:
        original = "\n\n".join(c.rstrip() for c in nt.cells if c.strip())
        if original:
            partes.append(f"```python\n{original}\n```")
    return "\n\n".join(partes)


def assemble_notebooks(
    plan: dict,
    translations: dict[str, NodeTranslation],
    output_dir: Path,
    *,
    db_bootstrap: bool = False,
    db_url_default: str = "",
    allowed_imports: Iterable[str] | None = None,
    cell_logging: bool = False,
    verdicts: dict[str, str] | None = None,
    known_tables: dict[str, set[str]] | None = None,
) -> tuple[SasPythonMapping, list[NodeAssemblyFailure]]:
    """Construye los notebooks del plan y el mapping SAS→Python.

    ``translations``: NodeTranslation por node_id. Un target sin traducción se
    omite en silencio aquí (el caller ya lo registró como needs_human). Un
    target cuya traducción falla un chequeo estático SÍ se emite, precedido de
    un banner con el motivo y marcado ``degraded`` en el mapping, y se devuelve
    igual como ``NodeAssemblyFailure`` (el caller lo sigue registrando en
    needs_human, y el audit lo bloquea con un issue ``degraded`` high). Solo dos
    kinds no se pueden emitir tal cual —ver ``NON_EMITTABLE_KINDS``—: ahí va el
    banner, el código original en markdown y una celda que levanta
    ``NotImplementedError``.

    ``verdicts``: node_id → veredicto del verificador LLM, para la etiqueta de
    confianza de cada nodo. Sale de ``state/translation_review.json``, que lee
    el caller: este módulo es determinista puro y no toca ``state/``.

    ``db_bootstrap``: el plan dice que el proyecto conecta a la base (hay
    conexiones declaradas, o algún target hace pushdown) y TODOS los notebooks
    definen ``engine``. Es un piso, no la última palabra: un notebook cuyo
    código usa ``engine`` recibe la celda igual aunque la bandera venga en
    False — ver ``_needs_engine_bootstrap``.

    ``db_url_default``: cadena de conexión canónica del proyecto, para cuando
    nadie exporta ``SASMIG_DB_URL``. La construye el caller por la misma razón.

    ``known_tables``: alias de BD → tablas que existen, para detectar las que el
    traductor inventa. Lo arma el caller (este módulo no toca ``state/``).

    Además emite ``output/requirements.txt`` con las librerías de terceros que
    los notebooks realmente importan — el contrato del entorno DESTINO.
    """
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    verdicts = verdicts or {}
    all_import_lines: list[str] = []

    by_notebook: dict[str, list[dict]] = {}
    for target in plan.get("targets", []):
        nb_rel = _canonical_nb_rel(str(target.get("notebook_path") or "flow.ipynb"))
        by_notebook.setdefault(nb_rel, []).append(target)

    entries: list[MappingEntry] = []
    failures: list[NodeAssemblyFailure] = []

    for nb_rel, nb_targets in by_notebook.items():
        name = Path(nb_rel).name
        title = Path(name).stem

        nodes: list[NodeTranslation] = []
        degraded: dict[str, NodeAssemblyFailure] = {}
        for target in nb_targets:
            nid = str(target.get("node_id"))
            nt = translations.get(nid)
            if nt is None:
                continue  # sin traducción: needs_human ya registrado aguas arriba
            if not cell_logging:
                nt = _strip_log_calls(nt)
            # Antes de todo chequeo: el import que el modelo usó y no declaró
            # se deduce del AST. Va acá y no solo en la traducción para que
            # `resume` repare también lo que ya está en state/translations/.
            nt = declare_used_imports(nt, allowed_imports)
            if nt.strategy and target.get("strategy") and nt.strategy != target["strategy"]:
                failure = NodeAssemblyFailure(
                    nid, "strategy_mismatch",
                    f"traducción '{nt.strategy}' vs plan '{target['strategy']}'",
                )
            else:
                failure = check_node_translation(
                    nt, allowed_imports, target.get("macro_params"), known_tables,
                    temp_table_strategy=(
                        target.get("temp_table_strategy")
                        or plan.get("temp_table_strategy")
                    ),
                    dataset_file_tables=target.get("dataset_file_tables"),
                    created_tables=target.get("created_tables"),
                )
            if failure is not None:
                failure.emitted = failure.reason not in NON_EMITTABLE_KINDS
                degraded[nid] = failure
            nodes.append(nt)

        if not nodes:
            # Ningún nodo traducido: el flujo quedó diferido a un lote
            # posterior. Escribir el .ipynb igual dejaría un notebook de puro
            # título y celda de configuración — un entregable vacío que aparenta
            # trabajo hecho. El audit lo declara como diferido; acá no se emite.
            continue

        # La señal de plan vale para TODOS los notebooks; la del código, solo
        # para este. Un notebook que no toca la base no carga con la celda.
        # La conexión de sesión (work_conn) se emite solo si la estrategia de
        # temporales lo permite Y algún nodo la usa — y arrastra el engine,
        # del que se crea.
        session_permitida = plan.get("temp_table_strategy", "session_sql") == "session_sql" or any(
            t.get("temp_table_strategy") == "session_sql" for t in nb_targets
        )
        needs_session = session_permitida and _needs_session_bootstrap(nodes)
        needs_engine = db_bootstrap or _needs_engine_bootstrap(nodes) or needs_session

        # Celda de configuración: imports agregados (dedupe, primera aparición).
        imports: list[str] = list(BASELINE_IMPORTS)
        if needs_engine:
            for line in ("import os", "import sqlalchemy"):
                if line not in imports:
                    imports.append(line)
        if cell_logging:
            # stdlib para el helper _log; _write_requirements los filtra.
            for line in ("import datetime", "from pathlib import Path"):
                if line not in imports:
                    imports.append(line)
        aislados: list[str] = []
        for nt in nodes:
            for line in nt.imports:
                line = line.strip()
                if not line:
                    continue
                # Un import que no resuelve iría a la celda 1 y tumbaría el
                # notebook ENTERO antes del primer nodo. Se aísla en la celda
                # del nodo que lo pidió: solo ese nodo revienta.
                if _import_aislado(degraded.get(nt.node_id)):
                    if line not in aislados:
                        aislados.append(line)
                elif line not in imports:
                    imports.append(line)

        # Nombres sin definir: necesita el notebook entero (imports agregados,
        # parámetros, y los nodos anteriores en orden), así que va acá y no en
        # check_node_translation, que es local al nodo.
        known = (
            _names_bound_by_imports(imports)
            | _macro_param_names(nb_targets)
            | _declared_input_names(nb_targets)
        )
        known.add("faltantes")  # lo define la celda de parámetros
        if needs_engine:
            known.add("engine")
        if needs_session:
            known.add("work_conn")  # la define la celda de configuración
        if cell_logging:
            known.add("_log")  # lo define la celda de configuración
        # Helpers SAS (SOUNDEX, SPEDIS): si algún nodo los usa, la celda de
        # configuración los define — el chequeo de nombres debe saberlo.
        helpers = helpers_usados(c for nt in nodes for c in nt.cells)
        known |= set(helpers)
        for nid, failure in _flag_undefined_names(nodes, known).items():
            # Un nodo reporta UN motivo: el primero que encontró. Encadenarle
            # undefined_name a un nodo que ya falló otra cosa sería ruido.
            degraded.setdefault(nid, failure)

        failures.extend(degraded[str(t.get("node_id"))] for t in nb_targets
                        if str(t.get("node_id")) in degraded)

        config_source = (
            "# ========= Celda 1: Configuración =========\n" + "\n".join(imports) + "\n"
        )
        if needs_engine:
            config_source += _db_bootstrap_source(
                db_url_default, session_conn=needs_session
            )
        if cell_logging:
            # El notebook corre con cwd=output/ (nbclient y run_all.py), así
            # que Path("log") resuelve a output/log/.
            config_source += _CELL_LOGGING_SNIPPET.replace("__LOG_FILE__", f"{title}.log")
        # Helpers SAS usados por algún nodo: la definición viaja en la celda
        # de configuración, no se asume ninguna "celda utility previa".
        config_source += "".join(SAS_HELPERS[h] for h in helpers)

        nb = nbformat.v4.new_notebook()
        cells = [nbformat.v4.new_markdown_cell(_title_cell_source(title, nb_targets))]
        params_cell = _parameters_cell(nb_targets, plan.get("macro_param_values"))
        if params_cell is not None:
            cells.append(params_cell)
        cells.append(nbformat.v4.new_code_cell(config_source))

        for nt in nodes:
            label = nt.node_label or nt.node_id
            failure = degraded.get(nt.node_id)
            cells.append(nbformat.v4.new_markdown_cell(
                _node_markdown(label, nt, failure, verdicts.get(nt.node_id, ""))
            ))
            code_index = len(cells)  # índice REAL de la primera celda code

            if failure is not None and not failure.emitted:
                cells.append(nbformat.v4.new_code_cell(
                    f"# ========= {label} =========\n"
                    f"raise NotImplementedError(\n"
                    f"    {_hueco_msg(label, failure)!r}\n"
                    f")\n"
                ))
                extra_cells = 0
            else:
                cabecera = f"# ========= {label} =========\n"
                if _import_aislado(failure):
                    cabecera += (
                        "# imports propios del nodo: no resuelven en el entorno "
                        "declarado, así que\n# quedan acá y no en la celda de "
                        "configuración (rompe este nodo, no el notebook).\n"
                        + "\n".join(line.strip() for line in nt.imports if line.strip())
                        + "\n"
                    )
                first, *rest = [c for c in nt.cells if c.strip()]
                cells.append(nbformat.v4.new_code_cell(f"{cabecera}{first}"))
                for extra in rest:
                    cells.append(nbformat.v4.new_code_cell(extra))
                extra_cells = len(rest)

            entries.append(
                MappingEntry(
                    node_id=nt.node_id,
                    node_label=label,
                    sas_construct=nt.traceability.sas_construct,
                    python_artifact=nb_rel,
                    notebook_path=nb_rel,
                    cell_index=code_index,
                    cell_count=1 + extra_cells,
                    business_rule=nt.traceability.business_rule,
                    confidence=nt.confidence,
                    degraded=failure is not None,
                    degraded_reason=(
                        f"{failure.reason}: {failure.detail}" if failure else ""
                    ),
                )
            )

        # nbformat asigna ids aleatorios; ids fijos por posición = determinismo.
        for i, cell in enumerate(cells):
            cell["id"] = f"cell-{i:03d}"
        nb["cells"] = cells
        nbformat.write(nb, str(output_dir / name))
        # Los aislados también son contrato del entorno destino: que no resuelvan
        # HOY es justamente lo que requirements.txt tiene que dejar dicho.
        all_import_lines.extend(imports + aislados)

    _write_requirements(output_dir, all_import_lines)
    return SasPythonMapping(mappings=entries), failures


def _write_requirements(output_dir: Path, import_lines: list[str]) -> None:
    """``output/requirements.txt``: las terceras que los notebooks importan.

    Sin esto, "en qué entorno corren los notebooks" era conocimiento oral. El
    contenido sale de los imports REALES ensamblados (no de la allowlist
    entera: permitir scipy no obliga a instalarlo).
    """
    from sas_migrator.core.utils.fsio import atomic_write_text

    roots: set[str] = set()
    for line in import_lines:
        try:
            roots |= _import_root_names(parse_generated(line))
        except SyntaxError:
            continue
    third_party = sorted(
        r for r in roots if r != "." and r not in sys.stdlib_module_names
    )
    text = (
        "# Entorno destino de los notebooks generados — emitido por el ensamblador\n"
        + "".join(f"{name}\n" for name in third_party)
    )
    atomic_write_text(output_dir / "requirements.txt", text)
