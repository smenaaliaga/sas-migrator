"""Cliente LLM: retry acotado → NeedsHuman, refusal, transporte propaga.

El SDK anthropic NO está instalado en CI (extra `llm` opcional): estos tests
inyectan un módulo fake en sys.modules. Que este archivo importe
`sas_migrator.llm.*` en el top-level ya prueba que el paquete no requiere el
SDK para importarse.
"""

from __future__ import annotations

import os
import sys
import types
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from sas_migrator.core.config import LlmConfig, ProjectConfig
from sas_migrator.llm import runtime
from sas_migrator.llm.client import AnthropicCaller
from sas_migrator.llm.errors import NeedsHuman
from sas_migrator.llm.fake import FakeCaller


class Demo(BaseModel):
    x: int


def _ok(x: int) -> SimpleNamespace:
    return SimpleNamespace(stop_reason="end_turn", parsed_output=Demo(x=x))


def _invalid() -> SimpleNamespace:
    return SimpleNamespace(stop_reason="end_turn", parsed_output=None)


def _refusal() -> SimpleNamespace:
    return SimpleNamespace(stop_reason="refusal", parsed_output=None)


class _FakeStream:
    """Contextmanager con get_final_message(), como el del SDK."""

    def __init__(self, item):
        self._item = item

    def __enter__(self):
        if isinstance(self._item, Exception):
            raise self._item
        return self

    def __exit__(self, *exc):
        return False

    def get_final_message(self):
        return self._item


def _install_fake_sdk(monkeypatch, script: list, stream_calls: list | None = None):
    mod = types.ModuleType("anthropic")

    class APIError(Exception):
        pass

    class RateLimitError(APIError):
        pass

    calls: list[dict] = []
    native_streams = stream_calls if stream_calls is not None else []

    class _Messages:
        def parse(self, **kwargs):
            calls.append(kwargs)
            item = script.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        def stream(self, **kwargs):
            native_streams.append(kwargs)
            return _FakeStream(script.pop(0))

    class AnthropicFoundry:
        def __init__(self, **_kw):
            self.messages = _Messages()

    mod.APIError = APIError
    mod.RateLimitError = RateLimitError
    mod.AnthropicFoundry = AnthropicFoundry
    monkeypatch.setitem(sys.modules, "anthropic", mod)
    # Foundry es el único backend y su cliente exige las dos: sin ellas,
    # `_build_client` corta antes de lo que cada test quiere probar. Los tests
    # que prueban justamente su ausencia las borran después.
    monkeypatch.setenv("ANTHROPIC_FOUNDRY_API_KEY", "no-es-una-key")
    monkeypatch.setenv("ANTHROPIC_FOUNDRY_RESOURCE", "recurso-de-test")
    return mod, calls


# ── AnthropicCaller ─────────────────────────────────────────────────────────

def test_success_first_try_returns_validated_model(monkeypatch) -> None:
    _, calls = _install_fake_sdk(monkeypatch, [_ok(7)])
    caller = AnthropicCaller(LlmConfig())
    result = caller.call(
        task="demo", system_blocks=["contexto estable"], user_content="dato",
        output_model=Demo,
    )
    assert result == Demo(x=7)
    # el default del schema es la config recomendada: base haiku, y "demo" no
    # es una de las tareas con override a sonnet
    assert calls[0]["model"] == "claude-haiku-4-5"
    # prompt caching: breakpoint en el último bloque system, con TTL 1h (el
    # de 5m expiraba entre nodos consecutivos y el prefijo se re-pagaba).
    assert calls[0]["system"][-1]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    # sin parámetros de sampling ni thinking
    assert "temperature" not in calls[0] and "thinking" not in calls[0]


def test_cache_escalonado_un_breakpoint_por_bloque(monkeypatch) -> None:
    """Con un solo breakpoint al final, cambiar el bloque de proyecto
    invalidaba también el prefijo compartido (contrato + few-shot)."""
    _, calls = _install_fake_sdk(monkeypatch, [_ok(1), _ok(2)])
    caller = AnthropicCaller(LlmConfig())
    caller.call(task="t", system_blocks=["contrato", "fewshot", "proyecto"],
                user_content="c", output_model=Demo)
    system = calls[0]["system"]
    assert all(
        b.get("cache_control") == {"type": "ephemeral", "ttl": "1h"} for b in system
    )

    # más bloques que breakpoints permitidos: los ÚLTIMOS 4 los llevan
    caller.call(task="t", system_blocks=["a", "b", "c", "d", "e"],
                user_content="c", output_model=Demo)
    system = calls[1]["system"]
    assert "cache_control" not in system[0]
    assert all("cache_control" in b for b in system[1:])


def test_cache_ttl_5m_no_manda_el_parametro(monkeypatch) -> None:
    """5m es el default del API: no se manda, y el request queda con la forma
    de siempre para quien vuelve al comportamiento anterior."""
    _, calls = _install_fake_sdk(monkeypatch, [_ok(1)])
    caller = AnthropicCaller(LlmConfig(cache_ttl="5m"))
    caller.call(task="t", system_blocks=["contrato"], user_content="c",
                output_model=Demo)
    assert calls[0]["system"][-1]["cache_control"] == {"type": "ephemeral"}


def test_la_escritura_de_cache_1h_se_factura_al_doble() -> None:
    """Sin el desglose por TTL, una corrida con cache 1h se subestimaba: la
    tarifa de la tabla (input × 1.25) es la de 5m; la de 1h es input × 2."""
    from sas_migrator.llm.costs import usage_cost

    usage_5m = {"input_tokens": 0, "output_tokens": 0,
                "cache_creation_input_tokens": 1_000_000}
    usage_1h = dict(usage_5m, cache_creation={"ephemeral_1h_input_tokens": 1_000_000})

    assert usage_cost("claude-haiku-4-5", usage_5m) == pytest.approx(1.25)
    assert usage_cost("claude-haiku-4-5", usage_1h) == pytest.approx(2.0)


def test_retry_bounded_then_needs_human(monkeypatch) -> None:
    _, calls = _install_fake_sdk(monkeypatch, [_invalid(), _invalid(), _invalid()])
    caller = AnthropicCaller(LlmConfig(max_validation_retries=3))
    with pytest.raises(NeedsHuman) as exc:
        caller.call(task="traduccion", system_blocks=[], user_content="c",
                    output_model=Demo)
    assert exc.value.reason == "validation_retries_exhausted"
    assert exc.value.attempts == 3
    assert len(calls) == 3
    # cada retry agrega un mensaje user correctivo
    assert len(calls[1]["messages"]) == 2
    assert "no validó" in calls[1]["messages"][-1]["content"]


def test_recovers_on_second_attempt(monkeypatch) -> None:
    _install_fake_sdk(monkeypatch, [_invalid(), _ok(3)])
    caller = AnthropicCaller(LlmConfig())
    assert caller.call(task="t", system_blocks=[], user_content="c",
                       output_model=Demo) == Demo(x=3)


def test_refusal_is_needs_human_not_crash(monkeypatch) -> None:
    _install_fake_sdk(monkeypatch, [_refusal()])
    caller = AnthropicCaller(LlmConfig())
    with pytest.raises(NeedsHuman) as exc:
        caller.call(task="t", system_blocks=[], user_content="c", output_model=Demo)
    assert exc.value.reason == "refusal"


def test_transport_errors_propagate(monkeypatch) -> None:
    mod, _ = _install_fake_sdk(monkeypatch, [])
    caller = AnthropicCaller(LlmConfig())
    caller._client.messages.parse = lambda **kw: (_ for _ in ()).throw(
        mod.RateLimitError("429")
    )
    with pytest.raises(mod.RateLimitError):
        caller.call(task="t", system_blocks=[], user_content="c", output_model=Demo)


def test_sdk_validation_exception_counts_as_attempt(monkeypatch) -> None:
    _install_fake_sdk(monkeypatch, [ValueError("schema"), ValueError("schema")])
    caller = AnthropicCaller(LlmConfig(max_validation_retries=2))
    with pytest.raises(NeedsHuman) as exc:
        caller.call(task="t", system_blocks=[], user_content="c", output_model=Demo)
    assert exc.value.attempts == 2


def test_max_tokens_truncation_es_needs_human_sin_reintentar(monkeypatch) -> None:
    """Mismo prompt + mismo tope = mismo corte: reintentar es gastar en vano."""
    _, calls = _install_fake_sdk(
        monkeypatch,
        [SimpleNamespace(stop_reason="max_tokens", parsed_output=None), _ok(1)],
    )
    caller = AnthropicCaller(LlmConfig(max_validation_retries=3))
    with pytest.raises(NeedsHuman) as exc:
        caller.call(task="translate", system_blocks=[], user_content="c",
                    output_model=Demo)
    assert exc.value.reason == "output_truncated"
    assert len(calls) == 1, "no debe reintentar: el segundo response quedó sin usar"
    assert "max_tokens_by_task" in exc.value.detail


def test_last_usage_se_resetea_al_entrar_y_captura_cache_creation(monkeypatch) -> None:
    usage = SimpleNamespace(
        input_tokens=100, output_tokens=20,
        cache_read_input_tokens=0, cache_creation_input_tokens=4200,
    )
    mod, _ = _install_fake_sdk(
        monkeypatch,
        [SimpleNamespace(stop_reason="end_turn", parsed_output=Demo(x=1), usage=usage)],
    )
    caller = AnthropicCaller(LlmConfig())
    caller.call(task="t", system_blocks=[], user_content="c", output_model=Demo)
    assert caller.last_usage["cache_creation_input_tokens"] == 4200

    # Falla de transporte: el usage de la llamada anterior NO debe sobrevivir.
    caller._client.messages.parse = lambda **kw: (_ for _ in ()).throw(
        mod.RateLimitError("429")
    )
    with pytest.raises(mod.RateLimitError):
        caller.call(task="t", system_blocks=[], user_content="c", output_model=Demo)
    assert caller.last_usage is None


def test_models_by_task_elige_el_modelo_por_tarea(monkeypatch) -> None:
    """haiku-para-todo fue el anti-patrón medido: la traducción amerita el
    modelo fuerte, el matching no necesita pagarlo."""
    _, calls = _install_fake_sdk(monkeypatch, [_ok(1), _ok(2)])
    caller = AnthropicCaller(
        LlmConfig(model="claude-haiku-4-5", models_by_task={"translation": "claude-opus-5"})
    )
    caller.call(task="translation", system_blocks=[], user_content="c", output_model=Demo)
    assert calls[0]["model"] == "claude-opus-5"
    assert caller.last_model == "claude-opus-5", "el trace registra el modelo real"
    caller.call(task="matching", system_blocks=[], user_content="c", output_model=Demo)
    assert calls[1]["model"] == "claude-haiku-4-5"


def test_runtime_cachea_el_caller_por_workspace(tmp_path, monkeypatch) -> None:
    """La degradación native→tool y el presupuesto viven en la instancia:
    reconstruirla por fase los reseteaba."""
    _install_fake_sdk(monkeypatch, [])
    monkeypatch.setattr("sas_migrator.llm.env.load_env", lambda ws=None: None)
    runtime.set_caller(None)  # limpia override y cache
    c1 = runtime.get_caller(tmp_path)
    c2 = runtime.get_caller(tmp_path)
    assert c1 is c2
    otro = tmp_path / "otro"
    otro.mkdir()
    assert runtime.get_caller(otro) is not c1
    runtime.set_caller(None)


def test_max_tokens_by_task_gana_al_default(monkeypatch) -> None:
    streams: list = []
    _, calls = _install_fake_sdk(monkeypatch, [_ok(1), _ok(2)], streams)
    caller = AnthropicCaller(
        LlmConfig(max_tokens=16000, max_tokens_by_task={"translate": 32000})
    )
    # 32000 supera el umbral de streaming: el tope de la tarea viaja igual, por
    # el camino que corresponde.
    caller.call(task="translate", system_blocks=[], user_content="c", output_model=Demo)
    assert streams[0]["max_tokens"] == 32000
    caller.call(task="matching", system_blocks=[], user_content="c", output_model=Demo)
    assert calls[0]["max_tokens"] == 16000


# ── structured outputs: nativo y degradación a tool use ─────────────────────

def _tool_response(**payload) -> SimpleNamespace:
    block = SimpleNamespace(type="tool_use", input=payload)
    return SimpleNamespace(stop_reason="tool_use", content=[block])


def _no_tool_response() -> SimpleNamespace:
    return SimpleNamespace(
        stop_reason="end_turn", content=[SimpleNamespace(type="text", text="hola")]
    )


def _add_create(mod, script: list, calls: list, stream_calls: list | None = None):
    """Agrega messages.create y messages.stream (camino tool use) al SDK fake."""
    stream_log = stream_calls if stream_calls is not None else []
    _Stream = _FakeStream

    class _Messages(mod.AnthropicFoundry().messages.__class__):
        def create(self, **kwargs):
            calls.append(kwargs)
            item = script.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        def stream(self, **kwargs):
            stream_log.append(kwargs)
            return _Stream(script.pop(0))

    class AnthropicFoundry:
        def __init__(self, **_kw):
            self.messages = _Messages()

    mod.AnthropicFoundry = AnthropicFoundry
    return mod


def test_tool_mode_forces_the_tool_and_validates(monkeypatch) -> None:
    mod, _ = _install_fake_sdk(monkeypatch, [])
    create_calls: list = []
    _add_create(mod, [_tool_response(x=11)], create_calls)

    caller = AnthropicCaller(LlmConfig(structured_mode="tool"))
    result = caller.call(task="t", system_blocks=[], user_content="c", output_model=Demo)

    assert result == Demo(x=11)
    sent = create_calls[0]
    assert sent["tool_choice"] == {"type": "tool", "name": "responder"}
    assert sent["tools"][0]["input_schema"]["properties"]["x"]["type"] == "integer"
    # nunca strict: es justo lo que el workspace de Foundry no soporta
    assert "strict" not in sent["tools"][0]


def test_auto_degrades_when_backend_lacks_structured_outputs(monkeypatch) -> None:
    """El 400 de Foundry conmuta a tool use sin gastar un intento de validación."""
    mod, parse_calls = _install_fake_sdk(monkeypatch, [])
    create_calls: list = []
    _add_create(mod, [_tool_response(x=4)], create_calls)

    caller = AnthropicCaller(LlmConfig(structured_mode="auto", max_validation_retries=1))
    caller._client.messages.parse = lambda **kw: (_ for _ in ()).throw(
        mod.APIError("400 structured_outputs not supported in your workspace")
    )

    assert caller.call(task="t", system_blocks=[], user_content="c",
                       output_model=Demo) == Demo(x=4)
    assert caller._mode == "tool"  # queda fijado para el resto de la corrida
    assert len(create_calls) == 1


def test_native_mode_does_not_degrade(monkeypatch) -> None:
    """Con structured_mode=native el 400 se propaga: el usuario pidió nativo."""
    mod, _ = _install_fake_sdk(monkeypatch, [])
    caller = AnthropicCaller(LlmConfig(structured_mode="native"))
    caller._client.messages.parse = lambda **kw: (_ for _ in ()).throw(
        mod.APIError("400 structured_outputs not supported in your workspace")
    )
    with pytest.raises(mod.APIError):
        caller.call(task="t", system_blocks=[], user_content="c", output_model=Demo)


def test_other_api_errors_never_degrade(monkeypatch) -> None:
    mod, _ = _install_fake_sdk(monkeypatch, [])
    caller = AnthropicCaller(LlmConfig(structured_mode="auto"))
    caller._client.messages.parse = lambda **kw: (_ for _ in ()).throw(
        mod.RateLimitError("429")
    )
    with pytest.raises(mod.RateLimitError):
        caller.call(task="t", system_blocks=[], user_content="c", output_model=Demo)
    assert caller._mode == "native"


class DemoLista(BaseModel):
    xs: list[str]


def test_tool_mode_repara_lista_entregada_como_string_json(monkeypatch) -> None:
    """Modelos chicos devuelven a veces cells='["..."]' — la lista serializada
    como string. Antes eso quemaba TODOS los reintentos con el mismo error de
    validación y caía a needs_human; ahora se repara con json.loads."""
    mod, _ = _install_fake_sdk(monkeypatch, [])
    create_calls: list = []
    _add_create(mod, [_tool_response(xs='["a", "b"]')], create_calls)

    caller = AnthropicCaller(LlmConfig(structured_mode="tool"))
    result = caller.call(task="t", system_blocks=[], user_content="c",
                         output_model=DemoLista)
    assert result.xs == ["a", "b"]
    assert len(create_calls) == 1, "reparado en el acto, sin gastar reintentos"


def test_tool_mode_repara_json_con_cola_xml_pegada(monkeypatch) -> None:
    """Sonnet 5 arranca el valor como JSON y se pasa a la sintaxis XML de tool
    call a mitad de camino, tragándose los campos que seguían (NH-001 de
    Síntesis_M_CR18: traceability se comió a confidence). json.loads se atraganta
    con la cola; raw_decode lee el objeto y la descarta."""
    mod, _ = _install_fake_sdk(monkeypatch, [])
    create_calls: list = []
    sucio = '["a", "b"]\n</parameter>\n<parameter name="confidence">low'
    _add_create(mod, [_tool_response(xs=sucio)], create_calls)

    caller = AnthropicCaller(LlmConfig(structured_mode="tool"))
    result = caller.call(task="t", system_blocks=[], user_content="c",
                         output_model=DemoLista)
    assert result.xs == ["a", "b"]
    assert len(create_calls) == 1, "reparado en el acto, sin gastar reintentos"


def test_native_mode_tambien_repara_y_lo_declara(monkeypatch) -> None:
    """La reparación corría solo en tool mode: la MISMA respuesta con la lista
    entregada como string se curaba en un camino y quemaba los reintentos en
    el otro. Y toda reparación se declara en last_repair (→ trace)."""
    from types import SimpleNamespace

    _, calls = _install_fake_sdk(monkeypatch, [
        SimpleNamespace(stop_reason="end_turn", parsed_output={"xs": '["a", "b"]'}),
    ])
    caller = AnthropicCaller(LlmConfig())
    result = caller.call(task="t", system_blocks=[], user_content="c",
                         output_model=DemoLista)
    assert result.xs == ["a", "b"]
    assert len(calls) == 1, "reparado en el acto, sin gastar reintentos"
    assert "contrato reparado" in (caller.last_repair or "")


class DemoConWarnings(BaseModel):
    xs: list[str]
    warnings: list[str] = []


def test_la_reparacion_queda_declarada_en_los_warnings_del_contrato(monkeypatch) -> None:
    """Los campos sepultados tras la cola XML toman su default en silencio
    (confidence caía a low sin que nadie lo viera): si el contrato tiene
    warnings, la reparación queda escrita ahí, a la vista del revisor."""
    mod, _ = _install_fake_sdk(monkeypatch, [])
    _add_create(mod, [_tool_response(xs='["a"]')], [])

    caller = AnthropicCaller(LlmConfig(structured_mode="tool"))
    result = caller.call(task="t", system_blocks=[], user_content="c",
                         output_model=DemoConWarnings)
    assert result.xs == ["a"]
    assert any("contrato reparado" in w for w in result.warnings)


def test_tool_mode_string_irreparable_sigue_agotando_reintentos(monkeypatch) -> None:
    mod, _ = _install_fake_sdk(monkeypatch, [])
    _add_create(mod, [_tool_response(xs="[roto"), _tool_response(xs="[roto")], [])

    caller = AnthropicCaller(LlmConfig(structured_mode="tool", max_validation_retries=2))
    with pytest.raises(NeedsHuman) as exc:
        caller.call(task="t", system_blocks=[], user_content="c",
                    output_model=DemoLista)
    assert exc.value.reason == "validation_retries_exhausted"


def test_tool_mode_con_tope_grande_usa_streaming(monkeypatch) -> None:
    """Con max_tokens > 16000 el SDK veta el request no-streaming ('Streaming
    is required...') ANTES de llamar a la API — 27 nodos fallaron instantáneo
    en producción. Sobre el umbral, el camino tool use pasa a stream."""
    mod, _ = _install_fake_sdk(monkeypatch, [])
    create_calls: list = []
    stream_calls: list = []
    _add_create(mod, [_tool_response(x=9)], create_calls, stream_calls)

    caller = AnthropicCaller(
        LlmConfig(structured_mode="tool", max_tokens_by_task={"t": 64000})
    )
    result = caller.call(task="t", system_blocks=[], user_content="c", output_model=Demo)

    assert result == Demo(x=9)
    assert len(stream_calls) == 1 and stream_calls[0]["max_tokens"] == 64000
    assert create_calls == [], "sobre el umbral no se usa create"


def test_tool_mode_con_tope_chico_sigue_sin_streaming(monkeypatch) -> None:
    mod, _ = _install_fake_sdk(monkeypatch, [])
    create_calls: list = []
    stream_calls: list = []
    _add_create(mod, [_tool_response(x=3)], create_calls, stream_calls)

    caller = AnthropicCaller(LlmConfig(structured_mode="tool"))  # default 16000
    assert caller.call(task="t", system_blocks=[], user_content="c",
                       output_model=Demo) == Demo(x=3)
    assert len(create_calls) == 1 and stream_calls == []


def test_camino_nativo_con_tope_grande_usa_streaming(monkeypatch) -> None:
    """El fix del tool use no alcanzaba: con structured outputs nativos (el
    caso real de producción) el veto del SDK llegaba igual. get_final_message()
    devuelve un ParsedMessage, así que _extract no nota la diferencia."""
    stream_calls: list = []
    _, parse_calls = _install_fake_sdk(monkeypatch, [_ok(5)], stream_calls)

    caller = AnthropicCaller(LlmConfig(max_tokens_by_task={"t": 64000}))
    result = caller.call(task="t", system_blocks=["ctx"], user_content="c",
                         output_model=Demo)

    assert result == Demo(x=5)
    assert len(stream_calls) == 1 and stream_calls[0]["max_tokens"] == 64000
    assert stream_calls[0]["output_format"] is Demo, "el stream nativo parsea"
    assert parse_calls == [], "sobre el umbral no se usa parse"


def test_veto_de_streaming_del_sdk_no_se_disfraza_de_validacion(monkeypatch) -> None:
    """Red de seguridad: si el veto llegara por un camino no cubierto, se corta
    con error accionable en vez de quemar N reintentos idénticos."""
    mod, _ = _install_fake_sdk(monkeypatch, [
        ValueError("Streaming is required for operations that may take longer "
                   "than 10 minutes"),
    ])
    caller = AnthropicCaller(LlmConfig(max_validation_retries=3))
    with pytest.raises(RuntimeError, match="exige streaming"):
        caller.call(task="t", system_blocks=[], user_content="c", output_model=Demo)


def test_tool_mode_missing_tool_call_exhausts_to_needs_human(monkeypatch) -> None:
    mod, _ = _install_fake_sdk(monkeypatch, [])
    _add_create(mod, [_no_tool_response(), _no_tool_response()], [])

    caller = AnthropicCaller(LlmConfig(structured_mode="tool", max_validation_retries=2))
    with pytest.raises(NeedsHuman) as exc:
        caller.call(task="t", system_blocks=[], user_content="c", output_model=Demo)
    assert exc.value.reason == "validation_retries_exhausted"
    assert exc.value.attempts == 2


def test_retry_en_modo_tool_incluye_el_turno_fallido(monkeypatch) -> None:
    """El retry sin memoria era la misma tirada otra vez. Ahora el modelo ve su
    tool_use rechazado y la corrección viaja como tool_result is_error (el API
    exige un tool_result por cada tool_use del historial)."""
    mod, _ = _install_fake_sdk(monkeypatch, [])
    create_calls: list = []
    bad = SimpleNamespace(
        stop_reason="tool_use",
        content=[SimpleNamespace(type="tool_use", id="toolu_01", input={"x": "no-int"})],
    )
    _add_create(mod, [bad, _tool_response(x=5)], create_calls)

    caller = AnthropicCaller(LlmConfig(structured_mode="tool"))
    assert caller.call(task="t", system_blocks=[], user_content="c",
                       output_model=Demo) == Demo(x=5)

    retry_messages = create_calls[1]["messages"]
    assert [m["role"] for m in retry_messages] == ["user", "assistant", "user"]
    assistant = retry_messages[1]["content"][0]
    assert assistant["type"] == "tool_use" and assistant["input"] == {"x": "no-int"}
    result = retry_messages[2]["content"][0]
    assert result["type"] == "tool_result" and result["tool_use_id"] == "toolu_01"
    assert result["is_error"] is True and "no validó" in result["content"]


def test_tool_mode_refusal_is_still_needs_human(monkeypatch) -> None:
    mod, _ = _install_fake_sdk(monkeypatch, [])
    _add_create(mod, [SimpleNamespace(stop_reason="refusal", content=[])], [])

    caller = AnthropicCaller(LlmConfig(structured_mode="tool"))
    with pytest.raises(NeedsHuman) as exc:
        caller.call(task="t", system_blocks=[], user_content="c", output_model=Demo)
    assert exc.value.reason == "refusal"


# ── credenciales de Foundry, el único backend ───────────────────────────────

def _add_foundry(mod, recorder: dict):
    """Envuelve el cliente del fake para registrar con qué se lo construyó."""
    base = mod.AnthropicFoundry

    class Recording(base):
        def __init__(self, **kw):
            recorder.update(kw)
            super().__init__(**kw)

    mod.AnthropicFoundry = Recording
    return mod


def test_foundry_provider_uses_foundry_client(monkeypatch) -> None:
    mod, _ = _install_fake_sdk(monkeypatch, [_ok(1)])
    built: dict = {}
    _add_foundry(mod, built)
    monkeypatch.setenv("ANTHROPIC_FOUNDRY_API_KEY", "azure-key")
    monkeypatch.delenv("ANTHROPIC_FOUNDRY_RESOURCE", raising=False)

    caller = AnthropicCaller(LlmConfig(provider="foundry", foundry_resource="mi-recurso"))

    assert built == {
        "api_key": "azure-key",
        "resource": "mi-recurso",
        "max_retries": LlmConfig().max_transport_retries,
    }
    # la superficie de llamada no cambia entre proveedores
    assert caller.call(task="t", system_blocks=[], user_content="c",
                       output_model=Demo) == Demo(x=1)


def test_foundry_resource_env_overrides_config(monkeypatch) -> None:
    mod, _ = _install_fake_sdk(monkeypatch, [])
    built: dict = {}
    _add_foundry(mod, built)
    monkeypatch.setenv("ANTHROPIC_FOUNDRY_API_KEY", "k")
    monkeypatch.setenv("ANTHROPIC_FOUNDRY_RESOURCE", "recurso-de-entorno")

    AnthropicCaller(LlmConfig(provider="foundry", foundry_resource="recurso-de-yaml"))

    assert built["resource"] == "recurso-de-entorno"


def test_foundry_missing_key_names_the_variable(monkeypatch) -> None:
    mod, _ = _install_fake_sdk(monkeypatch, [])
    _add_foundry(mod, {})
    monkeypatch.delenv("ANTHROPIC_FOUNDRY_API_KEY", raising=False)

    with pytest.raises(RuntimeError, match="ANTHROPIC_FOUNDRY_API_KEY"):
        AnthropicCaller(LlmConfig(provider="foundry", foundry_resource="r"))


def test_foundry_missing_resource_is_explicit(monkeypatch) -> None:
    mod, _ = _install_fake_sdk(monkeypatch, [])
    _add_foundry(mod, {})
    monkeypatch.setenv("ANTHROPIC_FOUNDRY_API_KEY", "k")
    monkeypatch.delenv("ANTHROPIC_FOUNDRY_RESOURCE", raising=False)

    with pytest.raises(RuntimeError, match="foundry_resource"):
        AnthropicCaller(LlmConfig(provider="foundry"))


def test_foundry_on_old_sdk_says_to_upgrade(monkeypatch) -> None:
    mod, _ = _install_fake_sdk(monkeypatch, [])
    monkeypatch.delattr(mod, "AnthropicFoundry")  # SDK viejo: no expone la clase
    monkeypatch.setenv("ANTHROPIC_FOUNDRY_API_KEY", "k")

    with pytest.raises(RuntimeError, match="AnthropicFoundry"):
        AnthropicCaller(LlmConfig(provider="foundry", foundry_resource="r"))


def test_la_api_directa_ya_no_es_un_backend_posible() -> None:
    """`anthropic` salió del proyecto: un config que lo pide falla al VALIDAR,
    no en la primera llamada de la fase 2 con el plan ya aprobado."""
    with pytest.raises(Exception) as exc:
        LlmConfig(provider="anthropic")
    assert "provider" in str(exc.value)


def test_env_loader_precedence(tmp_path, monkeypatch) -> None:
    """workspace/.env gana sobre el del repo; el entorno real gana sobre ambos."""
    pytest.importorskip("dotenv")
    from sas_migrator.llm import env as env_mod

    repo = tmp_path / "repo"
    ws = tmp_path / "ws"
    repo.mkdir()
    ws.mkdir()
    (repo / ".env").write_text(
        "DEL_REPO=repo\nCOMPARTIDA=repo\nYA_EXPORTADA=repo\n", encoding="utf-8"
    )
    (ws / ".env").write_text("COMPARTIDA=workspace\n", encoding="utf-8")

    monkeypatch.chdir(repo)
    monkeypatch.setenv("YA_EXPORTADA", "del-entorno")
    for name in ("DEL_REPO", "COMPARTIDA"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(env_mod, "_loaded", set())

    env_mod.load_env(ws)

    import os

    assert os.environ["COMPARTIDA"] == "workspace"  # el workspace es más específico
    assert os.environ["DEL_REPO"] == "repo"  # el del repo completa lo que falta
    assert os.environ["YA_EXPORTADA"] == "del-entorno"  # nada pisa al entorno


# ── FakeCaller ──────────────────────────────────────────────────────────────

def test_fake_caller_validates_and_sequences() -> None:
    fake = FakeCaller({
        "a": Demo(x=1),
        "b": [Demo(x=2), Demo(x=3)],
        "c": NeedsHuman(task="c", reason="refusal", attempts=1),
        "d": lambda user: Demo(x=len(user)),
    })
    assert fake.call(task="a", system_blocks=[], user_content="", output_model=Demo).x == 1
    assert fake.call(task="b", system_blocks=[], user_content="", output_model=Demo).x == 2
    assert fake.call(task="b", system_blocks=[], user_content="", output_model=Demo).x == 3
    with pytest.raises(NeedsHuman):
        fake.call(task="c", system_blocks=[], user_content="", output_model=Demo)
    assert fake.call(task="d", system_blocks=[], user_content="xy", output_model=Demo).x == 2
    with pytest.raises(KeyError):
        fake.call(task="zzz", system_blocks=[], user_content="", output_model=Demo)
    assert [c["task"] for c in fake.calls[:3]] == ["a", "b", "b"]


def test_fake_caller_rejects_contract_violations() -> None:
    from pydantic import ValidationError

    fake = FakeCaller({"a": {"x": "no-es-int"}})
    with pytest.raises(ValidationError):
        fake.call(task="a", system_blocks=[], user_content="", output_model=Demo)


# ── runtime ─────────────────────────────────────────────────────────────────

def test_runtime_override_wins(tmp_path) -> None:
    fake = FakeCaller({"t": Demo(x=9)})
    runtime.set_caller(fake)
    try:
        caller = runtime.get_caller(tmp_path)
        assert caller is fake
    finally:
        runtime.set_caller(None)


def test_config_estricta_nombra_la_clave_desconocida(tmp_path) -> None:
    """Un typo (`max_worker`) ya no se ignora en silencio: el error dice
    exactamente qué clave sobra y dónde mirar la referencia."""
    from sas_migrator.core.config import load_project_config

    (tmp_path / "project_config.yaml").write_text(
        "llm:\n  max_worker: 4\nsecciones_muertas:\n  x: 1\n", encoding="utf-8"
    )
    with pytest.raises(ValueError) as exc:
        load_project_config(tmp_path)
    mensaje = str(exc.value)
    assert "llm.max_worker" in mensaje
    assert "secciones_muertas" in mensaje
    assert "sas-migrator init" in mensaje  # dónde está la referencia de claves


def test_llm_config_defaults_and_yaml(tmp_path) -> None:
    """El default del schema y la plantilla de `init` son LA MISMA config
    recomendada — eran dos fuentes de verdad y ya habían divergido."""
    cfg = ProjectConfig().llm
    assert cfg.model == "claude-haiku-4-5"
    assert cfg.models_by_task["translation"] == "claude-sonnet-5"
    assert cfg.models_by_task["verify"] == "claude-sonnet-5"
    assert cfg.models_by_task["mismatch_diagnosis"] == "claude-sonnet-5"
    (tmp_path / "project_config.yaml").write_text(
        "llm:\n  model: claude-sonnet-5\n  max_validation_retries: 2\n",
        encoding="utf-8",
    )
    from sas_migrator.core.config import load_project_config

    cfg = load_project_config(tmp_path)
    assert cfg.llm.model == "claude-sonnet-5"
    assert cfg.llm.max_validation_retries == 2


def test_reintentos_de_transporte_configurables_y_altos_por_defecto() -> None:
    """Un 529 pasajero no puede cortar una fase que traduce decenas de nodos."""
    from sas_migrator.core.config import LlmConfig
    from sas_migrator.llm.client import AnthropicCaller

    assert LlmConfig().max_transport_retries > 2, "el default del SDK es corto"

    capturado = {}

    class _FakeFoundry:
        def __init__(self, **kwargs):
            capturado.update(kwargs)

    class _FakeSDK:
        AnthropicFoundry = _FakeFoundry

    os.environ["ANTHROPIC_FOUNDRY_API_KEY"] = "k"
    try:
        AnthropicCaller._build_client(
            _FakeSDK, LlmConfig(foundry_resource="r", max_transport_retries=7)
        )
    finally:
        del os.environ["ANTHROPIC_FOUNDRY_API_KEY"]
    assert capturado["max_retries"] == 7


def test_credencial_faltante_dice_que_env_se_consulto(tmp_path, monkeypatch) -> None:
    """El .env del repo NO se lee desde otro cwd: el error tiene que decirlo.

    Con el comando instalado global y ejecutado desde el workspace, la búsqueda
    hacia arriba nunca llega al repo. Sin la lista de rutas consultadas, un fix
    de treinta segundos se vuelve una cacería.
    """
    from sas_migrator.llm import env as env_mod

    ws = tmp_path / "mi_migracion"
    ws.mkdir()
    # Sin esto el test depende del ~/.sas-migrator/.env real de quien lo corra.
    monkeypatch.setattr(env_mod, "USER_ENV", tmp_path / "sin-env" / ".env")
    monkeypatch.setattr(env_mod, "_loaded", set())
    monkeypatch.setattr(env_mod, "_consulted", [])
    monkeypatch.chdir(ws)
    monkeypatch.delenv("ANTHROPIC_FOUNDRY_API_KEY", raising=False)
    env_mod.load_env(ws)

    class _FakeSDK:
        AnthropicFoundry = object

    with pytest.raises(RuntimeError) as exc:
        AnthropicCaller._build_client(
            _FakeSDK, LlmConfig(provider="foundry", foundry_resource="r")
        )

    mensaje = str(exc.value)
    assert "ANTHROPIC_FOUNDRY_API_KEY" in mensaje
    assert str(ws.resolve() / ".env") in mensaje, "la ruta exacta que hay que crear"
    assert "no existe" in mensaje


def test_env_de_maquina_resuelve_la_credencial_desde_cualquier_carpeta(
    tmp_path, monkeypatch
) -> None:
    """El caso del comando global: cwd lejos del repo, key igual encontrada."""
    from sas_migrator.llm import env as env_mod

    user_env = tmp_path / "home" / ".sas-migrator" / ".env"
    user_env.parent.mkdir(parents=True)
    user_env.write_text("ANTHROPIC_FOUNDRY_API_KEY=k-de-maquina\n", encoding="utf-8")

    ws = tmp_path / "migraciones" / "proyecto"
    ws.mkdir(parents=True)
    monkeypatch.setattr(env_mod, "USER_ENV", user_env)
    monkeypatch.setattr(env_mod, "_loaded", set())
    monkeypatch.setattr(env_mod, "_consulted", [])
    monkeypatch.chdir(ws)
    monkeypatch.delenv("ANTHROPIC_FOUNDRY_API_KEY", raising=False)

    env_mod.load_env(ws)
    assert os.environ["ANTHROPIC_FOUNDRY_API_KEY"] == "k-de-maquina"


def test_el_workspace_le_gana_al_env_de_maquina(tmp_path, monkeypatch) -> None:
    """Una migración con cuenta propia debe poder pisar el default de máquina."""
    from sas_migrator.llm import env as env_mod

    user_env = tmp_path / "home" / ".sas-migrator" / ".env"
    user_env.parent.mkdir(parents=True)
    user_env.write_text("ANTHROPIC_FOUNDRY_API_KEY=k-de-maquina\n", encoding="utf-8")

    ws = tmp_path / "proyecto"
    ws.mkdir()
    (ws / ".env").write_text("ANTHROPIC_FOUNDRY_API_KEY=k-del-workspace\n", encoding="utf-8")

    monkeypatch.setattr(env_mod, "USER_ENV", user_env)
    monkeypatch.setattr(env_mod, "_loaded", set())
    monkeypatch.setattr(env_mod, "_consulted", [])
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ANTHROPIC_FOUNDRY_API_KEY", raising=False)

    env_mod.load_env(ws)
    assert os.environ["ANTHROPIC_FOUNDRY_API_KEY"] == "k-del-workspace"


# ── thinking / effort por config y por tarea ────────────────────────────────
#
# Sin estas palancas en el config, cambiar `model` cambiaba el comportamiento
# en silencio: Haiku 4.5 no piensa si no se lo piden y Sonnet 5 piensa por
# default, con el mismo código y el mismo YAML.

def test_sin_config_no_se_manda_thinking_ni_effort(monkeypatch) -> None:
    """El default es no opinar: rige el default del modelo, como siempre."""
    _, calls = _install_fake_sdk(monkeypatch, [_ok(1)])
    AnthropicCaller(LlmConfig()).call(
        task="translation", system_blocks=["s"], user_content="c", output_model=Demo
    )
    assert "thinking" not in calls[0]
    assert "output_config" not in calls[0]


def test_thinking_y_effort_globales_viajan_en_el_request(monkeypatch) -> None:
    _, calls = _install_fake_sdk(monkeypatch, [_ok(1)])
    cfg = LlmConfig(thinking="adaptive", effort="xhigh")
    AnthropicCaller(cfg).call(
        task="translation", system_blocks=["s"], user_content="c", output_model=Demo
    )
    assert calls[0]["thinking"] == {"type": "adaptive"}
    # effort va DENTRO de output_config, no al tope del request
    assert calls[0]["output_config"] == {"effort": "xhigh"}
    assert "effort" not in calls[0]


def test_por_tarea_le_gana_al_global(monkeypatch) -> None:
    """Con modelos mezclados, mandarle effort al que no lo soporta es un 400."""
    _, calls = _install_fake_sdk(monkeypatch, [_ok(1), _ok(2)])
    cfg = LlmConfig(
        thinking="disabled",
        effort="low",
        thinking_by_task={"translation": "adaptive"},
        effort_by_task={"translation": "xhigh"},
    )
    caller = AnthropicCaller(cfg)
    caller.call(task="translation", system_blocks=["s"], user_content="c",
                output_model=Demo)
    caller.call(task="matching", system_blocks=["s"], user_content="c",
                output_model=Demo)
    assert calls[0]["thinking"] == {"type": "adaptive"}
    assert calls[0]["output_config"] == {"effort": "xhigh"}
    assert calls[1]["thinking"] == {"type": "disabled"}
    assert calls[1]["output_config"] == {"effort": "low"}


def test_sobreviven_a_la_degradacion_a_tool_use(monkeypatch) -> None:
    """Foundry sin structured outputs conmuta a tool use: las opciones siguen."""
    mod, calls = _install_fake_sdk(monkeypatch, [])

    class _Messages:
        def parse(self, **kwargs):
            calls.append(kwargs)
            raise mod.APIError("structured_outputs not supported in your workspace")

        def create(self, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(
                stop_reason="end_turn",
                content=[SimpleNamespace(type="tool_use", input={"x": 3})],
            )

    mod.AnthropicFoundry = lambda **_kw: SimpleNamespace(messages=_Messages())
    cfg = LlmConfig(thinking="adaptive", effort="high", structured_mode="auto")
    result = AnthropicCaller(cfg).call(
        task="translation", system_blocks=["s"], user_content="c", output_model=Demo
    )
    assert result == Demo(x=3)
    assert calls[-1]["thinking"] == {"type": "adaptive"}
    assert calls[-1]["output_config"] == {"effort": "high"}
    assert calls[-1]["tool_choice"]["type"] == "tool"


def test_viajan_tambien_por_el_camino_de_streaming(monkeypatch) -> None:
    """max_tokens > 16000 conmuta a stream: las opciones no se pueden perder ahí."""
    streams: list[dict] = []
    _install_fake_sdk(monkeypatch, [_ok(5)], stream_calls=streams)
    cfg = LlmConfig(max_tokens=64000, thinking="adaptive", effort="max")
    AnthropicCaller(cfg).call(
        task="translation", system_blocks=["s"], user_content="c", output_model=Demo
    )
    assert streams[0]["thinking"] == {"type": "adaptive"}
    assert streams[0]["output_config"] == {"effort": "max"}


def test_anuncia_la_config_una_vez_por_tarea(monkeypatch, capsys) -> None:
    """Con qué modelo, tope y esfuerzo se está llamando: una vez por tarea, no
    por llamada (la fase 6 son cientos con la misma configuración)."""
    _install_fake_sdk(monkeypatch, [_ok(1), _ok(2), _ok(3)])
    cfg = LlmConfig(
        model="claude-haiku-4-5",
        models_by_task={"translation": "claude-sonnet-5"},
        max_tokens_by_task={"translation": 128000},
        thinking_by_task={"translation": "adaptive"},
        effort_by_task={"translation": "xhigh"},
    )
    caller = AnthropicCaller(cfg)
    caller.call(task="translation", system_blocks=["s"], user_content="c", output_model=Demo)
    caller.call(task="translation", system_blocks=["s"], user_content="c", output_model=Demo)
    caller.call(task="matching", system_blocks=["s"], user_content="c", output_model=Demo)

    err = capsys.readouterr().err
    assert err.count("LLM · translation:") == 1, "una sola vez, no por llamada"
    assert "claude-sonnet-5" in err and "128,000" in err
    assert "thinking adaptive" in err and "effort xhigh" in err
    # La tarea que quedó en el modelo chico declara que no manda esos parámetros.
    assert "LLM · matching: claude-haiku-4-5" in err
    assert "thinking — · effort —" in err


def test_el_anuncio_sale_de_lo_que_realmente_se_manda(monkeypatch, capsys) -> None:
    """Si el anuncio se calculara aparte, podría mentir sobre el request."""
    _, calls = _install_fake_sdk(monkeypatch, [_ok(1)])
    cfg = LlmConfig(thinking="adaptive", effort="max", max_tokens=4096)
    AnthropicCaller(cfg).call(
        task="verify", system_blocks=["s"], user_content="c", output_model=Demo
    )
    err = capsys.readouterr().err
    assert calls[0]["thinking"] == {"type": "adaptive"}
    assert calls[0]["output_config"] == {"effort": "max"}
    assert calls[0]["max_tokens"] == 4096
    assert "thinking adaptive · effort max" in err and "max_tokens 4,096" in err
