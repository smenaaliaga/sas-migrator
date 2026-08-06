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
- patrones prohibidos: ``to_parquet``, ``duckdb``, SQL con un VALOR interpolado
  por f-string (el NOMBRE de tabla sí se permite: el SAS lo arma con macro
  vars y no es parametrizable; y un ``SELECT ... INTO #tmp`` queda exento —
  ahí el bind es el bug: sp_prepexec mata la #tmp, y el chequeo espejo
  rechaza ``:param`` en ese statement), ``{var}`` en un string SQL sin la
  ``f``, y ``DROP TABLE`` / ``to_sql(if_exists="replace")`` sobre una tabla
  que no sea temporal (``#tmp``);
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
from sas_migrator.core.utils.pysource import parse_generated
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
# `SELECT ... INTO #x`: el statement que CREA una temporal de sesión. pyodbc
# ejecuta todo statement con binds vía sp_prepexec, y una #tmp creada dentro
# de ese scope muere al salir — la celda corre "bien" y la siguiente revienta
# con "Invalid object name #x" (pasó en producción: NB-02 de
# Proc_Salidas_Gob_REV, corregido a mano por el revisor). Ahí los binds están
# PROHIBIDOS y los macro params van interpolados como literales controlados
# (`{int(Year)}`, `'{Analista}'`), así que este statement queda EXENTO del
# chequeo de valores por f-string — y con el chequeo espejo: un bind dentro
# de un SELECT INTO # es fallo.
_SELECT_INTO_TEMP = re.compile(r"(?is)\bselect\b.*?\binto\s+#")
# Bind :nombre en posición de parámetro (el lookbehind descarta 'HH:mm',
# 'https:' y '::' — ahí el char previo es alfanumérico o ':').
_BIND_PARAM = re.compile(r"(?<![:\w]):[A-Za-z_]\w*")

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
    reason: str  # syntax_error | unresolvable_import | import_in_cell | forbidden_pattern | strategy_mismatch | empty_translation | secret_detected | absolute_path | placeholder_stub | bare_except | swallowed_exception | self_assignment | empty_frame_guard | sql_no_op | row_by_row_write | undefined_name | unknown_table | temp_table_wrong_conn | temp_table_forbidden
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


# Una interpolación dentro de SQL puede estar en dos posiciones muy distintas, y
# solo una es inyección:
#
#   FROM TABLAS.BD_R{ANIO}{TRIM}   ← NOMBRE de objeto. Es lo que el SAS obliga
#                                     cuando la macro var arma el nombre de
#                                     tabla (`TABLAS.BD_R&ANIO&TRIM`), y ningún
#                                     driver parametriza identificadores.
#   WHERE C_SI_SCN = '{sector}'    ← VALOR. Esto es lo que el chequeo existe
#                                     para prohibir: va como bind param.
#
# Prohibir las dos volvía la regla insatisfacible para los nodos con macro var
# en el nombre de tabla — y el modelo, acorralado, terminó escribiendo un
# string SIN la `f` (ver `_sql_with_dead_placeholder`), que pasa el chequeo y
# manda las llaves literales a la base.
#
# Tercera posición legítima: una LISTA de columnas — `", ".join(...)` cuando
# las columnas se conocen recién en runtime (el KEEP/DROP de SAS), o un string
# constante de identificadores escrito una vez y reusado en cada rama de un
# UNION ALL (`SELECT {cols_check}, ... UNION ALL SELECT {cols_check}, ...`).
# Una lista de identificadores no se puede bind-parametrizar, igual que el
# nombre de una tabla; prohibirla acorraló a un nodo real (5a-Check Analiticos
# Var_mod) durante 3 intentos. Lleva su propio centinela: posición de nombre,
# salvo entre comillas — ahí un join de valores sigue siendo inyección.
_IDENT_CHAR = re.compile(r"[A-Za-z0-9_.]")
_PLACEHOLDER = "\x00"
_JOIN_PLACEHOLDER = "\x01"


# Lista de identificadores separados por coma ("COL_A, alias.COL_B"): lo único
# que un string constante puede aportar a una interpolación sin ser un valor.
# La coma es obligatoria — DOS identificadores como mínimo: un string de uno
# solo (`sector = "GORE"`) es indistinguible de un valor y sigue prohibido.
_LISTA_DE_IDENTIFICADORES = re.compile(
    r"^[A-Za-z_][\w.]*(?:\s*,\s*[A-Za-z_][\w.]*)+$"
)


def _es_lista_de_columnas(value: ast.expr, tree: ast.AST | None = None) -> bool:
    """¿La expresión interpolada es una lista de columnas y no un valor?

    Dos formas, ambas vistas en producción: un ``"...".join(...)`` (columnas
    calculadas en runtime — el KEEP/DROP de SAS), o un string CONSTANTE que
    parsea como lista de identificadores (la lista escrita una vez y reusada
    en cada rama de un UNION ALL). Con ``tree`` se sigue UN nivel de
    indirección: un ``Name`` cuenta si la misma celda lo asigna desde una de
    esas dos formas (``cols_sql = ", ".join(...)`` y después
    ``f"SELECT {cols_sql} ..."``).
    """
    if isinstance(value, ast.Constant) and isinstance(value.value, str):
        return bool(_LISTA_DE_IDENTIFICADORES.match(value.value.strip()))
    if isinstance(value, ast.Name) and tree is not None:
        return any(
            isinstance(sub, ast.Assign)
            and any(
                isinstance(t, ast.Name) and t.id == value.id
                for t in sub.targets
            )
            and _es_lista_de_columnas(sub.value)
            for sub in ast.walk(tree)
        )
    return (
        isinstance(value, ast.Call)
        and isinstance(value.func, ast.Attribute)
        and value.func.attr == "join"
        and isinstance(value.func.value, ast.Constant)
        and isinstance(value.func.value.value, str)
    )


def _interpolates_a_value(flat: str) -> bool:
    """¿Alguna interpolación de ``flat`` cae en posición de valor?

    Decide el carácter inmediatamente anterior, SIN saltar espacios: un
    identificador solo continúa a otro carácter de identificador, a un punto o
    a otra interpolación. Comilla, `=`, `(`, `,` o espacio son posición de
    valor. Sesga a rechazar — `FROM {schema}.{tabla}` queda prohibido, y está
    bien: el esquema se escribe literal. La excepción es el centinela de
    ``join`` (lista de columnas): posición de nombre salvo entre comillas.
    """
    for i, ch in enumerate(flat):
        if ch not in (_PLACEHOLDER, _JOIN_PLACEHOLDER):
            continue
        # Dentro de un literal SQL ('...{x}...') es valor aunque el carácter
        # previo sea alfanumérico — join incluido.
        if flat.count("'", 0, i) % 2 == 1:
            return True
        if ch == _JOIN_PLACEHOLDER:
            continue
        if i == 0:
            return True
        prev = flat[i - 1]
        if prev not in (_PLACEHOLDER, _JOIN_PLACEHOLDER) and not _IDENT_CHAR.match(prev):
            return True
    return False


def _fstring_sql(tree: ast.AST) -> str | None:
    for node in ast.walk(tree):
        if not isinstance(node, ast.JoinedStr):
            continue
        # Aplanado con centinela: conserva la POSICIÓN de cada interpolación,
        # que es justo lo que la versión anterior tiraba al concatenar solo las
        # partes constantes. El join de literal lleva centinela propio.
        partes: list[str] = []
        for v in node.values:
            if isinstance(v, ast.Constant) and isinstance(v.value, str):
                partes.append(v.value)
            elif isinstance(v, ast.FormattedValue) and _es_lista_de_columnas(v.value, tree):
                partes.append(_JOIN_PLACEHOLDER)
            else:
                partes.append(_PLACEHOLDER)
        flat = "".join(partes)
        if not _SQL_STATEMENT.search(flat):
            continue
        # La creación de una #tmp no admite binds (ver _SELECT_INTO_TEMP):
        # ahí el valor interpolado como literal controlado es EL patrón
        # correcto, no una inyección — lo vigila _select_into_temp_con_binds.
        if _SELECT_INTO_TEMP.search(flat):
            continue
        if _interpolates_a_value(flat):
            legible = flat.replace(_PLACEHOLDER, "{…}").replace(_JOIN_PLACEHOLDER, "{…}")
            return " ".join(legible.split())[:120]
    return None


def _select_into_temp_con_binds(tree: ast.AST) -> str | None:
    """Bind ``:param`` dentro del statement que crea una ``#tmp``, o None.

    Es el espejo de la exención de ``_fstring_sql``: con binds, pyodbc pasa
    por sp_prepexec y la ``#tmp`` muere con ese scope — la celda "funciona" y
    la siguiente muere con "Invalid object name". El valor va interpolado como
    literal controlado (``{int(Year)}``, ``'{Analista}'``) con su comentario.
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
        if not _SELECT_INTO_TEMP.search(flat):
            continue
        m = _BIND_PARAM.search(flat)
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


def _literales_iterados(nombre: str, tree: ast.AST) -> list[str] | None:
    """Literales string que recorre ``for <nombre> in [...]`` dentro de ``tree``.

    Sigue UN nivel de indirección (``tmps = [...]`` y después ``for t in
    tmps:``). Devuelve None si el iterable no se resuelve a literales.
    """
    def _elementos(expr: ast.expr) -> list[str] | None:
        if isinstance(expr, (ast.List, ast.Tuple, ast.Set)) and all(
            isinstance(e, ast.Constant) and isinstance(e.value, str)
            for e in expr.elts
        ):
            return [e.value for e in expr.elts]
        return None

    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.For)
            and isinstance(node.target, ast.Name)
            and node.target.id == nombre
        ):
            continue
        elems = _elementos(node.iter)
        if elems is None and isinstance(node.iter, ast.Name):
            for sub in ast.walk(tree):
                if isinstance(sub, ast.Assign) and any(
                    isinstance(t, ast.Name) and t.id == node.iter.id
                    for t in sub.targets
                ):
                    elems = _elementos(sub.value)
        return elems
    return None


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
        for parte, siguiente in zip(node.values, node.values[1:]):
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


# Estilo canónico de parámetros SQL: binds con NOMBRE (`text()` + `:param`).
# Reglas y few-shots enseñaban dos estilos a la vez (`?` posicional vía
# exec_driver_sql y `:nombre` vía text()) y el modelo los cruzaba: `text()`
# con `?` parsea, pasa todos los chequeos y revienta recién contra la base.
_QUOTED_SQL_LITERAL = re.compile(r"'[^']*'")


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


# Rutas absolutas literales (hardening): el SAS original vive lleno de rutas
# de otro mundo (servidores SAS, unidades de red); el estándar de traducción
# es ruta RELATIVA al workspace + warning. Se detecta sobre los strings del
# AST — no sobre el fuente crudo — para no confundir comentarios ni regex.
_ABS_PATH_PATTERNS = (
    re.compile(r"^[A-Za-z]:[\\/]"),            # C:\... o C:/...
    re.compile(r"^\\{1,2}[\w.$-]+\\"),         # \\servidor\share\... (o \raíz\...)
    re.compile(r"^/(?:[\w.-]+/)+[\w.-]+"),     # /ruta/unix/con/segmentos
)


def _absolute_path_literal(tree: ast.AST) -> str | None:
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value
            if "://" in text:  # URLs y connection strings no son rutas de disco
                continue
            for pattern in _ABS_PATH_PATTERNS:
                if pattern.match(text):
                    return text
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


def _strip_comments(src: str) -> str:
    """El fuente sin comentarios, para los chequeos de substring.

    Un comentario que dice "no usar drop table" no es un DROP TABLE. Si el
    fuente no tokeniza (celda con syntax error — ya reportada aparte), se
    devuelve tal cual: mejor un falso positivo que un falso negativo.
    """
    import io
    import tokenize

    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(src).readline))
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return src
    lines = src.splitlines(keepends=True)
    for tok in tokens:
        if tok.type == tokenize.COMMENT:  # un comentario nunca abarca 2 líneas
            row, scol = tok.start[0] - 1, tok.start[1]
            line = lines[row]
            lines[row] = line[:scol] + line[tok.end[1]:]
    return "".join(lines)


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


def _replace_write(tree: ast.AST) -> str | None:
    """Tabla de un ``to_sql(..., if_exists="replace")`` que NO es temporal.

    ``replace`` es DROP + CREATE: se lleva índices, permisos y tipos de una
    tabla de negocio, y el reemplazo estilo SAS se replica con ``DELETE FROM``
    sin WHERE + append. Sobre una tabla TEMPORAL del server (``#tmp`` local,
    ``##tmp`` global en SQL Server) no hay DDL que preservar: muere con la
    sesión y es la única forma de materializar un ``WORK.X`` para que el
    DELETE/JOIN corra del lado de la base — justo lo que promete
    ``translation.default_target: sql``, donde WORK es un schema temporal del
    server y no memoria del proceso.

    Sin esta excepción el nodo quedaba sin salida legal: ``4b-Clasif
    Analiticos Predef_mod`` gastó sus 3 intentos contra esta regla traduciendo
    un ``DELETE ... WHERE EXISTS`` correlacionado por 5 columnas contra un
    dataset WORK, cuya única alternativa era un round-trip por fila.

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
            if flat[m.end():m.end() + 1] == _PLACEHOLDER:
                continue  # nombre armado con una macro var: no es validable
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


def check_node_translation_all(
    nt: NodeTranslation,
    allowed_imports: Iterable[str] | None = None,
    macro_params: Iterable[str] | None = None,
    known_tables: dict[str, set[str]] | None = None,
    *,
    temp_table_strategy: str | None = None,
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
    """
    allowed = frozenset(allowed_imports) if allowed_imports is not None \
        else DEFAULT_ALLOWED_IMPORTS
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
        code_only = _strip_comments(src).lower()
        for token in FORBIDDEN_SUBSTRINGS:
            if token in code_only:
                add("forbidden_pattern", f"patrón prohibido '{token}'")
        if _DROP_TABLE.search(code_only):
            add(
                "forbidden_pattern",
                "DROP TABLE destruye DDL (permisos, índices) — el reemplazo "
                "estilo SAS es DELETE FROM sin WHERE + append. La única "
                "excepción es una tabla TEMPORAL del server, con el # LITERAL "
                "en el SQL (DROP TABLE IF EXISTS #x antes del SELECT INTO #x, "
                "que hace re-ejecutable la celda); para varios temporales vale "
                "un loop sobre literales #: for t in [\"#a\", \"#b\"]: "
                "...execute(text(f\"DROP TABLE IF EXISTS {t}\"))",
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
        sql = _fstring_sql(tree)
        if sql is not None:
            add(
                "forbidden_pattern",
                f"SQL con un VALOR interpolado por f-string: {sql} — el valor va "
                "como bind param (`text(\"... WHERE x = :x\")` + `params={'x': x}`). "
                "Interpolar el NOMBRE de una tabla sí está permitido "
                "(`f\"... FROM TABLAS.BD_R{ANIO}{TRIM}\"`): el SAS lo arma con la "
                "macro var y ningún driver parametriza identificadores",
            )
        bind = _select_into_temp_con_binds(tree)
        if bind is not None:
            add(
                "forbidden_pattern",
                f"bind '{bind}' dentro de un SELECT ... INTO #tmp: pyodbc ejecuta "
                "el statement con binds vía sp_prepexec y la #tmp muere con ese "
                "scope — la celda siguiente revienta con 'Invalid object name'. "
                "En el statement que CREA la #tmp el valor va interpolado como "
                "literal controlado (f-string con `{int(Year)}` para números, "
                "`'{Analista}'` para macro params string) más el comentario "
                "`# interpolado como literal (no :param) para que la #tmp "
                "sobreviva`. Los statements que solo LEEN o modifican una #tmp "
                "ya creada siguen usando binds",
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
                f"placeholder posicional '?' en el SQL: {sql} — los parámetros "
                "van con NOMBRE: text(\"... WHERE x = :x\") + params={'x': x}. "
                "Mezclar estilos ('?' con text()) revienta recién contra la base",
            )
        if _exec_driver_sql_call(tree):
            add(
                "sql_paramstyle",
                "exec_driver_sql fuerza placeholders posicionales del driver — "
                "el estándar del proyecto es conn.execute(text(sql), params) "
                "con binds :nombre",
            )
        lineno = _swallowed_exception(tree)
        if lineno is not None:
            add(
                "swallowed_exception",
                f"except cuyo cuerpo solo imprime/loguea/pasa (línea {lineno}): el "
                "fallo real se vuelve un dato faltante silencioso. Re-lanzar, "
                "capturar la excepción esperada con manejo real, o dejar propagar",
            )
        tabla = _replace_write(tree)
        if tabla is not None:
            add(
                "forbidden_pattern",
                f"to_sql('{tabla}', if_exists='replace') destruye DDL (índices, "
                "permisos, tipos) — el reemplazo estilo SAS es DELETE FROM sin "
                "WHERE + append. Si lo que necesitás es materializar un dataset "
                "WORK en la base para que un DELETE/JOIN corra del lado del "
                "server, va a una tabla TEMPORAL: nombre con '#' "
                "(to_sql('#tmp_x', work_conn, ...)), que sí admite replace y "
                "muere con la sesión",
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
) -> NodeAssemblyFailure | None:
    """Primer fallo estático del nodo, o None si es ensamblable.

    Local al nodo a propósito: así lo puede correr la fase 6 apenas traduce,
    antes de persistir, y usar el ``detail`` como feedback del reintento.
    """
    failures = check_node_translation_all(
        nt, allowed_imports, macro_params, known_tables,
        temp_table_strategy=temp_table_strategy,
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
