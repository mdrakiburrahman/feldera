import hashlib
import json
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import agate
import pyarrow as pa
import requests
from feldera.rest.errors import FelderaAPIError, FelderaTimeoutError
from feldera.rest.feldera_client import FelderaClient

from dbt.adapters.feldera.connections import FelderaConnectionManager
from dbt.adapters.feldera.credentials import FelderaCredentials
from dbt.adapters.feldera.impl import FelderaAdapter
from dbt.adapters.feldera.pipeline_manager import PipelineStateManager


class TestSafeSeedReuse(unittest.TestCase):
    def test_row_multiset_preserves_duplicates_and_quotes_table_names(self):
        batch = pa.record_batch([pa.array(["a", "a", None])], names=["CODE"])
        pipeline = Mock()
        pipeline.query_arrow.return_value = iter([batch])
        expected = [{"code": "a"}, {"code": None}, {"code": "a"}]
        self.assertTrue(FelderaAdapter._seed_rows_present(pipeline, 'seed"name', expected))
        pipeline.query_arrow.assert_called_once_with('SELECT * FROM "seed""name"')

        pipeline.query_arrow.return_value = iter([batch])
        with self.assertRaisesRegex(RuntimeError, "cold rebuild"):
            FelderaAdapter._seed_rows_present(pipeline, "seed", expected[:-1])

    def test_timestamp_zero_precision_beyond_microseconds_is_accepted(self):
        batch = pa.record_batch(
            [pa.array([datetime(2013, 9, 8)], type=pa.timestamp("us"))],
            names=["created_at"],
        )
        pipeline = Mock()
        pipeline.query_arrow.return_value = iter([batch])
        expected = [{"created_at": "2013-09-08 00:00:00.0000000"}]
        self.assertTrue(FelderaAdapter._seed_rows_present(pipeline, "seed", expected))

    def test_timestamp_normalization_preserves_timezone_offset(self):
        batch = pa.record_batch(
            [pa.array([datetime(2013, 9, 7, 22, tzinfo=timezone.utc)], type=pa.timestamp("us", tz="UTC"))],
            names=["created_at"],
        )
        pipeline = Mock()
        pipeline.query_arrow.return_value = iter([batch])
        expected = [{"created_at": "2013-09-08 00:00:00.0000000+02:00"}]
        self.assertTrue(FelderaAdapter._seed_rows_present(pipeline, "seed", expected))

    def test_nonzero_excess_timestamp_precision_is_rejected(self):
        batch = pa.record_batch(
            [pa.array([datetime(2013, 9, 8)], type=pa.timestamp("us"))],
            names=["created_at"],
        )
        pipeline = Mock()
        pipeline.query_arrow.return_value = iter([batch])
        expected = [{"created_at": "2013-09-08 00:00:00.0000001"}]
        with self.assertRaisesRegex(ValueError, "exceeds us precision"):
            FelderaAdapter._seed_rows_present(pipeline, "seed", expected)

    def test_timestamp_like_string_values_are_not_normalized(self):
        value = "2013-09-08 00:00:00.0000000"
        batch = pa.record_batch([pa.array([value])], names=["value"])
        pipeline = Mock()
        pipeline.query_arrow.return_value = iter([batch])
        self.assertTrue(FelderaAdapter._seed_rows_present(pipeline, "seed", [{"value": value}]))

    def test_empty_existing_storage_requests_seed_submission(self):
        batch = pa.record_batch([pa.array([], type=pa.int64())], names=["id"])
        pipeline = Mock()
        pipeline.query_arrow.return_value = iter([batch])
        self.assertFalse(FelderaAdapter._seed_rows_present(pipeline, "seed", [{"id": 1}]))

    def test_finalizer_reuses_matching_rows_and_reingests_empty_storage(self):
        populated = pa.record_batch([pa.array([1], type=pa.int64())], names=["id"])
        for stored_values, should_push in (([], True), ([1], False)):
            with self.subTest(stored_values=stored_values):
                stored = pa.record_batch([pa.array(stored_values, type=pa.int64())], names=["id"])
                pipeline = Mock()
                reads = [iter([stored])] * (2 if should_push else 1)
                pipeline.query_arrow.side_effect = [*reads, iter([populated])]
                client = Mock()
                adapter = Mock()
                adapter._get_client.return_value = client
                adapter._get_credentials.return_value = SimpleNamespace(
                    compilation_profile="dev", spark_compat=False, workers=1, timeout=30, progress_timeout=30,
                    runtime_config={}
                )
                adapter._read_udfs.return_value = ("", "", "")
                adapter._convert_agate_rows.return_value = [{"id": 1}]
                adapter._seed_rows_present.side_effect = FelderaAdapter._seed_rows_present
                adapter._verify_seed_rows.side_effect = FelderaAdapter._verify_seed_rows

                with (
                    patch("dbt.adapters.feldera.impl.Pipeline.get", return_value=pipeline),
                    patch(
                        "dbt.adapters.feldera.impl._pipeline_state.get_pending_seed_pipelines",
                        return_value=["pipe"],
                    ),
                    patch(
                        "dbt.adapters.feldera.impl._pipeline_state.pop_pending_seeds",
                        return_value=[("seed", None, {})],
                    ),
                    patch("dbt.adapters.feldera.impl._pipeline_state.deploy", return_value=pipeline) as deploy,
                    patch("dbt.adapters.feldera.impl._pipeline_state.get_pipelines_with_views", return_value=[]),
                ):
                    FelderaAdapter.finalize_seeds(adapter, safe_seed_reuse=True)

                self.assertFalse(deploy.call_args.kwargs["replace"])
                self.assertTrue(deploy.call_args.kwargs["require_existing"])
                self.assertEqual(adapter.push_seed_data.call_count, int(should_push))
                if should_push:
                    adapter.push_seed_data.assert_called_once_with("pipe", "seed", [{"id": 1}])
                adapter._verify_seed_rows.assert_called_once_with(pipeline, "seed", [{"id": 1}])
                self.assertEqual(adapter._wait_for_pending_ingress.call_count, int(should_push))

    def test_ambiguous_seed_push_failure_is_reconciled_before_any_retry(self):
        from feldera.rest.errors import FelderaAPIError

        def stats(total):
            return {
                "global_metrics": {"incarnation_uuid": "instance"},
                "inputs": [{
                    "endpoint_name": "Seed.api-ingress-0",
                    "metrics": {"total_records": total, "buffered_records": 0},
                }],
            }

        response = Mock(status_code=503, headers={}, text='{"error_code": "PipelineInteractionUnreachable"}')
        rows = [{"id": 1}, {"id": 2}]
        for delivered, pushes, error in ((2, 1, None), (0, 2, None), (1, 1, RuntimeError)):
            with self.subTest(delivered=delivered):
                pipeline = Mock()
                pipeline.name = "pipe"
                pipeline.client.get_pipeline.return_value = SimpleNamespace(
                    program_status="Success", deployment_status="Running", deployment_error=None
                )
                pipeline.input_json.side_effect = [FelderaAPIError("timeout (30s)", response), "token"]
                pipeline.client.get_pipeline_stats.side_effect = [stats(5)] + [stats(5 + delivered)] * 4
                pipeline.client.completion_status.return_value = {"status": "complete"}
                pipeline.client.generate_completion_token.return_value = "recovered"
                adapter = Mock()
                adapter._get_credentials.return_value = SimpleNamespace(progress_timeout=60)
                adapter._is_ambiguous_ingress_failure.side_effect = FelderaAdapter._is_ambiguous_ingress_failure
                now = [0.0]
                with (
                    patch("dbt.adapters.feldera.impl._pipeline_state.get_pipeline", return_value=pipeline),
                    patch("dbt.adapters.feldera.impl._SEED_SETTLE_S", 0),
                    patch("dbt.adapters.feldera.impl.time.monotonic", side_effect=lambda: now[0]),
                    patch(
                        "dbt.adapters.feldera.impl.time.sleep",
                        side_effect=lambda seconds: now.__setitem__(0, now[0] + seconds),
                    ),
                ):
                    if error:
                        with self.assertRaisesRegex(error, "partially ingested"):
                            FelderaAdapter.push_seed_data(adapter, "pipe", "seed", rows)
                    else:
                        FelderaAdapter.push_seed_data(adapter, "pipe", "seed", rows)
                self.assertEqual(pipeline.input_json.call_count, pushes)
                pipeline.wait_for_token.assert_not_called()
                if delivered == 2:
                    pipeline.client.generate_completion_token.assert_called_with("pipe", "seed", "api-ingress-0")

    def test_seed_retries_continue_past_four_failures_only_with_progress(self):
        from feldera.rest.errors import FelderaAPIError

        for advancing in (False, True):
            with self.subTest(advancing=advancing):
                pipeline = Mock()
                pipeline.name = "pipe"
                pipeline.client.get_pipeline.return_value = SimpleNamespace(
                    program_status="Success", deployment_status="Running", deployment_error=None
                )
                pipeline.client.get_pipeline_stats.side_effect = lambda *_: {
                    "global_metrics": {"incarnation_uuid": "instance", "transaction_id": now[0] if advancing else 1},
                    "inputs": [],
                }
                response = Mock(status_code=503, headers={}, text="unreachable")
                pipeline.input_json.side_effect = [FelderaAPIError("timeout", response)] * 6 + ["token"]
                pipeline.client.completion_status.return_value = {"status": "complete"}
                adapter = Mock()
                adapter._get_credentials.return_value = SimpleNamespace(progress_timeout=10)
                adapter._is_ambiguous_ingress_failure.side_effect = FelderaAdapter._is_ambiguous_ingress_failure
                now = [0.0]
                with (
                    patch("dbt.adapters.feldera.impl._pipeline_state.get_pipeline", return_value=pipeline),
                    patch("dbt.adapters.feldera.impl._SEED_SETTLE_S", 0),
                    patch("dbt.adapters.feldera.impl.time.monotonic", side_effect=lambda: now[0]),
                    patch(
                        "dbt.adapters.feldera.impl.time.sleep",
                        side_effect=lambda seconds: now.__setitem__(0, now[0] + seconds),
                    ),
                ):
                    if advancing:
                        FelderaAdapter.push_seed_data(adapter, "pipe", "seed", [{"id": 1}])
                        self.assertEqual(pipeline.input_json.call_count, 7)
                    else:
                        with self.assertRaises(TimeoutError):
                            FelderaAdapter.push_seed_data(adapter, "pipe", "seed", [{"id": 1}])
                        self.assertEqual(pipeline.input_json.call_count, 1)

    def test_seed_completion_timeout_does_not_resubmit_rows(self):
        from feldera.rest.errors import FelderaAPIError

        pipeline = Mock()
        pipeline.name = "pipe"
        pipeline.client.get_pipeline.return_value = SimpleNamespace(
            program_status="Success", deployment_status="Running", deployment_error=None
        )
        pipeline.client.get_pipeline_stats.return_value = {
            "global_metrics": {"incarnation_uuid": "instance"}, "inputs": [],
        }
        response = Mock(status_code=503, headers={}, text="unreachable")
        pipeline.input_json.return_value = "token"
        pipeline.client.completion_status.side_effect = [
            FelderaAPIError("timeout", response), {"status": "complete"},
        ]
        adapter = Mock()
        adapter._get_credentials.return_value = SimpleNamespace(progress_timeout=60)
        now = [0.0]
        with (
            patch("dbt.adapters.feldera.impl._pipeline_state.get_pipeline", return_value=pipeline),
            patch("dbt.adapters.feldera.impl.time.monotonic", side_effect=lambda: now[0]),
            patch(
                "dbt.adapters.feldera.impl.time.sleep",
                side_effect=lambda seconds: now.__setitem__(0, now[0] + seconds),
            ),
        ):
            FelderaAdapter.push_seed_data(adapter, "pipe", "seed", [{"id": 1}])
        pipeline.input_json.assert_called_once_with("seed", [{"id": 1}], wait=False)
        self.assertEqual(pipeline.client.completion_status.call_count, 2)

    def test_seed_file_connector_preserves_bytes_and_uses_content_addressed_paths(self):
        with TemporaryDirectory() as temp_dir:
            project_root = Path(temp_dir)
            seed_path = project_root / "seeds" / "seed.csv"
            seed_path.parent.mkdir()
            original = bytes.fromhex("efbbbf") + b"id,name\r\n1,alpha\r\n"
            seed_path.write_bytes(original)
            writer_root = project_root / "target" / "seed-files"
            adapter = Mock()
            adapter.config = SimpleNamespace(project_root=str(project_root))
            adapter._get_credentials.return_value = SimpleNamespace(
                seed_input_mode="file",
                seed_input_writer_root="target/seed-files",
                seed_input_runtime_root="/feldera-seeds",
            )

            connector = FelderaAdapter.seed_file_input_connector(adapter, "pipe", "seed", "seeds/seed.csv")
            copied_path = next(writer_root.glob("*.csv"))
            self.assertEqual(copied_path.name, f"{hashlib.sha256(original).hexdigest()}.csv")
            self.assertEqual(copied_path.read_bytes(), original)
            unchanged = FelderaAdapter.seed_file_input_connector(adapter, "pipe", "seed", "seeds/seed.csv")
            self.assertEqual(unchanged["transport"]["config"]["path"], connector["transport"]["config"]["path"])
            self.assertEqual(connector["transport"]["name"], "file_input")
            self.assertEqual(connector["transport"]["config"], {
                "path": f"/feldera-seeds/{copied_path.name}",
                "follow": False,
            })
            self.assertEqual(connector["format"], {"name": "csv", "config": {"headers": True}})
            self.assertEqual(connector["labels"], ["dbt_seed"])
            self.assertFalse(connector["distributed"])

            seed_path.write_bytes(b"id,name\r\n2,beta\r\n")
            changed = FelderaAdapter.seed_file_input_connector(adapter, "pipe", "seed", "seeds/seed.csv")
            self.assertNotEqual(changed["transport"]["config"]["path"], connector["transport"]["config"]["path"])
            self.assertEqual(copied_path.read_bytes(), original)

    def test_seed_file_connector_resolves_package_seeds_from_package_root(self):
        with TemporaryDirectory() as temp_dir:
            project_root = Path(temp_dir) / "project"
            package_source = Path(temp_dir) / "common"
            (package_source / "seeds").mkdir(parents=True)
            original = b"id\n1\n"
            shared = Path(temp_dir) / "shared" / "roster.csv"
            shared.parent.mkdir()
            shared.write_bytes(original)
            (package_source / "seeds" / "roster.csv").symlink_to(shared)
            (project_root / "dbt_packages").mkdir(parents=True)
            (project_root / "dbt_packages" / "common").symlink_to(package_source)
            adapter = Mock()
            package = SimpleNamespace(project_root=str(project_root / "dbt_packages" / "common"))
            adapter.config = SimpleNamespace(
                project_root=str(project_root),
                project_name="project",
                load_dependencies=lambda: {"common": package},
            )
            adapter._get_credentials.return_value = SimpleNamespace(
                seed_input_mode="file",
                seed_input_writer_root="target/seed-files",
                seed_input_runtime_root="/feldera-seeds",
            )

            connector = FelderaAdapter.seed_file_input_connector(
                adapter, "pipe", "roster", "seeds/roster.csv", "common"
            )
            filename = f"{hashlib.sha256(original).hexdigest()}.csv"
            self.assertEqual(connector["transport"]["config"]["path"], f"/feldera-seeds/{filename}")
            self.assertEqual((project_root / "target" / "seed-files" / filename).read_bytes(), original)
            with self.assertRaises(ValueError):
                FelderaAdapter.seed_file_input_connector(adapter, "pipe", "roster", "../project/x.csv", "common")

    def test_file_seed_finalizer_does_not_push_http_rows(self):
        adapter = Mock()
        adapter._get_client.return_value = Mock()
        adapter._get_credentials.return_value = SimpleNamespace(
            compilation_profile="dev",
            spark_compat=False,
            workers=1,
            timeout=30,
            progress_timeout=30,
            runtime_config={},
            pipeline_start_mode="accepted",
        )
        adapter._read_udfs.return_value = ("", "", "")
        adapter._convert_agate_rows.return_value = [{"id": 1}]
        adapter.seed_input_mode.return_value = "file"
        with (
            patch("dbt.adapters.feldera.impl._pipeline_state.get_pending_seed_pipelines", return_value=["pipe"]),
            patch("dbt.adapters.feldera.impl._pipeline_state.pop_pending_seeds", return_value=[("seed", None, {})]),
            patch("dbt.adapters.feldera.impl._pipeline_state.deploy", return_value=Mock()) as deploy,
            patch("dbt.adapters.feldera.impl._pipeline_state.get_pipelines_with_views", return_value=[]),
        ):
            FelderaAdapter.finalize_seeds(adapter)
        self.assertEqual(deploy.call_args.kwargs["start_mode"], "accepted")
        adapter.push_seed_data.assert_not_called()

    def test_safe_finalize_macro_refuses_failed_nodes(self):
        from jinja2 import Environment

        macro_path = Path(__file__).parents[2] / "dbt/include/feldera/macros/materializations/seed.sql"
        source = macro_path.read_text(encoding="utf-8")
        adapter = Mock()

        def raise_compiler_error(message):
            raise RuntimeError(message)

        env = Environment(extensions=["jinja2.ext.do"])
        env.globals.update(
            results=[
                SimpleNamespace(node=SimpleNamespace(resource_type="seed"), status="error"),
                SimpleNamespace(node=SimpleNamespace(resource_type="model"), status="success"),
            ],
            adapter=adapter,
            var=lambda name, default=None: name == "feldera_safe_seed_reuse" or default,
            exceptions=SimpleNamespace(raise_compiler_error=raise_compiler_error),
        )
        macro = env.from_string(source).make_module().feldera_finalize_run
        with self.assertRaisesRegex(RuntimeError, "failed or skipped node"):
            macro()
        adapter.finalize_seeds.assert_not_called()

    def test_seed_macro_attaches_finite_file_connector(self):
        from jinja2 import Environment

        macro_path = Path(__file__).parents[2] / "dbt/include/feldera/macros/materializations/seed.sql"
        adapter = Mock()
        adapter.convert_type.return_value = "BIGINT"
        adapter.quote_seed_column.side_effect = lambda name, _: f'"{name}"'
        adapter.register_table.return_value = ""
        connector = {
            "transport": {"name": "file_input", "config": {"path": "/feldera-seeds/a.csv", "follow": False}},
            "format": {"name": "csv", "config": {"headers": True}},
            "labels": ["dbt_seed"],
            "distributed": False,
        }
        adapter.seed_file_input_connector.return_value = connector
        model = {
            "schema": "pipe",
            "name": "seed",
            "original_file_path": "seeds/seed.csv",
            "package_name": "pkg",
            "config": {},
        }
        table = SimpleNamespace(column_names=["id"])
        env = Environment(extensions=["jinja2.ext.do"])
        env.globals.update(
            adapter=adapter,
            var=lambda name, default=None: default,
            **{"return": lambda _: ""},
        )
        macro = env.from_string(macro_path.read_text(encoding="utf-8")).make_module().feldera__create_csv_table
        macro(model, table)
        sql = adapter.register_table.call_args.args[2]
        self.assertIn("/feldera-seeds/a.csv", sql)
        self.assertIn("dbt_seed", sql)
        adapter.seed_file_input_connector.assert_called_once_with("pipe", "seed", "seeds/seed.csv", "pkg")

    def test_seed_macro_materializes_only_when_safe_reuse_is_enabled(self):
        from jinja2 import Environment

        macro_path = Path(__file__).parents[2] / "dbt/include/feldera/macros/materializations/seed.sql"
        source = macro_path.read_text(encoding="utf-8")
        for enabled in (False, True):
            adapter = Mock()
            adapter.convert_type.return_value = "BIGINT"
            adapter.quote_seed_column.side_effect = lambda name, _: f'"{name}"'
            adapter.register_table.return_value = ""
            adapter.stash_seed.return_value = ""
            adapter.seed_file_input_connector.return_value = None
            model = {
                "schema": "pipe",
                "name": "seed",
                "config": {"column_types": {}, "quote_columns": None},
            }
            table = SimpleNamespace(column_names=["id"])
            env = Environment(extensions=["jinja2.ext.do"])
            env.globals.update(
                adapter=adapter,
                var=lambda name, default=None: enabled if name == "feldera_safe_seed_reuse" else default,
                **{"return": lambda _: ""},
            )
            macro = env.from_string(source).make_module().feldera__create_csv_table
            macro(model, table)
            sql = adapter.register_table.call_args.args[2]
            self.assertEqual("WITH ('materialized' = 'true')" in sql, enabled)
            self.assertEqual(adapter.stash_seed.call_count, int(enabled))


class TestCreateOnlyFinalization(unittest.TestCase):
    @contextmanager
    def finalization(self, create_only, outcome=409, seeded=True, stash=False):
        from jinja2 import Environment

        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "seeds").mkdir()
            (root / "seeds" / "seed.csv").write_bytes(b"id\n1\n")
            credentials = FelderaCredentials(
                database="feldera",
                schema="synthetic",
                pipeline_create_only=create_only,
                pipeline_start_mode="accepted",
                seed_input_mode="file",
                seed_input_writer_root="target/seed-files",
                seed_input_runtime_root="/synthetic-seeds",
            )
            adapter = Mock()
            adapter.config = SimpleNamespace(project_root=str(root), project_name="synthetic")
            adapter._get_credentials.return_value = credentials
            adapter.seed_input_mode = lambda: FelderaAdapter.seed_input_mode(adapter)
            adapter.seed_file_input_connector = lambda *args: FelderaAdapter.seed_file_input_connector(adapter, *args)
            adapter.register_table = lambda *args: FelderaAdapter.register_table(adapter, *args)
            adapter.convert_type = lambda *_: "BIGINT"
            adapter.quote_seed_column = lambda name, _: f'"{name}"'
            adapter._read_udfs.return_value = ("CREATE FUNCTION toy(x BIGINT) RETURNS BIGINT;", "rust\r\n", "toml\r\n")
            adapter._convert_agate_rows.return_value = [{"id": 1}]
            manager = PipelineStateManager()
            calls, payloads = [], []

            def response(status, body):
                result = requests.Response()
                result.status_code = status
                result.headers["content-type"] = "application/json"
                result._content = json.dumps(body).encode()
                return result

            def get(url, **kwargs):
                calls.append(("GET", url))
                return response(404, {"error_code": "UnknownPipelineName", "message": "synthetic missing name"})

            def post(url, **kwargs):
                calls.append(("POST", url))
                self.assertEqual(url, "http://127.0.0.1:1/v0/pipelines")
                payloads.append(json.loads(kwargs["data"]))
                if outcome == "timeout":
                    raise requests.exceptions.ReadTimeout("synthetic unconfirmed create")
                if outcome == 201:
                    return response(201, {"id": "00000000-0000-0000-0000-000000000001", **payloads[-1]})
                return response(outcome, {"error_code": "SyntheticDenial", "message": "synthetic response"})

            def put(url, **kwargs):
                calls.append(("PUT", url))
                payloads.append(json.loads(kwargs["data"]))
                return response(403, {"error_code": "SyntheticDenial", "message": "synthetic denied update"})

            with (
                patch("dbt.adapters.feldera.impl._pipeline_state", manager),
                patch.object(FelderaClient, "get_config", return_value=SimpleNamespace(version="0.392.0")),
                patch("requests.get", new=get),
                patch("requests.post", new=post),
                patch("requests.put", new=put),
                patch("requests.patch", side_effect=AssertionError("unexpected PATCH")),
                patch("requests.delete", side_effect=AssertionError("unexpected DELETE")),
                patch.object(manager, "_wait_for_compilation") as compilation,
                patch.object(manager, "_start_pipeline") as start,
            ):
                adapter._get_client.return_value = FelderaClient("http://127.0.0.1:1", api_key="", tenant="")
                if seeded:
                    macro_path = Path(__file__).parents[2] / "dbt/include/feldera/macros/materializations/seed.sql"
                    env = Environment(extensions=["jinja2.ext.do"])
                    env.globals.update(
                        adapter=adapter, var=lambda name, default=None: default, **{"return": lambda _: ""}
                    )
                    model = {
                        "schema": "synthetic",
                        "name": "seed",
                        "original_file_path": "seeds/seed.csv",
                        "package_name": "synthetic",
                        "config": {},
                    }
                    env.from_string(macro_path.read_text()).make_module().feldera__create_csv_table(
                        model, SimpleNamespace(column_names=["id"])
                    )
                    adapter.stash_seed.assert_not_called()
                    self.assertNotIn("'materialized' = 'true'", manager.assemble_program("synthetic"))
                    self.assertEqual(manager.get_pending_seed_pipelines(), [])
                    if stash:
                        manager.stash_seed("synthetic", "seed", None, {})
                manager.register_view(
                    "synthetic",
                    "v",
                    "CREATE VIEW v AS SELECT id FROM seed" if seeded else "CREATE VIEW v AS SELECT 1 AS id",
                )
                yield adapter, manager, calls, payloads, compilation, start

    def test_fresh_finalization_posts_equivalent_program_and_never_falls_back(self):
        with self.finalization(False) as (adapter, manager, calls, payloads, compilation, start):
            with self.assertRaises(FelderaAPIError):
                FelderaAdapter.finalize_seeds(adapter, safe_seed_reuse=False)
            self.assertEqual([method for method, _ in calls], ["GET", "GET", "GET", "PUT"])
            ordinary = payloads[0]
            start.assert_not_called()

        for outcome in (403, 409, 503, 504, "timeout"):
            with self.subTest(outcome=outcome), self.finalization(True, outcome) as fixture:
                adapter, manager, calls, payloads, compilation, start = fixture
                with self.assertRaises(FelderaTimeoutError if outcome == "timeout" else FelderaAPIError):
                    FelderaAdapter.finalize_seeds(adapter, safe_seed_reuse=False)
                self.assertEqual([method for method, _ in calls], ["GET", "POST"])
                self.assertEqual(payloads[0], ordinary)
                self.assertEqual(payloads[0]["udf_rust"], "rust\r\n")
                self.assertEqual(payloads[0]["udf_toml"], "toml\r\n")
                compilation.assert_not_called()
                start.assert_not_called()
                self.assertNotIn("synthetic", manager._deployed_sql)

    def test_confirmed_fresh_create_preserves_start_mode_and_compile_failure(self):
        for seeded, stash in ((True, False), (True, True), (False, False)):
            with self.subTest(seeded=seeded, stash=stash), self.finalization(True, 201, seeded, stash) as fixture:
                adapter, manager, calls, payloads, compilation, start = fixture
                self.assertEqual(FelderaAdapter.finalize_seeds(adapter, safe_seed_reuse=False), "")
                self.assertEqual([method for method, _ in calls], ["GET", "POST"])
                compilation.assert_called_once()
                start.assert_called_once()
                self.assertEqual(start.call_args.kwargs["start_mode"], "accepted")
                adapter.push_seed_data.assert_not_called()
        with self.finalization(True, 201) as (adapter, manager, calls, payloads, compilation, start):
            compilation.side_effect = RuntimeError("synthetic compile error")
            with self.assertRaisesRegex(RuntimeError, "compile error"):
                FelderaAdapter.finalize_seeds(adapter, safe_seed_reuse=False)
            start.assert_not_called()

    def test_create_only_refuses_explicit_destructive_helpers(self):
        adapter = Mock()
        adapter._get_credentials.return_value = FelderaCredentials(
            database="feldera", schema="synthetic", pipeline_create_only=True
        )
        for method in (FelderaAdapter.stop_pipeline, FelderaAdapter.drop_schema, FelderaAdapter.truncate_relation):
            with self.subTest(method=method.__name__), self.assertRaisesRegex(RuntimeError, "pipeline_create_only"):
                method(adapter, Mock())
        adapter._get_client.assert_not_called()


class TestResultTable(unittest.TestCase):
    def test_dbt_test_counts_are_numeric(self):
        cursor = Mock()
        cursor.description = [("failures",), ("should_warn",), ("should_error",)]
        for failures in (0, 1):
            with self.subTest(failures=failures):
                cursor.fetchall.return_value = [(failures, False, failures > 0)]
                table = FelderaConnectionManager._get_result_table(cursor)
                self.assertIsInstance(table.column_types[0], agate.Number)
                self.assertIsInstance(table.column_types[1], agate.Boolean)
                self.assertIsInstance(table.column_types[2], agate.Boolean)
                self.assertEqual(table.rows[0][0], failures)
                self.assertEqual(table.rows[0][2], failures > 0)


class TestFelderaAdapterStaticMethods(unittest.TestCase):
    """Unit tests for FelderaAdapter static/class methods."""

    def test_date_function(self):
        self.assertEqual(FelderaAdapter.date_function(), "NOW()")

    def test_is_cancelable(self):
        self.assertFalse(FelderaAdapter.is_cancelable())

    def test_convert_text_type(self):
        self.assertEqual(FelderaAdapter.convert_text_type(None, 0), "VARCHAR")

    def test_convert_boolean_type(self):
        self.assertEqual(FelderaAdapter.convert_boolean_type(None, 0), "BOOLEAN")

    def test_convert_datetime_type(self):
        self.assertEqual(FelderaAdapter.convert_datetime_type(None, 0), "TIMESTAMP")

    def test_convert_date_type(self):
        self.assertEqual(FelderaAdapter.convert_date_type(None, 0), "DATE")

    def test_convert_time_type(self):
        self.assertEqual(FelderaAdapter.convert_time_type(None, 0), "TIME")


class TestFelderaAdapterPluginRegistration(unittest.TestCase):
    """Test that the adapter plugin registers correctly."""

    def test_plugin_import(self):
        from dbt.adapters.feldera import Plugin

        self.assertIsNotNone(Plugin)
        self.assertEqual(Plugin.adapter, FelderaAdapter)

    def test_plugin_credentials(self):
        from dbt.adapters.feldera import Plugin
        from dbt.adapters.feldera.credentials import FelderaCredentials

        self.assertEqual(Plugin.credentials, FelderaCredentials)

    def test_plugin_include_path_exists(self):
        import os

        from dbt.adapters.feldera import Plugin

        self.assertTrue(os.path.isdir(Plugin.include_path))

    def test_dbt_project_yml_exists(self):
        import os

        from dbt.adapters.feldera import Plugin

        dbt_project = os.path.join(Plugin.include_path, "dbt_project.yml")
        self.assertTrue(os.path.isfile(dbt_project))


class TestConvertAgateRows(unittest.TestCase):
    """Unit tests for the Python to JSON conversion in _convert_agate_rows.

    This tests the seed data conversion pipeline:
    agate Table → Python types (Decimal, datetime, bool, str) →
    JSON-safe dicts → Feldera HTTP ingress.

    Inferred and overridden SQL types determine the JSON representation.
    """

    def test_explicit_boolean_strings_follow_spark_casts(self):
        values = ["true", "t", "yes", "y", "1", "false", "f", "no", "n", "0", "", "invalid", None]
        table = agate.Table(
            [(f"  {value.upper()}  " if value else value,) for value in values],
            ["flag"],
            [agate.Text()],
        )
        self.assertEqual(
            FelderaAdapter._convert_agate_rows(table, {"flag": "BOOLEAN"}),
            [{"flag": value} for value in [True] * 5 + [False] * 5 + [None] * 3],
        )
        booleans = agate.Table([(True,), (False,), (None,)], ["flag"], [agate.Boolean()])
        self.assertEqual(
            FelderaAdapter._convert_agate_rows(booleans, {"flag": "BOOLEAN"}),
            [{"flag": True}, {"flag": False}, {"flag": None}],
        )

    def _make_table(self, rows, column_names, column_types=None):
        import agate

        if column_types is None:
            column_types = [agate.data_types.Number()] * len(column_names)
        return agate.Table(rows=rows, column_names=column_names, column_types=column_types)

    def test_nan_decimal_becomes_none(self):
        """Decimal("NaN") → None because JSON doesn't support NaN.

        Python's Decimal type supports NaN/Infinity but Feldera's DECIMAL
        does not. The converter maps these to None (SQL NULL).
        """
        from decimal import Decimal

        table = self._make_table([(Decimal("NaN"),)], ["value"])
        result = FelderaAdapter._convert_agate_rows(table)
        self.assertIsNone(result[0]["value"])

    def test_infinity_decimal_becomes_none(self):
        from decimal import Decimal

        table = self._make_table([(Decimal("Infinity"),)], ["value"])
        result = FelderaAdapter._convert_agate_rows(table)
        self.assertIsNone(result[0]["value"])

    def test_negative_infinity_decimal_becomes_none(self):
        from decimal import Decimal

        table = self._make_table([(Decimal("-Infinity"),)], ["value"])
        result = FelderaAdapter._convert_agate_rows(table)
        self.assertIsNone(result[0]["value"])

    def test_normal_decimal_integer_becomes_int(self):
        """Decimal("42") → int(42).

        The seed pipeline does not inspect individual values to decide
        between INT and BIGINT — all integers map to the same Python
        ``int`` (unbounded).  The SQL type for the CREATE TABLE DDL is
        chosen separately by ``convert_number_type`` (always BIGINT for
        safety).  Users who need a narrower type should use the
        ``column_types`` seed config override.
        """
        from decimal import Decimal

        table = self._make_table([(Decimal("42"),)], ["value"])
        result = FelderaAdapter._convert_agate_rows(table)
        self.assertEqual(result[0]["value"], 42)
        self.assertIsInstance(result[0]["value"], int)

    def test_inferred_double_uses_json_numbers_and_preserves_nulls(self):
        from decimal import Decimal

        table = self._make_table([(Decimal("3.14"),), (Decimal("42"),), (None,)], ["value"])
        result = FelderaAdapter._convert_agate_rows(table)
        self.assertEqual(result, [{"value": 3.14}, {"value": 42.0}, {"value": None}])
        self.assertIsInstance(result[0]["value"], float)

    def test_nan_with_double_caster_becomes_none(self):
        from decimal import Decimal

        table = self._make_table([(Decimal("NaN"),)], ["value"])
        result = FelderaAdapter._convert_agate_rows(table, column_types={"value": "DOUBLE"})
        self.assertIsNone(result[0]["value"])

    def test_infinity_with_real_caster_becomes_none(self):
        from decimal import Decimal

        table = self._make_table([(Decimal("Infinity"),)], ["value"])
        result = FelderaAdapter._convert_agate_rows(table, column_types={"value": "REAL"})
        self.assertIsNone(result[0]["value"])

    def test_explicit_types_choose_correct_json_values(self):
        from decimal import Decimal

        table = self._make_table(
            [(Decimal("0.1"), Decimal("0.1"), Decimal("3"), Decimal("0.1"))],
            ["fixed", "floating", "integer", "text"],
        )
        result = FelderaAdapter._convert_agate_rows(
            table, {"fixed": "DECIMAL(20, 6)", "floating": "REAL", "integer": "BIGINT", "text": "VARCHAR"}
        )
        self.assertEqual(result, [{"fixed": "0.1", "floating": 0.1, "integer": 3, "text": "0.1"}])

    def test_unrepresentable_double_is_rejected(self):
        from decimal import Decimal

        table = self._make_table([(Decimal("1e1000"),)], ["value"])
        with self.assertRaisesRegex(ValueError, "Non-finite floating point"):
            FelderaAdapter._convert_agate_rows(table, {"value": "DOUBLE"})

    def test_decimal_type_preserves_exact_value(self):
        """DECIMAL column_types override uses string for exact representation."""
        from decimal import Decimal

        table = self._make_table([(Decimal("0.1"),)], ["value"])
        result = FelderaAdapter._convert_agate_rows(table, column_types={"value": "DECIMAL"})
        self.assertEqual(result[0]["value"], "0.1")

    def test_large_decimal_integer_becomes_int(self):
        """A large Decimal that has no fractional part becomes int."""
        from decimal import Decimal

        table = self._make_table([(Decimal("9999999999999"),)], ["value"])
        result = FelderaAdapter._convert_agate_rows(table)
        self.assertEqual(result[0]["value"], 9999999999999)
        self.assertIsInstance(result[0]["value"], int)


if __name__ == "__main__":
    unittest.main()
