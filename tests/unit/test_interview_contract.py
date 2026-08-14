"""Contrato entrevista → consumidor: toda pregunta que se hace tiene un lector.

Una pregunta cuya respuesta nadie lee es una promesa rota: el usuario decide
y nada cambia. Pasó CUATRO veces antes de este test (B4 macro params, B3
preprocesado, B1M mapping, Q-B4b-2/Q-B4b-5), siempre con la misma forma: la
tarjeta se pregunta, el apply no la mira, y el agujero se descubre en una
migración real. La regla ahora es estática: agregar una pregunta exige
declarar acá QUIÉN la consume, y el test verifica que ese consumidor
efectivamente la referencia en su fuente.
"""

from __future__ import annotations

import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src" / "sas_migrator"

# id (o plantilla f-string, para ids dinámicos) → (archivo consumidor, token
# que debe aparecer en su fuente). El token no siempre es el id: los ids
# dinámicos se consumen por el card_id o por `card.questions[0].id`.
CONSUMERS: dict[str, tuple[str, str]] = {
    "Q-001": ("core/interview/initial.py", "Q-001"),  # business_context
    "Q-002": ("core/interview/initial.py", "Q-002"),  # business_context
    "Q-003": ("service/preflight.py", "Q-003"),  # doctor: referencias prometidas
    "Q-B1M-1": ("core/interview/apply.py", "Q-B1M-1"),
    "Q-B1M-2": ("core/interview/apply.py", "Q-B1M-2"),
    "Q-B1M-3": ("core/interview/apply.py", "Q-B1M-3"),
    "Q-B2-1L": ("core/interview/apply.py", "Q-B2-1L"),
    "Q-B2-2": ("core/interview/apply.py", "Q-B2-2"),
    "Q-B2-4-": ("core/interview/apply.py", "Q-B2-4-"),
    "Q-B2-4Q": ("core/interview/apply.py", "Q-B2-4Q"),
    "Q-B3-1": ("core/interview/apply.py", "Q-B3-1"),
    "Q-B3-3": ("core/interview/apply.py", "Q-B3-3"),
    "Q-B4-1P": ("core/interview/apply.py", "Q-B4-1P"),
    "Q-B4b-1": ("core/interview/apply.py", "Q-B4b-1"),
    "Q-B4b-2": ("core/interview/apply.py", "Q-B4b-2"),
    "Q-B4b-4": ("core/interview/apply.py", "Q-B4b-4"),
    "Q-B4b-5": ("core/interview/apply.py", "B4b:step3"),  # parse_renames(free_text)
    "Q-B4b-6": ("graph/interviews.py", "Q-B4b-6"),  # confirmación del renombre
    "Q-B4b-R-": ("core/interview/apply.py", "B4b:resolve:"),  # questions[0].id
    "Q-B4c-": ("core/interview/apply.py", "B4c:api:"),
    "Q-B4d-1": ("core/interview/apply.py", "B4d:execution-target"),  # execution_target
    "Q-B4d-2": ("core/interview/apply.py", "B4d:temp-tables"),  # temp_table_strategy
    "Q-B4d-T-": ("core/interview/apply.py", "B4d:tmp:"),  # overrides por nodo
    "Q-B4e-1": ("core/interview/apply.py", "Q-B4e-1"),  # archivo vs tabla
    "Q-B4e-2": ("core/interview/apply.py", "Q-B4e-2"),  # base destino + excepciones
    "Q-B5b-1": ("core/interview/apply.py", "Q-B5b-1"),
    "Q-B6-1": ("graph/interviews.py", "Q-B6-1"),  # «detener aquí» → stop marker
    "Q-B2-4P": ("graph/interviews.py", "Q-B2-4P"),  # política nodos sin código
    "Q-B4b-RP": ("graph/interviews.py", "Q-B4b-RP"),  # política de prefijos
    "Q-B5-POL": ("graph/interviews.py", "Q-B5-POL"),  # política de mejoras
    "Q-EXEC-1": ("graph/nodes.py", "execution_authorized"),
    "Q-PLAN-1": ("core/interview/apply.py", "Q-PLAN-1"),
    "Q-{imp_id}": ("core/interview/apply.py", "B5:"),  # _improvement_decisions
}

_BUILDERS = ("post_analysis.py", "initial.py", "plan_approval.py", "execution.py")
# `id=` en Question(...) directo; `question_id=` en los helpers de tarjeta.
_ID_RE = re.compile(r'\b(?:question_)?id=f?"(Q-[^"]+)"')


def _question_keys() -> set[str]:
    keys: set[str] = set()
    for name in _BUILDERS:
        text = (SRC / "core" / "interview" / name).read_text(encoding="utf-8")
        for captured in _ID_RE.findall(text):
            prefix = captured.split("{")[0]
            # Una plantilla cuyo prefijo estático es solo "Q-" no distingue
            # nada: se registra por su plantilla completa.
            keys.add(prefix if len(prefix) > len("Q-") else captured)
    return keys


def test_toda_pregunta_declara_su_consumidor_y_el_consumidor_existe() -> None:
    keys = _question_keys()
    assert keys, "el escaneo de builders no encontró ninguna pregunta"

    sin_consumidor = sorted(k for k in keys if k not in CONSUMERS)
    assert not sin_consumidor, (
        f"pregunta(s) sin consumidor declarado: {sin_consumidor}. Cablear la "
        "respuesta a un artefacto (o eliminar la pregunta) y declararlo en "
        "CONSUMERS — una pregunta que nadie lee es una promesa rota."
    )

    for key, (rel, token) in CONSUMERS.items():
        source = (SRC / rel).read_text(encoding="utf-8")
        assert token in source, (
            f"{key}: el consumidor declarado ({rel}) ya no contiene '{token}' — "
            "o se movió el consumo (actualizar CONSUMERS) o la pregunta volvió "
            "a quedar muerta"
        )

    huerfanas = sorted(k for k in CONSUMERS if k not in keys)
    assert not huerfanas, (
        f"entrada(s) de CONSUMERS sin pregunta que las produzca: {huerfanas} — "
        "limpiar el mapa para que siga siendo la verdad"
    )
