"""Lotes de traducción — ``state/translation_batches.yaml``.

Un lote es un subconjunto de los Process Flows del alcance que se traduce,
valida y documenta AHORA; el resto queda **diferido** (no excluido) y se retoma
en el lote siguiente. Es una capa sobre el plan: ``translation_plan.json`` sigue
siendo el universo completo, y el gate 5 sigue exigiendo que lo cubra entero.

No confundir con ``NodeReview.batch`` (``models/analysis.py``), que es el lote
de invocación del analista en la fase 2 y vale siempre un ``pfd_id``.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class TranslationBatch(BaseModel):
    number: int
    pfd_ids: list[str] = Field(default_factory=list)
    # Los nombres que el usuario le puso a los flujos en EG. No son la fuente
    # (los `pfd_ids` lo son): están para que el YAML se lea sin cruzarlo con
    # nodes_index.json.
    labels: list[str] = Field(default_factory=list)
    status: Literal["open", "closed"] = "open"
    closed_at: str | None = None


class TranslationBatches(BaseModel):
    version: int = 1
    batches: list[TranslationBatch] = Field(default_factory=list)
