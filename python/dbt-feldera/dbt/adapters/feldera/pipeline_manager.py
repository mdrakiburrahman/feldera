import logging
import threading
from graphlib import CycleError, TopologicalSorter
from typing import Any, Dict, List, Optional, Tuple

import agate

from dbt.adapters.feldera.progress import wait_for_pipeline
from feldera.enums import CompilationProfile, PipelineStatus
from feldera.pipeline import Pipeline
from feldera.pipeline_builder import PipelineBuilder
from feldera.rest.errors import FelderaAPIError
from feldera.rest.feldera_client import FelderaClient
from feldera.runtime_config import RuntimeConfig

logger = logging.getLogger(__name__)

_RUNTIME_DEFAULTS = {
    "hosts": 1,
    "storage": True,
    "fault_tolerance": {"model": "none"},
    "cpu_profiler": True,
    "tracing": False,
    "tracing_endpoint_jaeger": "127.0.0.1:6831",
    "min_batch_size_records": 0,
    "resources": {},
    "pin_cpus": [],
    "checkpoint_during_suspend": True,
    "env": {},
    "dev_tweaks": {},
}
_OPTIONAL_RUNTIME_FIELDS = {
    "max_rss",
    "datafusion_memory",
    "max_buffering_delay",
    "clock_resolution",
    "clock_timezone_offset",
    "provisioning_timeout",
    "max_parallel_connector_init",
    "init_containers",
    "http_workers",
    "io_workers",
    "logging",
    "pipeline_template_configmap",
}


def _normalize_runtime_config(config: dict[str, Any]) -> dict[str, Any]:
    result = {**_RUNTIME_DEFAULTS, **config}
    for key in _OPTIONAL_RUNTIME_FIELDS:
        if result.get(key) is None:
            result.pop(key, None)

    resources = result["resources"]
    if isinstance(resources, dict):
        result["resources"] = {key: value for key, value in resources.items() if value is not None}

    storage = result["storage"]
    if storage is True:
        storage = {}
    elif storage is False:
        storage = None
    if isinstance(storage, dict):
        storage = {
            "backend": {"name": "default"},
            "compression": "default",
            "compression_level": None,
            **storage,
        }
    result["storage"] = storage

    if result["fault_tolerance"] is None:
        result["fault_tolerance"] = {"model": "none"}
    elif isinstance(result["fault_tolerance"], dict) and "fault_tolerance" in config:
        result["fault_tolerance"] = {"model": "exactly_once", **result["fault_tolerance"]}
    return result


class PipelineStateManager:
    """
    Manages the mapping between dbt models and Feldera pipeline SQL.

    Thread-safe: dbt runs models in parallel, so all state mutations
    are protected by a mutex.

    This class collects individual table/view DDL statements from dbt models
    and assembles them into a complete pipeline SQL program for deployment.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._tables: Dict[str, Dict[str, str]] = {}
        """``{pipeline_name: {table_name: CREATE TABLE DDL}}``"""
        self._views: Dict[str, Dict[str, str]] = {}
        """``{pipeline_name: {view_name: CREATE VIEW DDL}}``"""
        self._deployed_sql: Dict[str, str] = {}
        """``{pipeline_name: last_deployed_sql_program}``"""
        self._pipelines: Dict[str, Pipeline] = {}
        """``{pipeline_name: Pipeline SDK object}``"""
        self._pending_seeds: Dict[str, List[Tuple[str, agate.Table, dict]]] = {}
        """``{pipeline_name: [(table_name, agate_table, {col: sql_type})]}``"""

    def reset(self) -> None:
        with self._lock:
            self._tables.clear()
            self._views.clear()
            self._deployed_sql.clear()
            self._pipelines.clear()
            self._pending_seeds.clear()

    def register_table(self, pipeline: str, name: str, ddl: str) -> None:
        """
        Register a CREATE TABLE statement for a pipeline.

        Raises :class:`ValueError` if a table with the same name is already
        registered for this pipeline.  Feldera's SQL compiler also rejects
        duplicate table names (``Duplicate declaration``), so catching
        duplicates here gives a clearer error earlier.

        :param pipeline: The pipeline (schema) name.
        :param name: The table name.
        :param ddl: The full CREATE TABLE DDL statement.
        :raises ValueError: If a table with *name* is already registered.
        """
        with self._lock:
            existing = self._tables.get(pipeline, {})
            if name in existing:
                raise ValueError(f"Table '{name}' is already registered in the pipeline: '{pipeline}'. ")
            self._tables.setdefault(pipeline, {})[name] = ddl
            logger.debug("Registered table '%s' in pipeline '%s'", name, pipeline)

    def register_view(self, pipeline: str, name: str, ddl: str) -> None:
        """
        Register a CREATE VIEW statement for a pipeline.

        :param pipeline: The pipeline (schema) name.
        :param name: The view name.
        :param ddl: The full CREATE VIEW DDL statement.
        """
        with self._lock:
            self._views.setdefault(pipeline, {})[name] = ddl
            logger.debug("Registered view '%s' in pipeline '%s'", name, pipeline)

    def remove_table_if_exists(self, pipeline: str, name: str) -> None:
        """
        Remove a table from the pipeline state if it exists.

        No-op when the table is not registered.

        :param pipeline: The pipeline (schema) name.
        :param name: The table name to remove.
        """
        with self._lock:
            if pipeline in self._tables:
                self._tables[pipeline].pop(name, None)

    def remove_view_if_exists(self, pipeline: str, name: str) -> None:
        """
        Remove a view from the pipeline state if it exists.

        No-op when the view is not registered.

        :param pipeline: The pipeline (schema) name.
        :param name: The view name to remove.
        """
        with self._lock:
            if pipeline in self._views:
                self._views[pipeline].pop(name, None)

    def get_tables(self, pipeline: str) -> Dict[str, str]:
        """
        Return a copy of all registered tables for a pipeline.

        :param pipeline: The pipeline (schema) name.
        :return: A dict mapping table name (``str``) to ``CREATE TABLE``
            DDL string (``str``). Empty dict if the pipeline has no tables.
        """
        with self._lock:
            return dict(self._tables.get(pipeline, {}))

    def get_views(self, pipeline: str) -> Dict[str, str]:
        """
        Return a copy of all registered views for a pipeline.

        :param pipeline: The pipeline (schema) name.
        :return: A dict mapping view name (``str``) to ``CREATE VIEW``
            DDL string (``str``). Empty dict if the pipeline has no views.
        """
        with self._lock:
            return dict(self._views.get(pipeline, {}))

    def assemble_program(self, pipeline: str) -> str:
        """
        Assemble all registered tables and views into a pipeline SQL program.

        Tables are emitted first (inputs), then views (transforms).
        Views are emitted in dependency order, with stable ordering among
        independent relations regardless of materialization completion order.

        :param pipeline: The pipeline (schema) name.
        :return: The assembled SQL program string.
        """
        with self._lock:
            return "\n\n".join(
                self._ordered_ddls(
                    list(self._tables.get(pipeline, {}).values()),
                    list(self._views.get(pipeline, {}).values()),
                )
            )

    @staticmethod
    def _ordered_ddls(table_ddls: List[str], view_ddls: List[str]) -> List[str]:
        import sqlglot
        from sqlglot import exp
        from sqlglot.optimizer.scope import traverse_scope

        from dbt.adapters.feldera.sqlglot_parser import FelderaDependencyDialect, parser

        tables = sorted(table_ddls)
        views = {}
        dependencies = {}
        for ddl in view_ddls:
            statement = sqlglot.parse_one(parser._split_statements(ddl)[0], dialect=FelderaDependencyDialect)
            if not isinstance(statement, exp.Create) or not isinstance(statement.this, exp.Table):
                raise RuntimeError("Cannot determine dependencies of a registered view")
            name = parser._normalize_identifier(statement.this)
            if name in views:
                raise RuntimeError("Duplicate registered view identifier")
            views[name] = ddl
            dependencies[name] = {
                parser._normalize_identifier(source)
                for scope in traverse_scope(statement.expression)
                for source in scope.sources.values()
                if isinstance(source, exp.Table)
            }
        graph = TopologicalSorter({name: deps.intersection(views) for name, deps in dependencies.items()})
        try:
            graph.prepare()
        except CycleError as exc:
            raise RuntimeError("Registered views contain a dependency cycle") from exc
        ordered = list(tables)
        while graph.is_active():
            ready = sorted(graph.get_ready())
            ordered.extend(views[name] for name in ready)
            graph.done(*ready)
        return [ddl.rstrip().rstrip(";") + ";" for ddl in ordered]

    def has_sql_changed(self, pipeline: str) -> bool:
        """
        Check if the assembled SQL differs from the last deployed version.

        :param pipeline: The pipeline (schema) name.
        :return: True if the SQL has changed or was never deployed.
        """
        with self._lock:
            current = self.assemble_program(pipeline)
            return current != self._deployed_sql.get(pipeline, "")

    def stash_seed(
        self,
        pipeline: str,
        table_name: str,
        agate_table: agate.Table,
        column_types: dict | None = None,
    ) -> None:
        """
        Stash seed data for deferred ingestion after pipeline deployment.

        Seeds cannot be pushed until the pipeline is compiled and running.
        Since ``create_or_replace`` clears pipeline storage, we collect
        all seed data first, deploy once, then push everything.

        :param pipeline: The pipeline (schema) name.
        :param table_name: The seed table name.
        :param agate_table: The agate Table containing seed data.
        :param column_types: Optional column type overrides from seed config.
        """
        with self._lock:
            self._pending_seeds.setdefault(pipeline, []).append((table_name, agate_table, column_types or {}))
            logger.debug("Stashed seed '%s' for pipeline '%s'", table_name, pipeline)

    def has_pending_seeds(self, pipeline: str) -> bool:
        """
        Check if there are stashed seeds awaiting deployment.

        :param pipeline: The pipeline (schema) name.
        :return: True if there are pending seeds.
        """
        with self._lock:
            return bool(self._pending_seeds.get(pipeline))

    def get_pending_seed_pipelines(self) -> List[str]:
        """
        Return all pipeline names that have pending seeds.

        :return: A list of pipeline names with stashed seed data.
        """
        with self._lock:
            return [p for p, seeds in self._pending_seeds.items() if seeds]

    def pop_pending_seeds(self, pipeline: str) -> List[Tuple[str, agate.Table, dict]]:
        """
        Pop and return all pending seeds for a pipeline.

        :param pipeline: The pipeline (schema) name.
        :return: A list of ``(table_name, agate_table, column_types)`` tuples
            where *column_types* maps column name → SQL type string override.
            Returns an empty list if no seeds are pending.
        """
        with self._lock:
            return self._pending_seeds.pop(pipeline, [])

    def deploy(
        self,
        client: FelderaClient,
        pipeline: str,
        compilation_profile: str = "dev",
        workers: int = 4,
        timeout: int = 300,
        runtime_config: Optional[dict[str, Any]] = None,
        udf_sql: str = "",
        udf_rust: str = "",
        udf_toml: str = "",
        replace: bool = False,
        spark_compat: bool = False,
        create_only: bool = False,
        require_existing: bool = False,
        start_mode: str = "running",
    ) -> Pipeline:
        """
        Deploy the assembled pipeline to Feldera.

        Creates or replaces the pipeline with the current SQL program, waits
        for compilation to succeed, and starts the pipeline.  After
        ``create_or_replace`` the pipeline is in a stopped state with storage
        cleared, so ``start()`` brings it up from a clean slate.

        :param client: The Feldera REST client.
        :param pipeline: The pipeline (schema) name.
        :param compilation_profile: The compilation profile to use.
        :param workers: Number of worker threads for the pipeline.
        :param timeout: Compilation timeout in seconds.
        :param create_only: Create the pipeline without replacing an existing one.
        :param require_existing: Fail unless an identical running pipeline exists.
        :return: The deployed Pipeline object.
        """
        if start_mode not in ("running", "accepted"):
            raise ValueError("pipeline_start_mode must be 'running' or 'accepted'")

        with self._lock:
            sql = "\n\n".join(part for part in (udf_sql.strip(), self.assemble_program(pipeline)) if part)
            if not sql.strip():
                raise RuntimeError(f"Pipeline '{pipeline}' has no tables or views registered")

            logger.info("Deploying pipeline '%s' (%d chars of SQL)", pipeline, len(sql))

            profile = CompilationProfile.DEV
            if compilation_profile == "optimized":
                profile = CompilationProfile.OPTIMIZED
            elif compilation_profile == "unoptimized":
                profile = CompilationProfile.UNOPTIMIZED

            config = dict(runtime_config or {})
            config.setdefault("workers", workers)

            if not replace and not create_only:
                try:
                    existing = Pipeline.get(pipeline, client)
                except FelderaAPIError as exc:
                    if exc.status_code != 404:
                        raise
                    if require_existing:
                        raise RuntimeError(f"Pipeline '{pipeline}' disappeared before seed verification") from exc
                else:
                    comparisons = {
                        "status": existing.status() == PipelineStatus.RUNNING,
                        "program_code": existing.program_code() == sql,
                        "udf_rust": existing.udf_rust() == udf_rust,
                        "udf_toml": existing.udf_toml() == udf_toml,
                        "runtime_config": _normalize_runtime_config(vars(existing.runtime_config()))
                        == _normalize_runtime_config(config),
                        "compilation_profile": existing.program_config().get("profile") == compilation_profile,
                        "spark_compat": existing.program_config().get("spark_compat", False) == spark_compat,
                    }
                    differing_fields = [field for field, matches in comparisons.items() if not matches]
                    if not differing_fields:
                        self._deployed_sql[pipeline] = sql
                        self._pipelines[pipeline] = existing
                        return existing
                    if require_existing:
                        raise RuntimeError(
                            f"Pipeline '{pipeline}' differs in {', '.join(differing_fields)}; "
                            "a cold rebuild is required"
                        )

            builder = PipelineBuilder(
                client,
                name=pipeline,
                sql=sql,
                compilation_profile=profile,
                **({"spark_compat": True} if spark_compat else {}),
                runtime_config=RuntimeConfig.from_dict(config),
                udf_rust=udf_rust,
                udf_toml=udf_toml,
            )

            p = builder.create(wait=False) if create_only else builder.create_or_replace(wait=False)
            self._wait_for_compilation(p, timeout)
            logger.info("Pipeline '%s' compiled successfully, starting...", pipeline)

            p = self._start_pipeline(
                client=client,
                name=pipeline,
                pipeline=p,
                timeout=timeout,
                start_mode=start_mode,
                sql=sql,
                udf_rust=udf_rust,
                udf_toml=udf_toml,
                runtime_config=config,
                compilation_profile=compilation_profile,
                spark_compat=spark_compat,
            )

            self._deployed_sql[pipeline] = sql
            self._pipelines[pipeline] = p
            return p

    def update_with_views(
        self,
        client: FelderaClient,
        pipeline: str,
        compilation_profile: str = "dev",
        workers: int = 4,
        timeout: int = 300,
        full_refresh: bool = False,
        runtime_config: Optional[dict[str, Any]] = None,
        udf_sql: str = "",
        udf_rust: str = "",
        udf_toml: str = "",
        spark_compat: bool = False,
        start_mode: str = "running",
    ) -> Pipeline:
        """
        Update and redeploy an existing pipeline with new views.

        Preserves table data and connector offsets unless *full_refresh* is
        set.  Unlike :meth:`deploy`, this does **not** call
        ``create_or_replace``. The full lifecycle is:

        1. Stops the pipeline if running, via ``force=True``.
        2. Fetches the existing SQL and extracts table DDLs.
        3. Replaces existing view DDLs with newly registered ones.
        4. Optionally clears storage (on ``--full-refresh``).
        5. Recompiles via ``modify(sql=...)``.
        6. Starts the pipeline.

        The pipeline can be in any state. Running pipelines are
        force-stopped before modification. If the pipeline does not
        exist, it is deployed first.

        :param client: The Feldera REST client.
        :param pipeline: The pipeline (schema) name.
        :param compilation_profile: The compilation profile to use.
        :param workers: Number of worker threads for the pipeline.
        :param timeout: Compilation timeout in seconds.
        :param full_refresh: If True, clear all pipeline storage before
            restarting so state is recomputed from scratch.
        :return: The updated Pipeline object.
        """
        if start_mode not in ("running", "accepted"):
            raise ValueError("pipeline_start_mode must be 'running' or 'accepted'")

        with self._lock:
            local_views = self._views.get(pipeline, {})
            if not local_views:
                p = self.get_pipeline(client, pipeline)
                if p is not None:
                    return p
                raise RuntimeError(f"Pipeline '{pipeline}' has no views and does not exist")

            # Fetch existing pipeline SQL (contains table DDLs from dbt seed)
            try:
                p = Pipeline.get(pipeline, client)
                existing_sql = p.program_code()
            except FelderaAPIError as exc:
                if exc.status_code != 404:
                    raise
                # Pipeline doesn't exist yet — fall back to full deploy
                logger.info("Pipeline '%s' not found, falling back to full deploy", pipeline)
                return self.deploy(
                    client,
                    pipeline,
                    compilation_profile,
                    workers,
                    timeout,
                    runtime_config,
                    udf_sql,
                    udf_rust,
                    udf_toml,
                    spark_compat=spark_compat,
                    start_mode=start_mode,
                )

            # Extract only CREATE TABLE statements from existing SQL
            # (discard existing CREATE VIEW statements to avoid duplicates)
            table_parts = self._extract_table_ddls(existing_sql)

            # Include locally registered tables not already in the
            # existing pipeline
            local_tables = self._tables.get(pipeline, {})
            if local_tables:
                local_names = self._extract_table_names(list(local_tables.values()))
                table_parts = [
                    ddl for ddl in table_parts if not self._extract_table_names([ddl]).intersection(local_names)
                ]
                for name, ddl in local_tables.items():
                    table_parts.append(ddl.rstrip().rstrip(";") + ";")

            # Combine existing tables with new views
            full_sql = "\n\n".join(
                ([udf_sql.strip()] if udf_sql.strip() else [])
                + self._ordered_ddls(table_parts, list(local_views.values()))
            )
            config = dict(runtime_config or {})
            config.setdefault("workers", workers)
            program_config = dict(p.program_config())
            config_unchanged = _normalize_runtime_config(vars(p.runtime_config())) == _normalize_runtime_config(config)
            if (
                not full_refresh
                and p.status() == PipelineStatus.RUNNING
                and existing_sql == full_sql
                and p.udf_rust() == udf_rust
                and p.udf_toml() == udf_toml
                and config_unchanged
                and program_config.get("profile") == compilation_profile
                and program_config.get("spark_compat", False) == spark_compat
            ):
                self._deployed_sql[pipeline] = full_sql
                self._pipelines[pipeline] = p
                return p

            logger.info(
                "Updating pipeline '%s' with %d views (%d chars total SQL)",
                pipeline,
                len(local_views),
                len(full_sql),
            )

            # Stop the pipeline before modifying its SQL
            if p.status() != PipelineStatus.STOPPED:
                p.stop(force=True)

            # On full-refresh, clear all stored state so the pipeline
            # recomputes everything from scratch when restarted.
            if full_refresh:
                p.clear_storage()
                logger.info("Cleared storage for pipeline '%s' (full-refresh)", pipeline)

            # Update SQL and wait for recompilation
            program_config["profile"] = compilation_profile
            program_config["spark_compat"] = spark_compat
            p.modify(
                sql=full_sql,
                udf_rust=udf_rust,
                udf_toml=udf_toml,
                runtime_config=config,
                program_config=program_config,
            )
            self._wait_for_compilation(p, timeout)

            logger.info("Pipeline '%s' recompiled with views, starting...", pipeline)

            p = self._start_pipeline(
                client=client,
                name=pipeline,
                pipeline=p,
                timeout=timeout,
                start_mode=start_mode,
                sql=full_sql,
                udf_rust=udf_rust,
                udf_toml=udf_toml,
                runtime_config=config,
                compilation_profile=compilation_profile,
                spark_compat=spark_compat,
            )

            self._deployed_sql[pipeline] = full_sql
            self._pipelines[pipeline] = p
            return p

    @staticmethod
    def _extract_table_ddls(sql: str) -> List[str]:
        """
        Extract CREATE TABLE statements from a pipeline SQL program.

        Returns only ``CREATE TABLE`` DDL strings.

        :param sql: The full pipeline SQL program.
        :return: A list of CREATE TABLE DDL strings (with trailing semicolons).
        """
        from dbt.adapters.feldera.sqlglot_parser import parser

        return parser.extract_table_ddls(sql)

    @staticmethod
    def _extract_table_names(table_ddls: List[str]) -> set:
        """
        Extract table names from a list of CREATE TABLE DDL statements.

        Quoted identifiers preserve their original case; unquoted
        identifiers are lowercased (SQL standard).

        :param table_ddls: List of DDL strings (e.g., ``CREATE TABLE "foo" (...);``).
        :return: A set of table names (case-sensitive for quoted, lowercase for unquoted).
        """
        from dbt.adapters.feldera.sqlglot_parser import parser

        return parser.extract_table_names(table_ddls)

    @staticmethod
    def _start_pipeline(
        client: FelderaClient,
        name: str,
        pipeline: Pipeline,
        timeout: int,
        start_mode: str,
        sql: str,
        udf_rust: str,
        udf_toml: str,
        runtime_config: dict[str, Any],
        compilation_profile: str,
        spark_compat: bool,
    ) -> Pipeline:
        if start_mode not in ("running", "accepted"):
            raise ValueError("pipeline_start_mode must be 'running' or 'accepted'")

        pipeline.start(wait=False)
        if start_mode == "running":
            wait_for_pipeline(pipeline, timeout, "running")
            logger.info("Pipeline '%s' is running", name)
            return pipeline

        accepted = Pipeline.get(name, client)
        program_config = accepted.program_config()
        comparisons = {
            "program_code": accepted.program_code() == sql,
            "udf_rust": accepted.udf_rust() == udf_rust,
            "udf_toml": accepted.udf_toml() == udf_toml,
            "runtime_config": _normalize_runtime_config(vars(accepted.runtime_config()))
            == _normalize_runtime_config(runtime_config),
            "compilation_profile": program_config.get("profile") == compilation_profile,
            "spark_compat": program_config.get("spark_compat", False) == spark_compat,
        }
        differing_fields = [field for field, matches in comparisons.items() if not matches]
        if differing_fields:
            raise RuntimeError(
                f"Pipeline '{name}' start was accepted for a different revision: {', '.join(differing_fields)}"
            )
        logger.info("Pipeline '%s' start accepted for the compiled revision; startup continues asynchronously", name)
        return accepted

    @staticmethod
    def _wait_for_compilation(
        pipeline: Pipeline,
        timeout: int,
        poll_interval: float = 1.0,
    ) -> None:
        wait_for_pipeline(pipeline, timeout, "compilation", poll_interval=poll_interval)

    def has_pending_views(self) -> bool:
        """
        Check if there are locally registered views not yet deployed.

        :return: True if any pipeline has registered views.
        """
        with self._lock:
            return any(bool(views) for views in self._views.values())

    def get_pipelines_with_views(self) -> List[str]:
        """
        Return pipeline names that have locally registered views.

        :return: A list of pipeline names.
        """
        with self._lock:
            return [p for p, views in self._views.items() if views]

    def stop(self, client: FelderaClient, pipeline: str) -> None:
        """
        Stop a running pipeline.

        :param client: The Feldera REST client.
        :param pipeline: The pipeline (schema) name.
        """
        with self._lock:
            if pipeline in self._pipelines:
                try:
                    self._pipelines[pipeline].stop(force=True)
                    logger.info("Pipeline '%s' stopped", pipeline)
                except Exception as exc:
                    logger.warning("Failed to stop pipeline '%s': %s", pipeline, exc)
            else:
                try:
                    p = Pipeline.get(pipeline, client)
                    p.stop(force=True)
                    logger.info("Pipeline '%s' stopped", pipeline)
                except FelderaAPIError:
                    logger.debug("Pipeline '%s' not found, nothing to stop", pipeline)

    def clear_storage(self, client: FelderaClient, pipeline: str) -> None:
        """
        Clear the storage of a pipeline, forcing full recomputation on next start.

        :param client: The Feldera REST client.
        :param pipeline: The pipeline (schema) name.
        """
        with self._lock:
            try:
                p = Pipeline.get(pipeline, client)
                p.clear_storage()
                logger.info("Storage cleared for pipeline '%s'", pipeline)
            except FelderaAPIError:
                logger.debug("Pipeline '%s' not found, nothing to clear", pipeline)

    def get_pipeline(self, client: FelderaClient, pipeline: str) -> Optional[Pipeline]:
        """
        Retrieve a pipeline by name.

        :param client: The Feldera REST client.
        :param pipeline: The pipeline (schema) name.
        :return: The Pipeline object, or None if not found.
        """
        with self._lock:
            if pipeline in self._pipelines:
                return self._pipelines[pipeline]
            try:
                p = Pipeline.get(pipeline, client)
                self._pipelines[pipeline] = p
                return p
            except FelderaAPIError:
                return None
