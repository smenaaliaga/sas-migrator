"""Helpers de runtime para funciones SAS sin equivalente en las libs permitidas.

SOUNDEX y SPEDIS son builtins de SAS; en el destino (pandas/stdlib + la lista
blanca del proyecto) no existe nada equivalente. Antes de esto el traductor
quedaba acorralado: o reimplementaba el algoritmo a su manera en cada nodo
(deriva silenciosa entre nodos), o "asumía" un helper definido en una celda
utility que nadie genera — y el nodo caía degradado por ``undefined_name``
(pasó en producción con OPC 1a-Check Name Partida).

El contrato ahora es explícito: el traductor los llama por nombre (los anuncia
``translation_system.md``), el ensamblador inyecta la definición en la celda de
configuración SOLO si algún nodo la usa, y el chequeo de símbolos los cuenta
como definidos por la misma razón.

Las implementaciones replican la documentación oficial de SAS (tabla de costos
de SPEDIS, variante Knuth de SOUNDEX) — los tests las validan contra los
ejemplos numéricos de esa doc. Cada snippet es autocontenido: sin imports, así
no ensucia requirements.txt ni la celda de configuración.
"""

from __future__ import annotations

import ast
from collections.abc import Iterable

from sas_migrator.core.utils.pysource import parse_generated

_SOUNDEX_SRC = '''

# ── Helper SAS: SOUNDEX (inyectado porque algún nodo lo usa) ──
def _soundex(texto):
    """SOUNDEX de SAS (variante Knuth): largo variable, sin rellenar con ceros.

    Vocales (A E I O U Y) separan códigos repetidos; H y W no codifican ni
    separan. Caracteres no alfabéticos se descartan. None/NaN → "".
    """
    if texto is None or texto != texto:
        return ""
    codigos = {}
    for letras, digito in (("BFPV", "1"), ("CGJKQSXZ", "2"), ("DT", "3"),
                           ("L", "4"), ("MN", "5"), ("R", "6")):
        for letra in letras:
            codigos[letra] = digito
    letras = [c for c in str(texto).upper() if "A" <= c <= "Z"]
    if not letras:
        return ""
    salida = [letras[0]]
    previo = codigos.get(letras[0], "")
    for letra in letras[1:]:
        if letra in "HW":
            continue
        digito = codigos.get(letra, "")
        if digito and digito != previo:
            salida.append(digito)
        previo = digito
    return "".join(salida)
'''

_SPEDIS_SRC = '''

# ── Helper SAS: SPEDIS (inyectado porque algún nodo lo usa) ──
def _spedis(query, keyword):
    """SPEDIS de SAS: distancia de tipeo ASIMÉTRICA de keyword hacia query.

    Replica la tabla de costos de la doc oficial (match 0, singlet 25,
    doublet 50, swap 50, truncate 50, append 35, delete 50, insert 100,
    replace 100, firstdel 100, firstins 200, firstrep 200); el resultado es
    la suma de costos con división ENTERA por el largo de query. Sensible a
    mayúsculas y recorta blancos finales, como el original. None/NaN → None;
    query vacía con keyword no vacía → None (SAS no define ese caso).
    """
    if query is None or keyword is None or query != query or keyword != keyword:
        return None
    q = str(query).rstrip()
    k = str(keyword).rstrip()
    if not q:
        return 0 if not k else None
    inf = float("inf")
    n, m = len(k), len(q)
    dp = [[inf] * (m + 1) for _ in range(n + 1)]
    dp[0][0] = 0
    for i in range(n + 1):
        for j in range(m + 1):
            if i and j:  # match / replace / firstrep
                if k[i - 1] == q[j - 1]:
                    costo = 0
                elif i == 1 and j == 1:
                    costo = 200
                else:
                    costo = 100
                dp[i][j] = min(dp[i][j], dp[i - 1][j - 1] + costo)
            if i:  # borrar k[i-1]: firstdel / singlet / delete-truncate
                if i == 1 and j == 0:
                    costo = 100
                elif i >= 2 and k[i - 1] == k[i - 2]:
                    costo = 25
                else:
                    costo = 50
                dp[i][j] = min(dp[i][j], dp[i - 1][j] + costo)
            if j:  # insertar q[j-1]: firstins / doublet / append / insert
                if j == 1 and i == 0:
                    costo = 200
                else:
                    costo = 100
                    if j >= 2 and q[j - 1] == q[j - 2]:
                        costo = 50
                    if i == n:
                        costo = min(costo, 35)
                dp[i][j] = min(dp[i][j], dp[i][j - 1] + costo)
            if i >= 2 and j >= 2 and k[i - 1] != k[i - 2] \
                    and k[i - 1] == q[j - 2] and k[i - 2] == q[j - 1]:
                dp[i][j] = min(dp[i][j], dp[i - 2][j - 2] + 50)  # swap
    return int(dp[n][m]) // m
'''

# Nombre → snippet listo para concatenar a la celda de configuración. El orden
# del dict es el orden de inyección (no hay dependencias entre helpers).
SAS_HELPERS: dict[str, str] = {
    "_soundex": _SOUNDEX_SRC,
    "_spedis": _SPEDIS_SRC,
}


def helpers_usados(cells: Iterable[str]) -> list[str]:
    """Qué helpers del catálogo carga alguna celda, en orden del catálogo.

    Se mira el AST (``Name`` en contexto Load), no el texto: un comentario o
    un string que mencione ``_soundex`` no cuenta. Una celda que no parsea se
    salta — su error ya lo reporta el chequeo de sintaxis.
    """
    usados: set[str] = set()
    for cell in cells:
        try:
            tree = parse_generated(cell)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Name)
                and isinstance(node.ctx, ast.Load)
                and node.id in SAS_HELPERS
            ):
                usados.add(node.id)
    return [nombre for nombre in SAS_HELPERS if nombre in usados]
