import hashlib
import logging
import math
import os
import re
import tempfile
import time
from collections import Counter
from decimal import Decimal
from pathlib import Path
from typing import FrozenSet, List, Optional, Set, Tuple

import agate

from dbt.adapters.base import BaseAdapter, available
from dbt.adapters.base.relation import InformationSchema
from dbt.adapters.contracts.relation import RelationType
from dbt.adapters.feldera.column import FelderaColumn
from dbt.adapters.feldera.connections import FelderaConnectionHandle, FelderaConnectionManager
from dbt.adapters.feldera.credentials import FelderaCredentials
from dbt.adapters.feldera.pipeline_manager import PipelineStateManager
from dbt.adapters.feldera.progress import wait_for_pipeline
from dbt.adapters.feldera.relation import FelderaRelation
from feldera.pipeline import Pipeline
from feldera.rest.errors import FelderaAPIError

logger = logging.getLogger(__name__)

# Singleton for pipeline state shared across threads
_pipeline_state = PipelineStateManager()

_SEED_SETTLE_S = 60.0
_SEED_STATS_POLL_S = 5.0

# ── SQL type classification sets ──────────────────────────────────────
# Used by _convert_agate_rows and related helpers.

_INT_TYPES = frozenset({"INT", "INTEGER", "SMALLINT", "TINYINT", "BIGINT"})
"""Integer types that should be cast via ``int()``."""

_DECIMAL_TYPES = frozenset({"DECIMAL", "NUMERIC"})
"""Fixed-point numeric types preserved as strings for exact representation."""

_FLOAT_TYPES = frozenset({"DOUBLE", "REAL", "FLOAT"})

# ── Catalog metadata columns ─────────────────────────────────────────

CATALOG_COLUMNS: tuple[str, ...] = (
    "table_database",
    "table_schema",
    "table_name",
    "table_type",
    "table_comment",
    "table_owner",
    "column_name",
    "column_index",
    "column_type",
    "column_comment",
)
"""Column names for the dbt catalog agate table produced by ``_get_one_catalog``."""

_BOOL_TYPES = frozenset({"BOOLEAN", "BOOL"})
"""Boolean types cast via ``bool()``."""


def _identifier_key(name: str, quoted: bool) -> str:
    return name if quoted else name.casefold()


def apply_column_lateness(columns_sql: str, lateness: dict) -> str:
    """Append ``LATENESS <expr>`` to the named column definitions of a table body."""
    import sqlglot
    from sqlglot.tokens import TokenType

    pending = {}
    for column, expr in (lateness or {}).items():
        quoted = len(column) > 1 and column[0] == column[-1] == '"'
        pending[_identifier_key(column[1:-1] if quoted else column, quoted)] = (column, str(expr))

    segments, current, depth, angle = [], [], 0, 0
    for token in sqlglot.Tokenizer().tokenize(columns_sql):
        if token.token_type in (TokenType.L_PAREN, TokenType.L_BRACKET):
            depth += 1
        elif token.token_type in (TokenType.R_PAREN, TokenType.R_BRACKET):
            depth -= 1
        elif token.token_type == TokenType.LT and current and current[-1].text.upper() in ("MAP", "ARRAY"):
            angle += 1
        elif token.token_type == TokenType.GT and angle:
            angle -= 1
        elif token.token_type == TokenType.COMMA and depth == 0 and angle == 0:
            segments.append(current)
            current = []
            continue
        current.append(token)
    segments.append(current)

    inserts = []
    for tokens in segments:
        if not tokens:
            continue
        first = tokens[0]
        match = pending.pop(_identifier_key(first.text, first.token_type == TokenType.IDENTIFIER), None)
        if match is not None:
            inserts.append((tokens[-1].end + 1, match[1]))
    if pending:
        missing = ", ".join(column for column, _ in pending.values())
        raise ValueError(f"lateness config names columns not declared in the table: {missing}")

    for position, expr in sorted(inserts, reverse=True):
        columns_sql = f"{columns_sql[:position]} LATENESS {expr}{columns_sql[position:]}"
    return columns_sql


class FelderaAdapter(BaseAdapter):
    """
    The dbt adapter for Feldera.

    Routes dbt operations to Feldera's REST API, leveraging DBSP for
    automatic incremental view maintenance.

    Concept mapping between dbt and Feldera:

    * **database** → Feldera API host / instance (set via ``host`` in profile).
    * **schema**   → Feldera **pipeline** (a named, compiled SQL program).
    * **relation** → a **table** or **view** inside a pipeline's SQL program.

    dbt passes a :class:`FelderaRelation` object to most adapter methods.
    ``relation.schema`` yields the pipeline name, while
    ``relation.identifier`` yields the table/view name within that pipeline.
    """

    ConnectionManager = FelderaConnectionManager
    Relation = FelderaRelation
    Column = FelderaColumn

    @classmethod
    def date_function(cls) -> str:
        """Return the SQL timestamp function for Feldera.

        ``NOW()`` returns a ``TIMESTAMP`` (date + time).

        See Also:
            https://docs.feldera.com/sql/datetime/#now
        """
        return "NOW()"

    @classmethod
    def is_cancelable(cls) -> bool:
        """Feldera REST queries cannot be individually cancelled."""
        return False

    def debug_query(self) -> None:
        """Verify connectivity by hitting the Feldera healthz endpoint."""
        connection = self.connections.get_thread_connection()
        client = connection.handle.client
        config = client.get_config()
        logger.debug("Feldera debug_query OK: %s", config)

    @classmethod
    def convert_text_type(cls, agate_table: agate.Table, col_idx: int) -> str:
        return "VARCHAR"

    @classmethod
    def convert_number_type(cls, agate_table: agate.Table, col_idx: int) -> str:
        """Map an agate Number column to a Feldera SQL type for seed DDL.

        Checks if any value has a fractional part: if so, returns ``DOUBLE``
        (IEEE 754 float); otherwise, returns ``BIGINT``.

        .. note::
            ``DECIMAL`` is not the same as ``DOUBLE``. For precise decimal values, use
            ``column_types`` overrides in the seed config.
        """
        # Check if any values have decimal parts
        for row in agate_table.rows:
            val = row[col_idx]
            if isinstance(val, Decimal) and not val.is_finite():
                continue
            if val is not None and val != int(val):
                return "DOUBLE"
        return "BIGINT"

    @classmethod
    def convert_boolean_type(cls, agate_table: agate.Table, col_idx: int) -> str:
        return "BOOLEAN"

    @classmethod
    def convert_datetime_type(cls, agate_table: agate.Table, col_idx: int) -> str:
        return "TIMESTAMP"

    @classmethod
    def convert_date_type(cls, agate_table: agate.Table, col_idx: int) -> str:
        return "DATE"

    @classmethod
    def convert_time_type(cls, agate_table: agate.Table, col_idx: int) -> str:
        return "TIME"

    def _get_client(self):
        """Get the FelderaClient from the current connection handle."""
        conn = self.connections.get_thread_connection()
        handle: FelderaConnectionHandle = conn.handle
        return handle.client

    def _get_credentials(self) -> FelderaCredentials:
        """Get the credentials from the current connection."""
        conn = self.connections.get_thread_connection()
        return conn.credentials

    def _get_pipeline_name(self, schema: Optional[str] = None) -> str:
        """
        Determine the pipeline name from schema or credentials.

        :param schema: Optional schema name override.
        :return: The pipeline name to use.
        """
        if schema:
            return schema
        creds = self._get_credentials()
        return creds.pipeline_name or creds.schema

    # ── Schema operations ──────────────────────────────────────────────

    @available
    def list_schemas(self, database: str) -> List[str]:
        """
        List available schemas (pipeline names) in Feldera.

        :param database: The database name (ignored; all pipelines are listed).
        :return: A list of pipeline names.
        """
        try:
            client = self._get_client()
            pipelines = Pipeline.all(client)
            return [p.name for p in pipelines]
        except Exception as exc:
            logger.warning("Failed to list schemas: %s", exc)
            return []

    @available
    def check_schema_exists(self, database: str, schema: str) -> bool:
        """
        Check if a schema (pipeline) exists.

        :param database: The database name (ignored).
        :param schema: The pipeline name to check.
        :return: True if the pipeline exists.
        """
        return schema in self.list_schemas(database)

    def create_schema(self, relation: FelderaRelation) -> None:
        """
        Create a schema (pipeline) if it does not exist.

        This is a soft create: if the pipeline already exists, it is a no-op.
        Required by dbt's ``BaseAdapter`` interface; it behaves as ``create_if_not_exists``.

        :param relation: A dbt relation used only to extract the pipeline name
            via ``relation.schema``.
        """
        pipeline_name = self._get_pipeline_name(relation.schema)
        if self.check_schema_exists(relation.database, pipeline_name):
            logger.debug("Pipeline '%s' already exists, skipping create", pipeline_name)
            return
        logger.debug("Schema create is deferred until pipeline deployment for '%s'", pipeline_name)

    def drop_schema(self, relation: FelderaRelation) -> None:
        """
        Drop a schema (pipeline).

        Stops and deletes the pipeline from Feldera.

        :param relation: A dbt relation used only to extract the pipeline name
            via ``relation.schema``.  The relation's identifier (table/view)
            is not relevant here — the entire pipeline is dropped.
        """
        if getattr(self._get_credentials(), "pipeline_create_only", False):
            raise RuntimeError("pipeline_create_only does not permit deleting or truncating an existing pipeline")
        pipeline_name = self._get_pipeline_name(relation.schema)
        client = self._get_client()
        _pipeline_state.stop(client, pipeline_name)
        try:
            p = Pipeline.get(pipeline_name, client)
            p.delete()
            logger.info("Deleted pipeline '%s'", pipeline_name)
        except FelderaAPIError:
            logger.debug("Pipeline '%s' not found for deletion", pipeline_name)
        except Exception as exc:
            logger.debug("Pipeline '%s' not found for deletion: %s", pipeline_name, exc)

    # ── Relation operations ────────────────────────────────────────────

    def drop_relation(self, relation: FelderaRelation) -> None:
        """
        Drop a relation (table or view) from the pipeline.

        Removes the DDL from the pipeline state manager. The pipeline will
        be recompiled on the next deploy.

        :param relation: The relation to drop.
        """
        pipeline_name = self._get_pipeline_name(relation.schema)
        name = relation.identifier
        _pipeline_state.remove_table_if_exists(pipeline_name, name)
        _pipeline_state.remove_view_if_exists(pipeline_name, name)
        logger.debug("Dropped relation '%s' from pipeline '%s'", name, pipeline_name)

    def truncate_relation(self, relation: FelderaRelation) -> None:
        """
        Truncate a relation by stopping the pipeline and clearing its storage.

        .. warning::
            This clears **all** stored state in the pipeline, not just the
            specified relation. Feldera manages storage at the pipeline level.

        :param relation: The relation used to identify the pipeline.
        """
        if getattr(self._get_credentials(), "pipeline_create_only", False):
            raise RuntimeError("pipeline_create_only does not permit deleting or truncating an existing pipeline")
        pipeline_name = self._get_pipeline_name(relation.schema)
        client = self._get_client()
        _pipeline_state.stop(client, pipeline_name)
        _pipeline_state.clear_storage(client, pipeline_name)
        logger.debug("Truncated pipeline '%s' (storage cleared)", pipeline_name)

    def rename_relation(
        self,
        from_relation: FelderaRelation,
        to_relation: FelderaRelation,
    ) -> None:
        """
        Rename a relation within the pipeline.
        """
        raise NotImplementedError("`rename_relation` is currently not supported by the Feldera adapter.")

    @available
    def get_columns_in_relation(self, relation: FelderaRelation) -> List[FelderaColumn]:
        """
        Get column metadata for a relation from the Feldera pipeline schema.

        :param relation: The relation to introspect.
        :return: A list of FelderaColumn objects.
        """
        pipeline_name = self._get_pipeline_name(relation.schema)
        client = self._get_client()

        try:
            p = Pipeline.get(pipeline_name, client)
            target_name = relation.identifier or ""

            for table in p.tables():
                if table.name.lower() == target_name.lower():
                    return [FelderaColumn.from_feldera_field(f) for f in table.fields]

            for view in p.views():
                if view.name.lower() == target_name.lower():
                    return [FelderaColumn.from_feldera_field(f) for f in view.fields]

        except Exception as exc:
            logger.warning("Failed to get columns for '%s': %s", relation.identifier, exc)

        return []

    def expand_column_types(
        self,
        goal: FelderaRelation,
        current: FelderaRelation,
    ) -> None:
        """
        No-op: This is currently not supported in this dbt adapter.

        See Also:
            https://github.com/dbt-labs/dbt-adapters/blob/8518ddf7dcc66e14826e837f3fcbe31e3483d30b/dbt-bigquery/src/dbt/adapters/bigquery/impl.py#L354
        """
        pass

    @available
    def list_relations_without_caching(
        self,
        schema_relation: FelderaRelation,
    ) -> List[FelderaRelation]:
        """
        List all tables and views in a pipeline without using the cache.

        :param schema_relation: A relation identifying the schema (pipeline).
        :return: A list of FelderaRelation objects.
        """
        pipeline_name = self._get_pipeline_name(schema_relation.schema)
        client = self._get_client()

        relations = []
        try:
            p = Pipeline.get(pipeline_name, client)

            for table in p.tables():
                relations.append(
                    self.Relation.create(
                        database=schema_relation.database,
                        schema=pipeline_name,
                        identifier=table.name,
                        type=RelationType.Table,
                    )
                )

            for view in p.views():
                relations.append(
                    self.Relation.create(
                        database=schema_relation.database,
                        schema=pipeline_name,
                        identifier=view.name,
                        type=RelationType.View,
                    )
                )

        except Exception as exc:
            logger.warning("Failed to list relations for pipeline '%s': %s", pipeline_name, exc)

        return relations

    # ── Catalog ────────────────────────────────────────────────────────

    def _get_one_catalog(
        self,
        information_schema: InformationSchema,
        schemas: Set[str],
        used_schemas: FrozenSet[Tuple[str, str]],
    ) -> "agate.Table":
        """
        Build a catalog agate.Table for the given schemas by introspecting
        Feldera pipelines directly (no SQL information_schema).
        """
        from dbt_common.clients.agate_helper import table_from_data

        rows = []
        for schema_name in schemas:
            schema_relation = self.Relation.create(
                database=str(information_schema.database),
                schema=schema_name,
            )
            relations = self.list_relations_without_caching(schema_relation)
            for relation in relations:
                columns = self.get_columns_in_relation(relation)
                for idx, col in enumerate(columns, start=1):
                    rows.append(
                        {
                            "table_database": relation.database,
                            "table_schema": relation.schema,
                            "table_name": relation.identifier,
                            "table_type": str(relation.type),
                            "table_comment": None,
                            "table_owner": None,
                            "column_name": col.name,
                            "column_index": idx,
                            "column_type": col.dtype,
                            "column_comment": None,
                        }
                    )

        table = table_from_data(rows, CATALOG_COLUMNS)
        return self._catalog_filter_table(table, used_schemas)

    # ── Quoting ────────────────────────────────────────────────────────

    def quote(self, identifier: str) -> str:
        """
        Quote an identifier using double quotes (Calcite SQL standard).

        :param identifier: The identifier to quote.
        :return: The quoted identifier.
        """
        return f'"{identifier}"'

    # ── Available methods for Jinja macros ─────────────────────────────

    @available
    def register_view(self, pipeline_name: str, view_name: str, view_sql: str) -> str:
        """
        Register a CREATE VIEW statement with the pipeline state manager.

        Called from Jinja materializations to collect model SQL.

        :param pipeline_name: The pipeline (schema) name.
        :param view_name: The view name.
        :param view_sql: The full CREATE VIEW SQL statement.
        :return: An empty string (macros expect a string return).
        """
        _pipeline_state.register_view(pipeline_name, view_name, view_sql)
        return ""

    @available
    def apply_column_lateness(self, columns_sql: str, lateness: dict) -> str:
        return apply_column_lateness(columns_sql, lateness)

    @available
    def register_table(self, pipeline_name: str, table_name: str, table_sql: str) -> str:
        """
        Register a CREATE TABLE statement with the pipeline state manager.

        :param pipeline_name: The pipeline (schema) name.
        :param table_name: The table name.
        :param table_sql: The full CREATE TABLE SQL statement.
        :return: An empty string.
        """
        _pipeline_state.register_table(pipeline_name, table_name, table_sql)
        return ""

    @available
    def seed_input_mode(self) -> str:
        credentials = self._get_credentials()
        mode = getattr(credentials, "seed_input_mode", "http")
        if mode not in ("http", "file"):
            raise ValueError("seed_input_mode must be 'http' or 'file'")
        if mode == "file" and not (
            getattr(credentials, "seed_input_writer_root", None)
            and getattr(credentials, "seed_input_runtime_root", None)
        ):
            raise ValueError("file seed inputs require seed_input_writer_root and seed_input_runtime_root")
        return mode

    @available
    def seed_file_input_connector(
        self,
        pipeline_name: str,
        table_name: str,
        original_file_path: str,
        package_name: str | None = None,
    ) -> dict | None:
        """Copy the dbt seed into a private shared mount and return a finite input connector."""
        if self.seed_input_mode() == "http":
            return None

        credentials = self._get_credentials()
        project_root = Path(self.config.project_root).resolve()
        package_root = project_root
        if package_name and package_name != self.config.project_name:
            package = self.config.load_dependencies().get(package_name)
            if package is None:
                raise ValueError(f"dbt package for seed is not installed: {package_name}")
            package_root = Path(package.project_root).resolve()
        source = Path(os.path.normpath(package_root / original_file_path))
        try:
            source.relative_to(package_root)
        except ValueError as exc:
            raise ValueError("dbt seed source must be inside its project or package directory") from exc
        if not source.is_file():
            raise FileNotFoundError(f"dbt seed source does not exist: {original_file_path}")

        writer_root_value = Path(credentials.seed_input_writer_root).expanduser()
        runtime_root = Path(credentials.seed_input_runtime_root)
        if not runtime_root.is_absolute():
            raise ValueError("seed_input_runtime_root must be an absolute path")
        writer_root = writer_root_value if writer_root_value.is_absolute() else project_root / writer_root_value
        writer_root = writer_root.resolve()
        writer_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(writer_root, 0o700)

        content = source.read_bytes()
        filename = f"{hashlib.sha256(content).hexdigest()}.csv"
        writer_path = writer_root / filename
        if not writer_path.exists():
            fd, temporary_path = tempfile.mkstemp(prefix=".dbt-seed-", dir=writer_root)
            try:
                with os.fdopen(fd, "wb") as temporary_file:
                    temporary_file.write(content)
                    temporary_file.flush()
                    os.fsync(temporary_file.fileno())
                try:
                    os.link(temporary_path, writer_path)
                except FileExistsError:
                    pass
            finally:
                os.unlink(temporary_path)
        if writer_path.read_bytes() != content:
            raise RuntimeError("immutable seed file content differs from its content-addressed path")
        os.chmod(writer_path, 0o400)

        return {
            "transport": {
                "name": "file_input",
                "config": {"path": str(runtime_root / filename), "follow": False},
            },
            "format": {"name": "csv", "config": {"headers": True}},
            "labels": ["dbt_seed"],
            "distributed": False,
        }

    @available
    def deploy_pipeline(
        self,
        pipeline_name: str,
        udf_sql_path: str | None = None,
        udf_rust_path: str | None = None,
        udf_toml_path: str | None = None,
        spark_compat: bool | None = None,
    ) -> str:
        """
        Deploy the assembled pipeline to Feldera.

        Assembles all registered tables and views into a SQL program,
        creates/updates the pipeline, waits for compilation, and starts it.

        :param pipeline_name: The pipeline (schema) name.
        :return: An empty string.
        """
        client = self._get_client()
        creds = self._get_credentials()
        udf_sql, udf_rust, udf_toml = self._read_udfs(udf_sql_path, udf_rust_path, udf_toml_path)
        _pipeline_state.deploy(
            client,
            pipeline_name,
            compilation_profile=creds.compilation_profile,
            spark_compat=creds.spark_compat if spark_compat is None else spark_compat,
            workers=creds.workers,
            timeout=creds.progress_timeout,
            runtime_config=creds.runtime_config,
            start_mode=getattr(creds, "pipeline_start_mode", "running"),
            udf_sql=udf_sql,
            udf_rust=udf_rust,
            udf_toml=udf_toml,
            create_only=getattr(creds, "pipeline_create_only", False),
        )
        return ""

    @available
    def wait_for_pipeline_running(self, pipeline_name: str) -> str:
        """
        Wait for a pipeline to reach the RUNNING state.

        :param pipeline_name: The pipeline (schema) name.
        :return: An empty string.
        :raises TimeoutError: If the pipeline does not reach RUNNING within the timeout.
        """
        client = self._get_client()
        p = _pipeline_state.get_pipeline(client, pipeline_name)
        if p is not None:
            creds = self._get_credentials()
            wait_for_pipeline(p, creds.progress_timeout, "running")
        return ""

    @available
    def stop_pipeline(self, pipeline_name: str) -> str:
        """
        Stop a running pipeline.

        :param pipeline_name: The pipeline (schema) name.
        :return: An empty string.
        """
        if getattr(self._get_credentials(), "pipeline_create_only", False):
            raise RuntimeError("pipeline_create_only does not permit stopping an existing pipeline")
        client = self._get_client()
        _pipeline_state.stop(client, pipeline_name)
        return ""

    @available
    def push_seed_data(self, pipeline_name: str, table_name: str, data: list) -> str:
        """
        Push seed data into a pipeline table via HTTP ingress.

        :param pipeline_name: The pipeline (schema) name.
        :param table_name: The target table name.
        :param data: A list of dicts representing rows to ingest.
        :return: An empty string.

        Reconcile ambiguous responses before retrying, and wait for completion
        with the same no-progress window as pipeline deployment.
        """
        client = self._get_client()
        try:
            p = _pipeline_state.get_pipeline(client, pipeline_name)
            if p is None:
                p = Pipeline.get(pipeline_name, client)
            prefix = f"{table_name}.api-ingress-".casefold()
            baseline = incarnation = token = last = None
            failed = False
            attempts = 0
            stable_since = next_attempt = time.monotonic()

            def push_or_reconcile(stats):
                nonlocal baseline, incarnation, token, last, failed, attempts, stable_since, next_attempt
                metrics = stats["global_metrics"]
                current_incarnation = metrics.get("incarnation_uuid")
                if incarnation is None:
                    incarnation = current_incarnation
                elif current_incarnation is not None and current_incarnation != incarnation:
                    raise RuntimeError("Pipeline restarted during seed ingress; a cold rebuild is required")
                if token is not None:
                    return p.client.completion_status(pipeline_name, token)["status"] == "complete"
                endpoints = [
                    endpoint
                    for endpoint in stats.get("inputs", [])
                    if (endpoint.get("endpoint_name") or "").casefold().startswith(prefix)
                ]
                total = sum((endpoint.get("metrics") or {}).get("total_records") or 0 for endpoint in endpoints)
                buffered = sum((endpoint.get("metrics") or {}).get("buffered_records") or 0 for endpoint in endpoints)
                now = time.monotonic()
                if baseline is None:
                    if buffered:
                        return False
                    baseline = total
                if failed:
                    current = (total, buffered)
                    if current != last or buffered:
                        last, stable_since = current, now
                        return False
                    if now - stable_since < _SEED_SETTLE_S:
                        return False
                    delivered = total - baseline
                    if delivered == len(data):
                        # Recover the lost response's completion token from the HTTP connector.
                        tokens = [
                            p.client.generate_completion_token(
                                pipeline_name, table_name, endpoint["endpoint_name"][len(table_name) + 1:]
                            )
                            for endpoint in endpoints
                        ]
                        return bool(tokens) and all(
                            p.client.completion_status(pipeline_name, value)["status"] == "complete"
                            for value in tokens
                        )
                    if delivered:
                        raise RuntimeError(
                            f"Seed push to '{table_name}' was partially ingested ({delivered} of {len(data)} "
                            "rows); a cold rebuild is required"
                        )
                if (
                    metrics.get("bootstrap_in_progress")
                    or metrics.get("commit_progress")
                    or metrics.get("concurrent_bootstrap_progress")
                    or now < next_attempt
                ):
                    return False
                attempts += 1
                try:
                    token = p.input_json(table_name, data, wait=False)
                except Exception as exc:
                    if not self._is_ambiguous_ingress_failure(exc):
                        raise
                    failed = True
                    last = None
                    stable_since = time.monotonic()
                    next_attempt = stable_since + min(2 ** min(attempts, 6), 60)
                    logger.warning(
                        "Seed push to '%s.%s' had an ambiguous response (%s); reconciling attempt %d",
                        pipeline_name, table_name, exc, attempts,
                    )
                return False

            wait_for_pipeline(
                p,
                self._get_credentials().progress_timeout,
                "seed ingress",
                poll_interval=_SEED_STATS_POLL_S,
                condition=push_or_reconcile,
            )
            logger.info("Pushed %d rows to '%s.%s'", len(data), pipeline_name, table_name)
        except Exception as exc:
            logger.error("Failed to push seed data to '%s.%s': %s", pipeline_name, table_name, exc)
            raise

        return ""

    @staticmethod
    def _is_ambiguous_ingress_failure(exc: Exception) -> bool:
        """True if an ingress POST failed without showing whether the pipeline received its rows."""
        import requests

        from feldera.rest.errors import FelderaCommunicationError, FelderaTimeoutError

        if isinstance(exc, FelderaAPIError):
            return exc.status_code in (502, 503, 504)
        return isinstance(
            exc,
            (
                requests.exceptions.Timeout,
                requests.exceptions.ConnectionError,
                FelderaCommunicationError,
                FelderaTimeoutError,
            ),
        )

    @available
    def stash_seed(
        self,
        pipeline_name: str,
        table_name: str,
        agate_table: agate.Table,
        column_types: dict | None = None,
    ) -> str:
        """
        Stash seed data for deferred push after pipeline deployment.

        Because ``create_or_replace`` clears pipeline storage, all seeds
        are collected first. After all tables are registered and the pipeline
        is deployed once, the stashed data is pushed via HTTP ingress.

        :param pipeline_name: The pipeline (schema) name.
        :param table_name: The seed table name.
        :param agate_table: The agate Table with seed data.
        :param column_types: Optional column type overrides from seed config.
        :return: An empty string.
        """
        _pipeline_state.stash_seed(pipeline_name, table_name, agate_table, column_types or {})
        return ""

    @available
    def prepare_safe_seed_reuse(self) -> str:
        _pipeline_state.reset()
        return ""

    @available
    def finalize_seeds(
        self,
        full_refresh: bool = False,
        udf_sql_path: str | None = None,
        udf_rust_path: str | None = None,
        udf_toml_path: str | None = None,
        spark_compat: bool | None = None,
        safe_seed_reuse: bool = False,
    ) -> str:
        """
        Deploy pipelines with pending seeds and push all stashed data,
        then update any pipelines with pending views.

        Called from the on-run-end hook in ``dbt_project.yml``. Handles
        both ``dbt seed`` (pending seeds) and ``dbt run`` (pending views)
        in a single entry point.

        For seeds: the default behavior replaces the pipeline and pushes all
        stashed data. With ``safe_seed_reuse``, matching running pipelines are
        retained and their seed rows are verified before reuse.

        For views: stops the existing pipeline, updates its SQL program
        with new view DDLs (preserving table data and connector offsets),
        recompiles, and restarts. On ``--full-refresh``, storage is cleared
        before restarting so all state is recomputed from scratch.

        No-ops if there are neither pending seeds nor pending views.

        :param full_refresh: Whether ``--full-refresh`` was passed to dbt.
        :param safe_seed_reuse: Reuse matching seed data without replacing the pipeline.
        :return: An empty string.
        """
        client = self._get_client()
        creds = self._get_credentials()

        udf_sql, udf_rust, udf_toml = self._read_udfs(udf_sql_path, udf_rust_path, udf_toml_path)

        create_only = getattr(creds, "pipeline_create_only", False)
        seed_input_mode = self.seed_input_mode()
        seed_pipelines = _pipeline_state.get_pending_seed_pipelines()
        for pipeline_name in seed_pipelines:
            logger.info("Finalizing seeds for pipeline '%s'", pipeline_name)

            if safe_seed_reuse and full_refresh:
                raise RuntimeError("Safe seed reuse does not permit --full-refresh; use a cold rebuild")
            existing = None
            if safe_seed_reuse and not create_only:
                try:
                    existing = Pipeline.get(pipeline_name, client)
                except FelderaAPIError as exc:
                    if exc.status_code != 404:
                        raise

            deployed = _pipeline_state.deploy(
                client,
                pipeline_name,
                compilation_profile=creds.compilation_profile,
                spark_compat=creds.spark_compat if spark_compat is None else spark_compat,
                workers=creds.workers,
                timeout=creds.progress_timeout,
                runtime_config=creds.runtime_config,
                start_mode=getattr(creds, "pipeline_start_mode", "running"),
                udf_sql=udf_sql,
                udf_rust=udf_rust,
                udf_toml=udf_toml,
                replace=not safe_seed_reuse and not create_only,
                create_only=create_only or (safe_seed_reuse and existing is None),
                require_existing=safe_seed_reuse and existing is not None,
            )

            for table_name, agate_table, column_types in _pipeline_state.pop_pending_seeds(pipeline_name):
                rows = self._convert_agate_rows(agate_table, column_types)
                if seed_input_mode == "file":
                    logger.info("Seed '%s.%s' registered as a finite private file input", pipeline_name, table_name)
                    continue
                stored = (
                    safe_seed_reuse and existing is not None and self._seed_rows_present(deployed, table_name, rows)
                )
                if rows and not stored and safe_seed_reuse and existing is not None:
                    self._wait_for_pending_ingress(deployed, table_name, creds.timeout)
                    stored = self._seed_rows_present(deployed, table_name, rows)
                if rows and not stored:
                    self.push_seed_data(pipeline_name, table_name, rows)
                    logger.info(
                        "Loaded %d seed rows into '%s.%s'",
                        len(rows),
                        pipeline_name,
                        table_name,
                    )
                if safe_seed_reuse:
                    self._verify_seed_rows(deployed, table_name, rows)

        view_pipelines = _pipeline_state.get_pipelines_with_views()
        for pipeline_name in view_pipelines:
            if pipeline_name in seed_pipelines:
                # Already deployed with seeds — views were included in assemble_program
                continue

            logger.info("Updating pipeline '%s' with views", pipeline_name)
            finalize = _pipeline_state.deploy if create_only else _pipeline_state.update_with_views
            finalize(
                client,
                pipeline_name,
                compilation_profile=creds.compilation_profile,
                spark_compat=creds.spark_compat if spark_compat is None else spark_compat,
                workers=creds.workers,
                timeout=creds.progress_timeout,
                **({"create_only": True} if create_only else {"full_refresh": full_refresh}),
                runtime_config=creds.runtime_config,
                start_mode=getattr(creds, "pipeline_start_mode", "running"),
                udf_sql=udf_sql,
                udf_rust=udf_rust,
                udf_toml=udf_toml,
            )

        return ""

    @staticmethod
    def _normalize_timestamp_precision(value: object, arrow_type) -> object:
        import pyarrow as pa

        if not isinstance(value, str) or not pa.types.is_timestamp(arrow_type):
            return value

        match = re.fullmatch(
            r"(?P<prefix>.*:\d{2}:\d{2})\.(?P<fraction>\d+)(?P<zone>Z|[+-]\d{2}(?::?\d{2})?)?",
            value,
        )
        if match is None:
            return value

        precision = {"s": 0, "ms": 3, "us": 6, "ns": 9}[arrow_type.unit]
        fraction = match.group("fraction")
        if len(fraction) <= precision:
            return value
        if any(digit != "0" for digit in fraction[precision:]):
            raise ValueError(f"Timestamp value {value!r} exceeds {arrow_type.unit} precision")

        zone = match.group("zone") or ""
        retained = fraction[:precision]
        return match.group("prefix") + (f".{retained}" if retained else "") + zone

    @staticmethod
    def _wait_for_pending_ingress(pipeline: Pipeline, table_name: str, timeout_s: float) -> None:
        """Wait until an earlier HTTP push into *table_name* is buffered nowhere and fully processed.

        An interrupted run can leave a seed push in flight; until the pipeline processes it the
        table reads empty and would be pushed a second time.
        """
        prefix = f"{table_name}.api-ingress-".casefold()
        deadline = time.monotonic() + timeout_s
        while True:
            stats = pipeline.stats()
            pending = any(
                (endpoint.endpoint_name or "").casefold().startswith(prefix)
                and ((endpoint.metrics.buffered_records or 0) if endpoint.metrics else 0)
                for endpoint in stats.inputs
            )
            if not pending:
                break
            if time.monotonic() >= deadline:
                raise TimeoutError(f"An earlier seed push into '{table_name}' is still pending")
            time.sleep(0.2)
        metrics = stats.global_metrics
        target = (metrics.total_input_records or 0) - (metrics.buffered_input_records or 0)
        while (pipeline.stats().global_metrics.total_completed_records or 0) < target:
            if time.monotonic() >= deadline:
                raise TimeoutError(f"An earlier seed push into '{table_name}' is still being processed")
            time.sleep(0.2)

    @staticmethod
    def _seed_rows_present(pipeline: Pipeline, table_name: str, expected_rows: list) -> bool:
        import pyarrow as pa
        import pyarrow.compute as pc

        quoted_table = '"' + table_name.replace('"', '""') + '"'
        actual = Counter()
        expected = None
        for batch in pipeline.query_arrow(f"SELECT * FROM {quoted_table}"):
            if expected is None:
                names = {name.casefold(): name for name in expected_rows[0]} if expected_rows else {}
                if expected_rows and len(names) != len(expected_rows[0]):
                    raise RuntimeError(f"Ambiguous seed column names in '{table_name}'")
                if expected_rows and set(names) != {field.name.casefold() for field in batch.schema}:
                    raise RuntimeError(f"Seed schema differs for '{table_name}'; a cold rebuild is required")
                expected = Counter()
                for row in expected_rows:
                    values = tuple(
                        pc.cast(
                            pa.scalar(
                                FelderaAdapter._normalize_timestamp_precision(
                                    row[names[field.name.casefold()]], field.type
                                )
                            ),
                            field.type,
                            safe=True,
                        ).as_py()
                        for field in batch.schema
                    )
                    expected[values] += 1
            for row in batch.to_pylist():
                actual[tuple(row[field.name] for field in batch.schema)] += 1

        if expected_rows and expected is None:
            return False
        if expected_rows and not actual:
            return False
        if actual != (expected or Counter()):
            raise RuntimeError(f"Seed data differs for '{table_name}'; a cold rebuild is required")
        return True

    @staticmethod
    def _verify_seed_rows(pipeline: Pipeline, table_name: str, expected_rows: list) -> None:
        if not FelderaAdapter._seed_rows_present(pipeline, table_name, expected_rows):
            raise RuntimeError(f"Seed data differs for '{table_name}'; a cold rebuild is required")

    @available
    def run_isolated_unit_test(
        self, sql, expected_rows, expected_sql, render_expected, udf_sql_path, udf_rust_path, udf_toml_path
    ):
        from dbt.adapters.feldera.isolated_unit import run_unit_test

        udf_sql, udf_rust, udf_toml = self._read_udfs(udf_sql_path, udf_rust_path, udf_toml_path)
        credentials = self._get_credentials()
        return run_unit_test(
            self._get_client(),
            sql,
            expected_rows,
            expected_sql,
            render_expected,
            udf_sql,
            udf_rust,
            udf_toml,
            credentials.progress_timeout,
            runtime_config=credentials.runtime_config,
        )

    def _read_udfs(self, sql_path: str | None, rust_path: str | None, toml_path: str | None) -> tuple[str, str, str]:
        def read_file(path: str | None) -> str:
            return (Path(self.config.project_root) / path).read_bytes().decode("utf-8") if path else ""

        return read_file(sql_path), read_file(rust_path), read_file(toml_path)

    @classmethod
    def _convert_agate_rows(cls, agate_table: agate.Table, column_types: dict | None = None) -> list:
        """
        Convert agate table rows to JSON-serializable dicts for HTTP ingress:

        1. Encode inferred or explicitly configured floating-point columns as
           JSON numbers. Use explicit overrides for other typed conversions.

        2. Apply the caster.  On failure, fall through to step 3.

        3. Auto-convert based on Python type:
           - ``Decimal`` (NaN/Inf) → ``None``
           - ``Decimal`` (integer) → ``int``
           - ``Decimal`` (fractional) → ``str`` (exact representation)
           - ``bool`` → ``bool``
           - date/time → ISO 8601 string
           - everything else → ``str``

        :param agate_table: The agate Table.
        :param column_types: Optional dict mapping column name to SQL type string.
        :return: A list of dicts with properly-typed values.
        """
        from dbt.adapters.feldera.sqlglot_parser import parser

        column_types = column_types or {}
        column_names = agate_table.column_names

        def _cast_boolean(value):
            if isinstance(value, str):
                normalized = value.strip().lower()
                if normalized in ("true", "t", "yes", "y", "1"):
                    return True
                if normalized in ("false", "f", "no", "n", "0"):
                    return False
                return None
            return bool(value) if value is not None else None

        def _make_caster(sql_type: str):
            upper = parser.sql_type_base_name(sql_type)
            if upper in _INT_TYPES:
                return lambda v: int(v) if v is not None else None
            if upper in _DECIMAL_TYPES:
                # Preserve exact representation as string for JSON ingress.
                return lambda v: str(v) if v is not None else None
            if upper in _BOOL_TYPES:
                return _cast_boolean
            # Everything else — convert to string
            return lambda v: str(v) if v is not None else None

        casters = {}
        float_columns = set()
        for i, col_name in enumerate(column_names):
            sql_type = column_types.get(col_name)
            inferred_type = sql_type or cls.convert_type(agate_table, i)
            if inferred_type and parser.sql_type_base_name(inferred_type) in _FLOAT_TYPES:
                float_columns.add(col_name)
                continue
            if sql_type:
                casters[col_name] = _make_caster(sql_type)

        rows = []
        for row in agate_table.rows:
            row_dict = {}
            for i, col_name in enumerate(column_names):
                value = row[i]
                if value is None:
                    row_dict[col_name] = None
                    continue

                if col_name in float_columns:
                    if isinstance(value, Decimal) and not value.is_finite():
                        row_dict[col_name] = None
                        continue
                    converted = float(value)
                    if not math.isfinite(converted):
                        raise ValueError(f"Non-finite floating point value for seed column '{col_name}'")
                    row_dict[col_name] = converted
                    continue

                caster = casters.get(col_name)
                if caster is not None:
                    try:
                        row_dict[col_name] = caster(value)
                        continue
                    except (ValueError, TypeError) as exc:
                        logger.warning(
                            "Cast failed for column '%s' value '%r' with type override: %s",
                            col_name,
                            value,
                            exc,
                        )

                # Fallback: auto-convert based on Python type
                if isinstance(value, Decimal):
                    if value.is_nan() or value.is_infinite():
                        row_dict[col_name] = None
                    elif value == int(value):
                        row_dict[col_name] = int(value)
                    else:
                        # Preserve exact decimal representation as string.
                        row_dict[col_name] = str(value)
                elif isinstance(value, bool):
                    row_dict[col_name] = value
                elif hasattr(value, "isoformat"):
                    row_dict[col_name] = value.isoformat()
                else:
                    row_dict[col_name] = str(value)
            rows.append(row_dict)

        return rows

    @available
    def load_seed_from_agate(self, pipeline_name: str, table_name: str, agate_table: agate.Table) -> str:
        """
        Push seed data from an agate table into a running pipeline via HTTP ingress.

        Handles type conversion from agate's Python types (Decimal, datetime, etc.)
        to JSON-serializable values that Feldera can ingest.

        :param pipeline_name: The pipeline name.
        :param table_name: The target table name.
        :param agate_table: The agate Table with seed data.
        :return: An empty string.
        """
        rows = self._convert_agate_rows(agate_table)

        if rows:
            self.push_seed_data(pipeline_name, table_name, rows)
            logger.info("Loaded %d seed rows into '%s.%s'", len(rows), pipeline_name, table_name)

        return ""

    @available
    def get_pipeline_state_manager(self) -> PipelineStateManager:
        """
        Return the global pipeline state manager.

        Used by materializations that need direct access to pipeline state.

        :return: The PipelineStateManager singleton.
        """
        return _pipeline_state

    @available
    def get_seed_column_types(self, model: dict) -> str:
        """
        Build a column-definition string for a seed's CREATE TABLE.

        Reads the agate table from the seed's ``agate_table`` attribute and
        maps Python types to Feldera SQL types.

        :param model: The dbt model (seed) node.
        :return: A comma-separated column definition string.
        """
        agate_table = model.get("agate_table")
        if agate_table is None:
            logger.warning("Seed model has no agate_table; using generic VARCHAR columns")
            return ""

        col_defs = []
        for col_name, col_type in zip(agate_table.column_names, agate_table.column_types):
            sql_type = self._agate_type_to_feldera(col_type)
            col_defs.append(f'"{col_name}" {sql_type}')

        return ", ".join(col_defs)

    @staticmethod
    def _agate_type_to_feldera(agate_type: object) -> str:
        """
        Map an agate column type to a Feldera SQL type.

        :param agate_type: The agate type object.
        :return: The Feldera SQL type string.
        """
        type_name = type(agate_type).__name__
        mapping = {
            "Text": "VARCHAR",
            "Number": "DECIMAL",
            "Boolean": "BOOLEAN",
            "Date": "DATE",
            "DateTime": "TIMESTAMP",
        }
        return mapping.get(type_name, "VARCHAR")
