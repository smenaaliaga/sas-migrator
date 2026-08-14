"""Datasets SAS citados por RUTA — ``FROM '/sasdata/.../BD_CTSI_CIERRE.sas7bdat'``.

SAS podía leer un ``.sas7bdat`` de disco dentro de un ``PROC SQL`` porque él
mismo era el motor. En la migración eso tiene DOS lecturas posibles y ninguna
se puede adivinar del código:

- El archivo sigue siendo un archivo: hay que leerlo con pandas y subirlo
  (INGESTA). Es lo que el clasificador asumía siempre — ``touches_files`` →
  el nodo entero cae a ``hybrid``, el traductor escribe
  ``pyreadstat.read_sas7bdat(Path("data") / … )`` y el flujo queda dependiendo
  de 35 archivos que nadie copió al workspace.
- El archivo YA ES una tabla en SQL Server: la migración de datos lo subió
  antes que la de código, y ``BD_CTSI_CIERRE.sas7bdat`` se consulta hoy como
  ``TABLAS.BD_CTSI_CIERRE``. Entonces no hay ingesta, no hay archivo, y el
  bloque corre entero en la base.

Cuál de las dos es cierta lo sabe el usuario, así que se PREGUNTA (tarjeta
B4e de la entrevista post-análisis) y la respuesta se resuelve acá a una
tabla por archivo, que es lo que consumen el placement (``parser.statements``),
el plan y el prompt de traducción.

Contrato: sin respuesta escrita en ``placement_decisions.yaml`` el mapeo es
vacío y todo se comporta como siempre (archivo). Una corrida vieja no cambia
de significado por actualizar el migrador.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from sas_migrator.core.utils.fsio import load_yaml
from sas_migrator.core.utils.node_io import load_node

# Estrategias posibles; el valor vive en placement_decisions.yaml.
DB_TABLE = "db_table"
AS_FILE = "file"
STRATEGIES = (DB_TABLE, AS_FILE)

DECISIONS_FILE = "placement_decisions.yaml"


@dataclass
class DatasetFileRef:
    """Un ``.sas7bdat`` citado por ruta, con quién lo toca y cómo."""

    path: str
    node_ids: list[str] = field(default_factory=list)
    reads: list[str] = field(default_factory=list)   # nodos que lo leen
    writes: list[str] = field(default_factory=list)  # nodos que lo escriben

    @property
    def stem(self) -> str:
        """Nombre del archivo sin extensión — el nombre de la tabla en la base."""
        return Path(self.path.replace("\\", "/")).stem

    @property
    def folder(self) -> str:
        """Carpeta que lo contiene (la que el SAS usaba como librería de hecho)."""
        return Path(self.path.replace("\\", "/")).parent.name

    @property
    def access(self) -> str:
        if self.reads and self.writes:
            return "both"
        return "write" if self.writes else "read"


def scan(state_dir: Path, scope: set[str] | None = None) -> list[DatasetFileRef]:
    """Todos los ``.sas7bdat`` citados por ruta, agrupados por archivo.

    Se parsea el código CRUDO (sin mapeo aplicado): esta función es la que le
    dice a la entrevista qué archivos hay, y tiene que verlos como archivos
    aunque una corrida anterior ya los haya declarado tablas.
    """
    from sas_migrator.core.parser.statements import parse_sas_code

    state_dir = Path(state_dir)
    refs: dict[str, DatasetFileRef] = {}
    for node_file in sorted((state_dir / "nodes").glob("*.json")):
        node = load_node(node_file) or {}
        nid = str(node.get("id") or "")
        if not nid or (scope is not None and nid not in scope):
            continue
        parse = parse_sas_code(node.get("code") or "")
        for path in parse.dataset_files:
            ref = refs.setdefault(path, DatasetFileRef(path=path))
            ref.node_ids.append(nid)
            if path in parse.file_writes:
                ref.writes.append(nid)
            else:
                ref.reads.append(nid)
    return [refs[p] for p in sorted(refs)]


def collisions(refs: list[DatasetFileRef]) -> dict[str, list[str]]:
    """Archivos DISTINTOS que caerían en la misma tabla — ``TABLA → rutas``.

    El nombre de la tabla sale del archivo, así que dos rutas con el mismo
    nombre se fusionan sin hacer ruido: la misma base en dos carpetas
    (``PreSintesis/holding_c`` y ``02_PRE_SINTESIS/holding_c``) o dos grafías
    del mismo nombre (``t_aj_cd_321_6_AF32`` y ``..._af32``, dos archivos en
    disco y un solo nombre en SQL Server). Puede ser correcto —el mismo dato
    citado desde dos lados— o dos datasets distintos volviéndose uno, y eso
    lo sabe el usuario: la tarjeta lo muestra y ofrece separarlos.
    """
    por_nombre: dict[str, list[str]] = {}
    for ref in refs:
        por_nombre.setdefault(ref.stem.upper(), []).append(ref.path)
    return {tabla: sorted(rutas) for tabla, rutas in por_nombre.items() if len(rutas) > 1}


def override_keys(ref: DatasetFileRef) -> list[str]:
    """Claves con las que el usuario puede nombrar a ESTE archivo, de la más
    específica a la más laxa.

    ``/sas/Carga_CI/511_HOGARES/bd_mdt_511.sas7bdat`` se deja nombrar como
    ``bd_mdt_511`` (mueve a todos sus homónimos), ``511_HOGARES/bd_mdt_511``,
    ``Carga_CI/511_HOGARES/bd_mdt_511``… La cola más larga gana: es lo que
    permite separar dos archivos que comparten nombre —y hasta carpeta
    contenedora— sin obligar a escribir la ruta absoluta entera.
    """
    partes = [p for p in ref.path.replace("\\", "/").split("/") if p]
    partes[-1] = ref.stem
    return ["/".join(partes[i:]).upper() for i in range(len(partes))]


def qualified_table(
    ref: DatasetFileRef, alias: str, overrides: dict[str, str] | None = None
) -> str:
    """``ALIAS.TABLA`` de un archivo, con la excepción del usuario si la dictó.

    El override se escribe por nombre de archivo (``bd_mdt_511 -> GOBGENER``)
    y admite las dos formas del destino: solo la base (la tabla conserva el
    nombre del archivo) o ``BASE.TABLA`` completo, para el archivo que en la
    base quedó con otro nombre.

    El lado izquierdo se puede CALIFICAR con la cola de su ruta
    (``PreSintesis/holding_c -> TABLAS.HOLDING_C_PRE``): es la única manera de
    separar dos archivos homónimos (``collisions``), que si no se mueven
    juntos. Gana la clave más específica que el usuario haya escrito.
    """
    overrides = overrides or {}
    destino = next(
        (overrides[k] for k in override_keys(ref) if k in overrides), ""
    )
    if destino:
        return destino if "." in destino else f"{destino.upper()}.{ref.stem.upper()}"
    return f"{alias.upper()}.{ref.stem.upper()}"


def resolve(
    refs: list[DatasetFileRef], alias: str, overrides: dict[str, str] | None = None
) -> list[dict]:
    """``[{path, table, access, node_ids}]`` — la decisión hecha datos.

    Se resuelve UNA vez, al aplicar la entrevista, y queda escrito en
    ``placement_decisions.yaml``: quien lo lee después (enrich, plan, prompt)
    no re-deriva nombres ni vuelve a interpretar el texto libre.
    """
    return [
        {
            "path": ref.path,
            "table": qualified_table(ref, alias, overrides),
            "access": ref.access,
            "node_ids": sorted(set(ref.node_ids)),
        }
        for ref in refs
    ]


def _decisions(state_dir: Path) -> dict:
    return load_yaml(Path(state_dir) / DECISIONS_FILE) or {}


def entries(state_dir: Path) -> list[dict]:
    """Las entradas resueltas del yaml — ``[]`` si la estrategia es archivo."""
    doc = _decisions(state_dir)
    if str(doc.get("dataset_file_strategy") or "") != DB_TABLE:
        return []
    return [
        e
        for e in (doc.get("dataset_file_tables") or [])
        if isinstance(e, dict) and e.get("path") and e.get("table")
    ]


def effective_tables(state_dir: Path) -> dict[str, str]:
    """``ruta → ALIAS.TABLA`` para el parser. Vacío = todo sigue siendo archivo."""
    return {str(e["path"]): str(e["table"]) for e in entries(state_dir)}
