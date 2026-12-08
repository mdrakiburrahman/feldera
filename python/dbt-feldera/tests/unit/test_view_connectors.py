import json
from unittest.mock import patch

import agate
import pytest

from dbt.adapters.contracts.connection import AdapterResponse
from dbt.adapters.feldera.connections import FelderaConnectionManager
from dbt.adapters.feldera.impl import FelderaAdapter
from dbt.cli.main import dbtRunner


def test_default_view_connectors_dispatch_and_overrides(tmp_path, monkeypatch):
    (tmp_path / "models").mkdir()
    (tmp_path / "macros").mkdir()
    (tmp_path / "dbt_project.yml").write_text(
        "name: hook_test\nversion: '1.0'\nconfig-version: 2\nprofile: hook_test\n"
        "dispatch:\n  - macro_namespace: dbt\n    search_order: [hook_test, dbt]\n"
    )
    (tmp_path / "profiles.yml").write_text(
        "hook_test:\n  target: dev\n  outputs:\n    dev:\n"
        "      type: feldera\n      host: http://localhost:8080\n"
        "      database: feldera\n      schema: example\n      threads: 1\n"
    )
    override = (
        "{% macro feldera__default_view_connectors(model_name, schema) %}\n"
        "  {% if model_name != 'defaulted' %}\n"
        "    {{ exceptions.raise_compiler_error('unexpected hook call') }}\n"
        "  {% endif %}\n"
        "  {{ return([{'transport': {'name': schema ~ '_' ~ model_name}}]) }}\n"
        "{% endmacro %}\n"
    )
    (tmp_path / "models" / "defaulted.sql").write_text("select 1 as id")
    (tmp_path / "models" / "explicit.sql").write_text(
        "{{ config(connectors=[{'transport': {'name': 'explicit'}}]) }} select 1 as id"
    )
    (tmp_path / "models" / "disabled.sql").write_text("{{ config(connectors=[]) }} select 1 as id")
    (tmp_path / "models" / "source.sql").write_text("{{ config(materialized='table') }} id BIGINT")
    monkeypatch.chdir(tmp_path)
    view_sql = {}
    table_sql = {}

    def register_view(self, pipeline, name, sql):
        view_sql[name] = sql
        return ""

    def register_table(self, pipeline, name, sql):
        table_sql[name] = sql
        return ""

    with (
        patch.object(FelderaAdapter, "list_schemas", return_value=[]),
        patch.object(FelderaAdapter, "list_relations_without_caching", return_value=[]),
        patch.object(FelderaAdapter, "create_schema"),
        patch.object(FelderaAdapter, "register_view", register_view),
        patch.object(FelderaAdapter, "register_table", register_table),
        patch.object(FelderaAdapter, "finalize_seeds", lambda *args: ""),
        patch.object(
            FelderaConnectionManager,
            "execute",
            return_value=(AdapterResponse(_message="OK"), agate.Table([], [])),
        ),
    ):
        result = dbtRunner().invoke(["run", "--profiles-dir", str(tmp_path), "--no-partial-parse"])
        assert result.success, str(result.exception)
        assert "connectors" not in view_sql["defaulted"]

        (tmp_path / "macros" / "connectors.sql").write_text(override)
        view_sql.clear()
        result = dbtRunner().invoke(["run", "--profiles-dir", str(tmp_path), "--no-partial-parse"])
        assert result.success, str(result.exception)
        assert "example_defaulted" in view_sql["defaulted"]
        assert "explicit" in view_sql["explicit"] and "example_explicit" not in view_sql["explicit"]
        assert "connectors" not in view_sql["disabled"]
        assert "connectors" not in table_sql["source"]


@pytest.mark.parametrize(
    ("connector_options", "expected_start_after"),
    [
        pytest.param({}, ["dbt_seed"], id="default"),
        pytest.param({"paused": False}, ["dbt_seed"], id="unpaused"),
        pytest.param({"start_after": ["reference_data"]}, ["reference_data", "dbt_seed"], id="dependencies"),
        pytest.param({"paused": True}, None, id="paused"),
        pytest.param({"paused": True, "start_after": ["reference_data"]}, ["reference_data"], id="paused-dependencies"),
        pytest.param(
            {"paused": True, "start_after": "reference_data"}, "reference_data", id="paused-string-dependency"
        ),
    ],
)
def test_delta_inputs_wait_for_seed_files_only_when_seed_nodes_exist(
    tmp_path, monkeypatch, connector_options, expected_start_after
):
    (tmp_path / "models").mkdir()
    (tmp_path / "seeds").mkdir()
    (tmp_path / "dbt_project.yml").write_text(
        "name: barrier_test\nversion: '1.0'\nconfig-version: 2\nprofile: barrier_test\n"
    )
    (tmp_path / "profiles.yml").write_text(
        "barrier_test:\n  target: dev\n  outputs:\n    dev:\n"
        "      type: feldera\n      host: http://localhost:8080\n"
        "      database: feldera\n      schema: example\n      threads: 1\n"
        "      seed_input_mode: file\n      seed_input_writer_root: /tmp/seed-files\n"
        "      seed_input_runtime_root: /feldera-seeds\n"
    )
    connector = {"transport": {"name": "delta_table_input"}, **connector_options}
    (tmp_path / "models" / "source.sql").write_text(
        f"{{{{ config(materialized='table', connectors=[{connector!r}]) }}}} id BIGINT"
    )
    seed = tmp_path / "seeds" / "seed.csv"
    seed.write_text("id\n1\n")
    monkeypatch.chdir(tmp_path)
    table_sql = {}

    def register_table(self, pipeline, name, sql):
        table_sql[name] = sql
        return ""

    with (
        patch.object(FelderaAdapter, "list_schemas", return_value=[]),
        patch.object(FelderaAdapter, "list_relations_without_caching", return_value=[]),
        patch.object(FelderaAdapter, "create_schema"),
        patch.object(FelderaAdapter, "register_table", register_table),
        patch.object(FelderaAdapter, "register_view", return_value=""),
        patch.object(FelderaAdapter, "finalize_seeds", lambda *args: ""),
        patch(
            "dbt.adapters.feldera.connections.FelderaConnectionManager.execute",
            return_value=(AdapterResponse(_message="OK"), agate.Table([], [])),
        ),
    ):
        result = dbtRunner().invoke(["run", "--profiles-dir", str(tmp_path), "--no-partial-parse"])
        assert result.success, str(result.exception)
        expected_connector = dict(connector)
        if expected_start_after is not None:
            expected_connector["start_after"] = expected_start_after
        assert json.loads(table_sql["source"].split("'connectors' = '", 1)[1].split("'", 1)[0]) == [expected_connector]

        seed.unlink()
        table_sql.clear()
        result = dbtRunner().invoke(["run", "--profiles-dir", str(tmp_path), "--no-partial-parse"])
        assert result.success, str(result.exception)
        assert json.loads(table_sql["source"].split("'connectors' = '", 1)[1].split("'", 1)[0]) == [connector]
