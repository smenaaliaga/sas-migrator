"""Trazabilidad local de llamadas LLM — state/llm_trace.jsonl.

Sin esto, "el traductor anda peor esta semana" es una anécdota; con esto es
un diff de trazas: qué task, qué modelo, qué versión de prompt (hash del
system), cuántos intentos, cuántos tokens y cuánto tardó cada llamada. Es un
log local append-only por workspace — sin servicios externos.
"""

from __future__ import annotations

import hashlib
import json
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel

from sas_migrator.llm.client import StructuredCaller
from sas_migrator.llm.errors import NeedsHuman

T = TypeVar("T", bound=BaseModel)

TRACE_FILE = "llm_trace.jsonl"


def _prompt_hash(system_blocks: list[str]) -> str:
    # El hash cubre los bloques system Y la revisión de las plantillas de
    # user: un cambio en build_*_user era invisible al diff de trazas, y la
    # promesa de "saber por qué el traductor anda peor" quedaba a medias.
    from sas_migrator.llm.prompt_builder import USER_TEMPLATES_REV

    digest = hashlib.sha256(
        ("\n".join(system_blocks) + "\n" + USER_TEMPLATES_REV).encode("utf-8")
    )
    return digest.hexdigest()[:12]


class TracingCaller:
    """Decorador de cualquier StructuredCaller que registra cada llamada.

    También hace cumplir el presupuesto (``llm.max_run_cost_usd``): el gasto
    acumulado se inicializa releyendo el trace en disco (sobrevive reinicios)
    y el chequeo corre ANTES de cada llamada — el tope corta gasto futuro,
    jamás invalida trabajo ya persistido.
    """

    def __init__(self, inner: StructuredCaller, state_dir: Path):
        import threading

        from sas_migrator.llm import costs

        self._inner = inner
        self._trace_path = Path(state_dir) / TRACE_FILE
        config = getattr(inner, "config", None)
        self._budget_usd = float(getattr(config, "max_run_cost_usd", 0.0) or 0.0)
        self._price_overrides = dict(getattr(config, "prices", {}) or {})
        self._spent_usd = costs.run_totals(state_dir, self._price_overrides)["cost_usd"]
        # Traducción paralela: el append al JSONL y el acumulado de gasto se
        # serializan — dos workers no pueden intercalar media línea cada uno.
        self._lock = threading.Lock()

    def anunciar_config(self, *tasks: str) -> None:
        """Delega el anuncio al caller de adentro; no hay nada que trazar.

        Sin esto el método sería inalcanzable en una corrida real: el caller
        SIEMPRE viaja envuelto en este decorador, así que la fase que quisiera
        adelantar su anuncio se comería un AttributeError. Los callers que no
        lo implementan (los fakes viejos de un test) no rompen: se ignora.
        """
        anunciar = getattr(self._inner, "anunciar_config", None)
        if anunciar is not None:
            anunciar(*tasks)

    def _write(self, record: dict) -> None:
        self._trace_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            with open(self._trace_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")

    def call(
        self,
        *,
        task: str,
        system_blocks: list[str],
        user_content: str,
        output_model: type[T],
        max_tokens: int | None = None,
        model: str | None = None,
    ) -> T:
        from sas_migrator.llm import costs

        if self._budget_usd > 0 and self._spent_usd >= self._budget_usd:
            raise costs.BudgetExceeded(
                f"presupuesto de la corrida agotado: ~${self._spent_usd:.2f} "
                f"gastados de ${self._budget_usd:.2f} (llm.max_run_cost_usd). "
                "Subí el tope en project_config.yaml y `sas-migrator resume` "
                "— el trabajo ya hecho está persistido."
            )

        record = {
            "at": datetime.now(UTC).isoformat(),
            "task": task,
            "output_model": output_model.__name__,
            "prompt_hash": _prompt_hash(system_blocks),
            "user_chars": len(user_content),
            "model": getattr(getattr(self._inner, "config", None), "model", "fake"),
        }
        start = time.monotonic()
        try:
            result = self._inner.call(
                task=task, system_blocks=system_blocks, user_content=user_content,
                output_model=output_model, max_tokens=max_tokens, model=model,
            )
            record["outcome"] = "ok"
            return result
        except NeedsHuman as exc:
            record["outcome"] = f"needs_human:{exc.reason}"
            record["attempts"] = exc.attempts
            raise
        except Exception as exc:
            record["outcome"] = f"error:{type(exc).__name__}"
            raise
        finally:
            record["duration_ms"] = int((time.monotonic() - start) * 1000)
            # El modelo REAL de esta llamada: models_by_task puede cambiarlo
            # por tarea, y el costo se calcula con la tarifa del que corrió.
            last_model = getattr(self._inner, "last_model", None)
            if last_model:
                record["model"] = last_model
            repair = getattr(self._inner, "last_repair", None)
            if repair:
                record["repair"] = repair
            usage = getattr(self._inner, "last_usage", None)
            if usage:
                record["usage"] = usage
                cost = costs.usage_cost(
                    str(record.get("model", "")), usage, self._price_overrides
                )
                if cost is not None:
                    record["cost_usd"] = round(cost, 6)
                    with self._lock:
                        self._spent_usd += cost
            self._write(record)


def summarize(state_dir: Path) -> dict:
    """Resumen agregado del trace (por task): llamadas, fallos, duración."""
    path = Path(state_dir) / TRACE_FILE
    if not path.exists():
        return {"calls": 0, "by_task": {}}
    by_task: dict[str, dict] = {}
    total = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        total += 1
        entry = by_task.setdefault(
            rec.get("task", "?"),
            {
                "calls": 0, "ok": 0, "needs_human": 0, "errors": 0,
                "duration_ms": 0, "input_tokens": 0, "output_tokens": 0,
                "cache_read_tokens": 0, "cache_creation_tokens": 0,
            },
        )
        entry["calls"] += 1
        entry["duration_ms"] += int(rec.get("duration_ms", 0))
        # Cache observable: sin esto, "el caching rinde 0" se descubre mirando
        # el JSONL a mano — acá queda agregado por task.
        usage = rec.get("usage") or {}
        entry["input_tokens"] += usage.get("input_tokens") or 0
        entry["output_tokens"] += usage.get("output_tokens") or 0
        entry["cache_read_tokens"] += usage.get("cache_read_input_tokens") or 0
        entry["cache_creation_tokens"] += usage.get("cache_creation_input_tokens") or 0
        outcome = str(rec.get("outcome", ""))
        if outcome == "ok":
            entry["ok"] += 1
        elif outcome.startswith("needs_human"):
            entry["needs_human"] += 1
        else:
            entry["errors"] += 1
    return {"calls": total, "by_task": by_task}
