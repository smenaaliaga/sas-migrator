"""Tests de la configuración de proyecto y de los fixes del port v1→v2:
sin defaults de cliente, reset con workspace explícito, analyze parametrizable.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import sas_migrator.core.analysis.analyze as ga
import sas_migrator.core.audit as audit_mod
from sas_migrator.core.config import AuditConfig, ProjectConfig, load_project_config
from sas_migrator.core.db.engine import connection_string, resolve_server
from sas_migrator.core.utils.workspace_reset import apply_reset, plan_reset

# ── project_config ───────────────────────────────────────────────────────────

def test_config_defaults_are_neutral() -> None:
    cfg = ProjectConfig()
    assert cfg.db.default_server == ""
    assert cfg.db.trust_server_certificate is False
    assert cfg.audit.env_secret_markers == ["os.environ", "dotenv"]
    assert cfg.audit.runtime_df_checks == []


def test_config_missing_file_yields_defaults(tmp_path: Path) -> None:
    assert load_project_config(tmp_path).db.default_server == ""


def test_los_techos_del_llm_se_configuran_por_proyecto() -> None:
    """Eran constantes del fuente: el mensaje de needs_human decía «subí
    MAX_CODE_CHARS» y no había ninguna clave que subir sin editar el código."""
    cfg = ProjectConfig()
    assert cfg.translation.max_code_chars == 40_000
    assert cfg.translation.max_retries == 2
    assert cfg.translation.max_deps_in_context == 12
    assert cfg.llm.analysis_excerpt_chars == 40_000
    assert cfg.llm.analysis_total_chars == 500_000
    assert cfg.llm.stream_threshold_tokens == 16_000


def test_config_loads_from_workspace(tmp_path: Path) -> None:
    (tmp_path / "project_config.yaml").write_text(
        "db:\n  default_server: srv.example.local\n  trust_server_certificate: true\n"
        "audit:\n  runtime_df_checks: [df_resumen]\n",
        encoding="utf-8",
    )
    cfg = load_project_config(tmp_path)
    assert cfg.db.default_server == "srv.example.local"
    assert cfg.db.trust_server_certificate is True
    assert cfg.audit.runtime_df_checks == ["df_resumen"]


def test_config_cell_logging_default_off_y_configurable(tmp_path: Path) -> None:
    assert load_project_config(tmp_path).translation.cell_logging is False
    (tmp_path / "project_config.yaml").write_text(
        "translation:\n  cell_logging: true\n", encoding="utf-8"
    )
    assert load_project_config(tmp_path).translation.cell_logging is True


# ── thinking / effort ────────────────────────────────────────────────────────

def test_thinking_y_effort_no_opinan_por_default() -> None:
    """Ausentes, no se manda el parámetro y rige el default del modelo."""
    cfg = ProjectConfig()
    assert cfg.llm.thinking is None and cfg.llm.effort is None
    assert cfg.llm.thinking_by_task == {} and cfg.llm.effort_by_task == {}


def test_thinking_y_effort_se_leen_del_workspace(tmp_path: Path) -> None:
    (tmp_path / "project_config.yaml").write_text(
        "llm:\n"
        "  thinking: adaptive\n"
        "  effort: high\n"
        "  thinking_by_task:\n    matching: disabled\n"
        "  effort_by_task:\n    translation: xhigh\n",
        encoding="utf-8",
    )
    cfg = load_project_config(tmp_path)
    assert cfg.llm.thinking == "adaptive"
    assert cfg.llm.effort == "high"
    assert cfg.llm.thinking_by_task == {"matching": "disabled"}
    assert cfg.llm.effort_by_task == {"translation": "xhigh"}


def test_thinking_off_de_yaml_no_es_un_error(tmp_path: Path) -> None:
    """YAML 1.1 parsea `off` como False; escribirlo así es lo natural."""
    (tmp_path / "project_config.yaml").write_text(
        "llm:\n  thinking: off\n", encoding="utf-8"
    )
    assert load_project_config(tmp_path).llm.thinking == "disabled"


def test_un_effort_invalido_falla_al_cargar_no_al_gastar_tokens(tmp_path: Path) -> None:
    (tmp_path / "project_config.yaml").write_text(
        "llm:\n  effort_by_task:\n    translation: altisimo\n", encoding="utf-8"
    )
    with pytest.raises(Exception, match="altisimo"):
        load_project_config(tmp_path)


def test_un_thinking_invalido_por_tarea_tambien_falla_al_cargar(tmp_path: Path) -> None:
    (tmp_path / "project_config.yaml").write_text(
        "llm:\n  thinking_by_task:\n    verify: mucho\n", encoding="utf-8"
    )
    with pytest.raises(Exception, match="mucho"):
        load_project_config(tmp_path)


# ── engine / resolución de servidor ──────────────────────────────────────────

def test_resolve_server_prefers_connection_value() -> None:
    cfg = ProjectConfig.model_validate({"db": {"default_server": "fallback.local"}})
    assert resolve_server({"server": "explicit.local"}, cfg) == "explicit.local"


def test_resolve_server_falls_back_to_config() -> None:
    cfg = ProjectConfig.model_validate({"db": {"default_server": "fallback.local"}})
    assert resolve_server({"alias": "X"}, cfg) == "fallback.local"


def test_resolve_server_without_any_source_raises() -> None:
    with pytest.raises(ValueError, match="sin 'server'"):
        resolve_server({"alias": "X"}, ProjectConfig())


def test_connection_string_does_not_trust_certificate_by_default() -> None:
    cs = connection_string({"server": "s.local", "database": "DB1"})
    assert "TrustServerCertificate=no" in cs
    assert "SERVER=s.local,1433" in cs
    # work_conn intercala lecturas pandas con statements #tmp en la misma
    # conexión: sin MARS, SQL Server corta con "Connection is busy".
    assert "MARS_Connection=Yes" in cs


def test_connection_string_trusts_certificate_only_on_optin() -> None:
    cfg = ProjectConfig.model_validate({"db": {"trust_server_certificate": True}})
    assert "TrustServerCertificate=yes" in connection_string({"server": "s"}, cfg)


# ── heurísticas de auditoría neutras ─────────────────────────────────────────

def test_audit_default_heuristics_have_no_client_markers() -> None:
    joined = json.dumps(audit_mod.DEFAULT_HEURISTICS)
    for marker in ("si3", "bcentral", "sieterestws", "df_bd_ctsi", "bcch"):
        assert marker not in joined


def test_audit_no_longer_takes_domain_or_table_markers() -> None:
    """Endpoints y tablas se infieren del SAS: declararlos dejó de ser posible."""
    for key in ("domain_markers", "sql_engine_markers", "sql_from_markers"):
        assert key not in audit_mod.DEFAULT_HEURISTICS
        assert key not in AuditConfig.model_fields


def test_audit_heuristics_load_from_project_config(tmp_path: Path) -> None:
    (tmp_path / "project_config.yaml").write_text(
        "audit:\n  runtime_df_checks: [df_pib]\n", encoding="utf-8"
    )
    state = tmp_path / "state"
    state.mkdir()
    heur = audit_mod.load_heuristics(state)
    assert heur["runtime_df_checks"] == ["df_pib"]


def test_audit_heuristics_state_yaml_overrides_project_config(tmp_path: Path) -> None:
    (tmp_path / "project_config.yaml").write_text(
        "audit:\n  runtime_df_checks: [df_pib]\n", encoding="utf-8"
    )
    state = tmp_path / "state"
    state.mkdir()
    (state / "audit_heuristics.yaml").write_text(
        "runtime_df_checks: [df_cnt]\n", encoding="utf-8"
    )
    assert audit_mod.load_heuristics(state)["runtime_df_checks"] == ["df_cnt"]


# ── reset con workspace explícito ────────────────────────────────────────────
# Una sola implementación de reset: la de utils/workspace_reset (la que usa el
# CLI). core/reset.py tenía una segunda copia que solo usaban estos tests, sin
# la defensa de "esto es un workspace de verdad".

def test_reset_cleans_given_workspace(tmp_path: Path) -> None:
    (tmp_path / "input" / "egp").mkdir(parents=True)
    state = tmp_path / "state"
    (state / "nodes").mkdir(parents=True)
    (state / "migration_state.json").write_text("{}", encoding="utf-8")
    out = tmp_path / "output"
    out.mkdir()
    (out / "NB-01_x.ipynb").write_text("{}", encoding="utf-8")

    plan = plan_reset(tmp_path)
    vaciados = apply_reset(plan)

    assert "state" in vaciados and "output" in vaciados
    assert state.is_dir() and not any(state.iterdir())
    assert out.is_dir() and not (out / "NB-01_x.ipynb").exists()


def test_reset_fuera_de_un_workspace_rebota(tmp_path: Path) -> None:
    """La única defensa real contra correr el reset parado en la carpeta
    equivocada: sin input/egp/ esto no es un workspace."""
    with pytest.raises(ValueError):
        plan_reset(tmp_path)


# ── analyze con state_dir explícito ──────────────────────────────────────────

def test_analyze_main_writes_to_given_state_dir(tmp_path: Path) -> None:
    state = tmp_path / "mi_estado"
    (state / "nodes").mkdir(parents=True)
    (state / "flow_graph.json").write_text(
        json.dumps({"nodes": [], "edges": []}), encoding="utf-8"
    )

    ga.main(state)

    assert (state / "code_smells.json").exists()
    assert (state / "analysis_evidence.json").exists()
    assert (state / "lineage.json").exists()
