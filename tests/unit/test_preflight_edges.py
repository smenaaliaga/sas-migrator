"""Ramas de `doctor` que no tenían test: config ilegible y extras faltantes."""

from __future__ import annotations

from pathlib import Path

from sas_migrator.service import preflight


def test_config_yaml_invalido_es_fail_con_remedio(tmp_path: Path) -> None:
    """Un YAML que no parsea no puede degradar a defaults en silencio: el
    usuario cree haber configurado algo que no configuró."""
    (tmp_path / "project_config.yaml").write_text(
        "llm: [esto no cierra\n", encoding="utf-8"
    )
    checks = preflight.check_config(tmp_path)
    assert checks[0].status == preflight.FAIL
    assert "no se pudo leer" in checks[0].detail
    assert "init" in checks[0].hint


def test_config_con_clave_desconocida_tambien_es_fail(tmp_path: Path) -> None:
    """`max_worker` por `max_workers` se ignoraba en silencio antes del schema
    estricto; doctor lo tiene que mostrar como error de config, no tragarlo."""
    (tmp_path / "project_config.yaml").write_text(
        "llm:\n  max_worker: 4\n", encoding="utf-8"
    )
    checks = preflight.check_config(tmp_path)
    assert checks[0].status == preflight.FAIL


def test_un_extra_faltante_se_reporta_con_su_pip_install(monkeypatch) -> None:
    """Sin esto, el extra faltante se descubre al importar, en mitad de la
    fase que lo necesita."""
    real_find_spec = preflight.find_spec

    def sin_langgraph(name: str):
        if name.startswith("langgraph"):
            return None
        return real_find_spec(name)

    monkeypatch.setattr(preflight, "find_spec", sin_langgraph)
    checks = preflight.check_dependencies()
    faltantes = {c.name: c for c in checks}
    assert "langgraph" in faltantes
    assert faltantes["langgraph"].status == preflight.FAIL
    assert '[graph]' in faltantes["langgraph"].hint


def test_en_stub_el_extra_llm_no_bloquea(monkeypatch) -> None:
    """El modo stub existe justamente para correr sin proveedor."""
    monkeypatch.setattr(
        preflight, "find_spec", lambda name: None if name == "anthropic" else object()
    )
    checks = preflight.check_dependencies(stub=True)
    anthropic = next(c for c in checks if c.name == "anthropic")
    assert anthropic.status == preflight.WARN
