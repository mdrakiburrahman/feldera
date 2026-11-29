from unittest.mock import patch

import agate

from dbt.adapters.contracts.connection import AdapterResponse
from dbt.adapters.feldera import impl
from dbt.adapters.feldera.connections import FelderaConnectionManager
from dbt.adapters.feldera.impl import FelderaAdapter
from dbt.cli.main import dbtRunner


def test_lateness_and_append_only_config_compile(tmp_path, monkeypatch):
    (tmp_path / "models").mkdir()
    (tmp_path / "dbt_project.yml").write_text(
        "name: lateness_test\nversion: '1.0'\nconfig-version: 2\nprofile: lateness_test\n"
    )
    (tmp_path / "profiles.yml").write_text(
        "lateness_test:\n  target: dev\n  outputs:\n    dev:\n"
        "      type: feldera\n      host: http://localhost:8080\n"
        "      database: feldera\n      schema: example\n      threads: 1\n"
    )
    (tmp_path / "models" / "events.sql").write_text(
        "{{ config(materialized='table', append_only=true, lateness={'event_ts': 'INTERVAL 2 DAYS'}) }}\n"
        "id BIGINT,\nattrs MAP<VARCHAR, INT>,\n-- event time\nevent_ts TIMESTAMP NOT NULL -- trailing\n"
    )
    (tmp_path / "models" / "daily.sql").write_text(
        "{{ config(materialized='view', stored=true, connectors=[], lateness={'day': 'INTERVAL 1 DAY'}) }}\n"
        "select cast(event_ts as date) as day, count(*) as n from {{ ref('events') }} group by 1\n-- end"
    )
    monkeypatch.chdir(tmp_path)
    impl._pipeline_state.reset()

    with (
        patch.object(FelderaAdapter, "list_schemas", return_value=[]),
        patch.object(FelderaAdapter, "list_relations_without_caching", return_value=[]),
        patch.object(FelderaAdapter, "create_schema"),
        patch.object(FelderaAdapter, "finalize_seeds", lambda *args: ""),
        patch.object(
            FelderaConnectionManager,
            "execute",
            return_value=(AdapterResponse(_message="OK"), agate.Table([], [])),
        ),
    ):
        result = dbtRunner().invoke(["run", "--profiles-dir", str(tmp_path), "--no-partial-parse"])
    assert result.success, str(result.exception)

    program = impl._pipeline_state.assemble_program("example")
    impl._pipeline_state.reset()
    assert "event_ts TIMESTAMP NOT NULL LATENESS INTERVAL 2 DAYS -- trailing" in program
    assert "WITH ('append_only' = 'true')" in program
    assert program.index('CREATE TABLE "events"') < program.index('CREATE MATERIALIZED VIEW "daily"')
    assert program.rstrip().endswith('-- end\n        ;\n        LATENESS "daily".day INTERVAL 1 DAY;')
