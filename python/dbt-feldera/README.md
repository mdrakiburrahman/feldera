# dbt-feldera

The [dbt](https://www.getdbt.com/) adapter for
[Feldera](https://www.feldera.com/).

**[dbt](https://www.getdbt.com/)** enables data analysts and engineers to
transform their data using the same practices that software engineers use to
build applications.

**[Feldera](https://www.feldera.com/)** is a streaming SQL engine powered by
the DBSP incremental computation engine. It automatically incrementalizes
_every_ SQL query without watermarks, scans, or `MERGE`. When input data
changes, only affected output rows are recomputed.

> [!IMPORTANT]
> **This adapter deploys
> [continuous pipelines](https://docs.feldera.com/pipelines), not
> [ad-hoc queries](https://docs.feldera.com/sql/ad-hoc).**
>
> Feldera supports two modes of query execution:
>
> - **Continuous pipelines** compile SQL into an incremental dataflow that runs
>   indefinitely, processing every input change as it arrives in near real-time.
> - **Ad-hoc queries** are one-shot batch queries executed by
>   [DataFusion](https://datafusion.apache.org/) against the state of
>   [materialized tables and views](https://docs.feldera.com/sql/materialized).
>   They exist primarily for development and debugging.
>
> When you run `dbt run`, this adapter assembles your models into a Feldera
> pipeline program, compiles it, and **starts a continuously running pipeline**.
> The pipeline keeps processing input changes and updating outputs until it is
> explicitly stopped. This differs from typical batch-oriented dbt adapters where `dbt run` executes
> a query once, processes a batch of data and exits.

## Key features

- **Automatic incremental view maintenance (IVM)** — Feldera's DBSP engine
  incrementalizes any SQL query out of the box. No manual merge logic or
  watermark tuning required.
- **Continuous pipeline deployment** — `dbt run` compiles and starts a
  long-running Feldera pipeline; it does not execute one-shot queries.
- **Connector integration** — attach Kafka, Delta Lake, S3, and HTTP
  connectors directly to models via configuration.
- **Easy setup** — pure Python adapter with no ODBC driver needed.

## Installation

```bash
pip install dbt-feldera
```

or with [uv](https://docs.astral.sh/uv/):

```bash
uv add dbt-feldera
```

Requires Python 3.10+ and dbt-core ~1.9.

## Configuration

Add a Feldera target to your `profiles.yml`:

```yaml
my_project:
  target: dev
  outputs:
    dev:
      type: feldera
      host: "http://localhost:8080"
      api_key: "apikey:..."          # optional — for authenticated instances
      database: "default"
      schema: "my_pipeline"          # maps to the Feldera pipeline name
      compilation_profile: dev       # dev | unoptimized | optimized
      workers: 4
      no_progress_timeout: 3600     # seconds without observable pipeline progress
      pipeline_start_mode: accepted # accepted | running; default: running
      seed_input_mode: file         # file | http; default: http
      seed_input_writer_root: target/seed-files
      seed_input_runtime_root: /feldera-seeds
```

`no_progress_timeout` defaults to 3600 seconds. The legacy `timeout` setting
remains supported as a fallback when `no_progress_timeout` is not set.
This window also governs seed ingress retries and completion. Ambiguous ingress
responses are reconciled against HTTP input counters before resubmission;
partial delivery or a pipeline restart requires a cold rebuild. Seed pushes
wait for active bootstrap/commit work to finish. The ingress proxy's 30-second
request timeout is server-side and is not extended by this adapter.

### Create-only fresh builds

Set `pipeline_create_only: true` in the Feldera profile for an explicitly fresh
build with a new pipeline name. Default: `false`. Both seed and view finalization
use the SDK's create-only POST, independently of `feldera_safe_seed_reuse`.
Seed DDL, file contents, UDFs, and program assembly are unchanged.

An existing name or a failed/uncertain create raises an error; the adapter never
falls back to replacement, update, stop, or storage clearing. Do not retry an
uncertain create as an update: inspect it separately before another fresh build.
A confirmed creation retains the configured `pipeline_start_mode` and compilation
checks. This mode does not prove recovery or seed completion. Use it instead of
`--full-refresh`; explicit stop, truncate, and delete requests are refused.
Normal behavior is unchanged
when the setting is off.

### Accepted startup and private file seeds

`pipeline_start_mode: accepted` returns after compilation succeeds, the start
request is accepted, and a fresh pipeline read confirms the requested SQL,
UDFs, runtime settings, and compilation profile. It does not wait for the
pipeline to reach `RUNNING` or finish its initial backfill. Compilation and
rejected or mismatched starts still fail the dbt command; later runtime errors
remain visible in Feldera pipeline status. The default `running` mode retains
the existing wait behavior.

`seed_input_mode: file` writes each seed's original CSV bytes to an immutable,
content-addressed file under `seed_input_writer_root` (relative paths resolve
from the dbt project root; absolute paths are also accepted). Seeds from
installed dbt packages, including local packages, are read from their package
root. Set
`seed_input_runtime_root` to the corresponding mount path inside the Feldera
runtime; both paths must address the same private shared volume and the
runtime identity must be able to read it. The generated connector is finite
(`follow: false`), CSV with headers, labeled `dbt_seed`, and single-reader.
Delta table connectors not configured with `paused: true` wait for this label
when the dbt project contains seed nodes. Explicitly paused connectors retain
any user-supplied `start_after` unchanged; the adapter does not add `dbt_seed`,
which could resume them automatically. When starting paused inputs manually,
wait for seed completion first.
The adapter skips HTTP ingress in this mode. Keep the files available
for pipeline restart/restore. This does not claim exactly-once delivery; a
changed seed program/content can require a cold rebuild, and safe seed reuse
continues to reject incompatible pipeline revisions. The default `http` mode
is unchanged.

### Concept mapping

Feldera uses different terminology than traditional databases. Here's how dbt
concepts map to Feldera. Every materialization contributes SQL to a
**continuously running pipeline** — nothing is executed as a one-shot batch
query.

| dbt concept                   | Feldera concept   | Description                                                                                                                       |
| ----------------------------- | ----------------- | --------------------------------------------------------------------------------------------------------------------------------- |
| `database`                    | _(unused)_        | Set to any string (e.g. `"default"`)                                                                                              |
| `schema`                      | Pipeline name     | Each dbt schema maps to one [Feldera pipeline](https://docs.feldera.com/pipelines) (a continuously running SQL program)           |
| `table` materialization       | Input table       | External data source (Kafka, HTTP, S3)                                                                                            |
| `view` materialization        | View              | SQL view inside the continuous pipeline (all views are incrementally maintained)                                                  |
| `view` + `stored: true`       | Materialized view | Queryable via [ad-hoc queries](https://docs.feldera.com/sql/ad-hoc)                                                               |
| `seed`                        | Table + HTTP push | Schema registered, data pushed via HTTP ingress                                                                                   |

### Configuration options

| Option                | Default                 | Description                                                                                                      |
| --------------------- | ----------------------- | ---------------------------------------------------------------------------------------------------------------- |
| `host`                | `http://localhost:8080` | Feldera API base URL                                                                                             |
| `api_key`             | _(none)_                | API key for authenticated Feldera instances                                                                      |
| `schema`              | _(required)_            | Pipeline name in Feldera                                                                                         |
| `compilation_profile` | `dev`                   | SQL compilation profile: `dev` (fast compile), `unoptimized`, or `optimized` (best runtime performance)          |
| `spark_compat` | `false` | Enable the fork's Spark SQL semantics. The `spark_compat` project variable overrides the profile. Requires the fork's compiler, manager, and Python SDK. |
| `workers`             | `4`                     | Number of pipeline worker threads                                                                                |
| `no_progress_timeout` | `3600`                  | Seconds without observable progress before waits and seed-ingress retries fail                                           |
| `timeout`             | `3600`                  | Legacy fallback when `no_progress_timeout` is unset                                                                    |
| `pipeline_create_only` | `false`                 | Create a fresh manager pipeline without ever replacing or updating an existing name                                   |
| `pipeline_start_mode` | `running`               | `running` waits for startup; `accepted` returns after accepted-start revision verification                           |
| `seed_input_mode`     | `http`                  | `http` pushes seed rows; `file` uses private finite file connectors                                                     |
| `seed_input_writer_root` | _(none)_              | Project-relative or absolute path where dbt writes immutable seed CSVs                                                  |
| `seed_input_runtime_root` | _(none)_             | Absolute path to the same shared volume from the Feldera runtime                                                      |

## Materializations

### `view` — Intermediate transform / Materialized view

Creates a `CREATE VIEW` in the pipeline. Use for intermediate transformations
that don't need to be queried directly or connected to an output.

```sql
-- models/orders_enriched.sql
{{ config(materialized='view') }}

SELECT o.id, o.total, c.name AS customer_name
FROM {{ ref('orders') }} o
JOIN {{ ref('customers') }} c ON o.customer_id = c.id
```

Set `stored: true` to promote to a `CREATE MATERIALIZED VIEW` — a view backed
by persistent storage, enabling ad-hoc queries:

```sql
-- models/sales_summary.sql
{{ config(
    materialized='view',
    stored=true,
    connectors=[{'transport': {'name': 'my_delta_connector'}}]
) }}

SELECT
    region,
    product_category,
    SUM(amount) AS total_sales,
    COUNT(*) AS order_count
FROM {{ ref('orders') }}
GROUP BY region, product_category
```

For project-wide view output connectors, override the dispatched
`default_view_connectors(model_name, schema)` macro in your project's
`macros/` directory:

```sql
{% macro feldera__default_view_connectors(model_name, schema) %}
  {{ return([{'transport': {'name': 'my_output_connector',
                            'config': {'path': schema ~ '/' ~ model_name}}}]) }}
{% endmacro %}
```

`model_name` is the unquoted relation identifier, including any dbt alias or
version suffix; use it for sink paths to match the created view. The default
returns an empty list. Explicit model `connectors` overrides the
hook, including an empty list to disable output. Table models do not use it.
dbt's `dispatch` configuration for the `dbt` namespace can control
package search order.

> [!NOTE]
> Every view in Feldera is automatically incrementally maintained by the DBSP
> engine. When inputs change, only affected output rows are recomputed — no
> watermarks, merge logic, or special configuration required. The
> `stored` flag controls only whether the view's state is
> **queryable** (via ad-hoc queries); it does **not** change how the view is
> computed.

On `--full-refresh`, the pipeline is stopped, all stored state (including
connector offsets) is cleared, and the pipeline is redeployed from scratch.

### `table` — Input source

Creates a `CREATE TABLE` — an input source for external data ingress. The model
SQL defines the **column schema**, not a SELECT query. Attach connectors for
Kafka, S3, HTTP, or other input sources.

```sql
-- models/raw_events.sql
{{ config(
    materialized='table',
    connectors=[{
        'transport': {
            'name': 'kafka_in',
            'config': {
                'bootstrap.servers': 'redpanda:29092',
                'topics': ['events']
            }
        },
        'format': {'name': 'json'}
    }]
) }}

event_id BIGINT NOT NULL,
event_type VARCHAR NOT NULL,
payload VARCHAR,
created_at TIMESTAMP NOT NULL
```

For a Spark/Delta source, use `feldera_delta_source` to match column and nested
struct field names case-insensitively. It returns one connector configuration:

```sql
{{ config(materialized='table', connectors=[feldera_delta_source('s3://bucket/orders')]) }}

"OrderId" BIGINT,
"Shipping" ROW("ZipCode" VARCHAR)
```

The default read mode is `snapshot`. Pass `mode='snapshot_and_follow'` to keep
reading changes, and `options={...}` for additional Delta connector settings,
such as `options={'timestamp_column': 'event_ts'}`.

### Lateness and append-only inputs

Both are set by config, so the model SQL is unchanged:

```yaml
models:
  my_project:
    raw_events:              # materialized: table
      +append_only: true
      +lateness:
        created_at: "INTERVAL '2' DAY"
    daily_events:            # materialized: view, with or without stored
      +lateness:
        event_day: "INTERVAL '1' DAY"
```

- On a `table` model, `lateness` appends `LATENESS <expr>` to each named
  column definition, and `append_only: true` adds `'append_only' = 'true'` to
  its `WITH` options. An unknown column name fails the run.
- On a `view` model, `lateness` emits a `LATENESS "<view>".<column> <expr>;`
  statement after the view. The view's SQL is not changed.
- Write each bound as an SQL-standard interval literal, such as
  `INTERVAL '2' DAY` or `INTERVAL '6' HOUR`. Forms like `INTERVAL 2 DAYS`
  compile, but they normalize to a multiplication that the Delta connector
  cannot evaluate when it reads a snapshot by `timestamp_column`, so the
  pipeline fails to start.

These follow the documented Feldera semantics
([time-series guide](https://docs.feldera.com/tutorials/time-series)):

- Lateness is a promise about the input, not a retention setting. Updates that
  arrive further than the bound behind the column's waterline are dropped.
  Choose a bound that covers the source's worst-case reprocessing or backfill
  window.
- Feldera discards state only when the program can prove it is safe. That
  needs lateness on a column used by a temporal filter, window, or grouping
  key. It does not change query results while the promise holds.
- Feldera infers waterlines for view columns derived monotonically from
  annotated input columns, such as `CAST(created_at AS DATE)`. Prefer that and
  leave views unannotated.
- An explicit view `LATENESS` is a separate promise about the view's output.
  Feldera discards any view change older than the bound behind the view's
  waterline, whatever its cause. That includes retractions from a mutable
  joined table, such as a dimension update that rewrites old rows. Annotate a
  view only when every input that can change its old rows is covered by the
  bound. Only top-level view columns can be annotated.
- A Delta snapshot is read in no particular order unless the connector's
  `timestamp_column` is set. Without it, a snapshot can move the waterline to
  its newest row before older rows are read, and those rows are dropped. Set
  `options={'timestamp_column': '<col>'}` on every source whose table has
  lateness, naming the column that carries the lateness. The snapshot is then
  read in ascending ranges, each one lateness bound wide. The value is used as
  an SQL identifier, so quote a mixed-case column inside the string:
  `options={'timestamp_column': '"EventTs"'}`.
- Set `append_only` only on insert-only inputs, such as Delta tables read
  without deletes or updates. An append-only table cannot be modified or
  deleted from.
- On a table with a primary key, an update is a delete of the old row plus an
  insert. If the old row is behind the waterline, the whole update is ignored.
  Put lateness only on a column that is never updated for old rows, such as an
  event or ingestion time.
- The adapter does not emit `emit_final`. It is experimental, and dbt models
  are expected to show current results rather than only finalized windows.

Treat lateness on full-volume, unfiltered inputs as a correctness contract.
Bounds measured on a filtered or sampled run are observations, not a
guarantee for the full table. Commit time minus the newest event time
underestimates how late older rows arrive, so derive bounds from each file's
minimum event time against the advancing event frontier, and leave out
sources that rewrite old rows. Backfills older than the bound are silently
dropped, so widen the bound, or do a cold rebuild, before replaying older
history.

### `incremental` — Unsupported

> [!IMPORTANT]
> `dbt-feldera` does not support the `incremental` materialization because
> **all** views in Feldera are natively maintained incrementally by the DBSP
> engine.
>
> Use `materialized='view'` with `stored=true` instead:
>
> ```sql
> {{ config(materialized='view', stored=true) }}
> ```

### `streaming_pipeline` — Full pipeline as a single model

Deploys an entire Feldera pipeline as one dbt model. The model SQL **is** the
complete pipeline program — containing `CREATE TABLE` and `CREATE VIEW`
statements. Useful for complex multi-table, multi-view pipelines managed as a
single unit.

```sql
-- models/my_pipeline.sql
{{ config(materialized='streaming_pipeline') }}

CREATE TABLE orders (
    id BIGINT NOT NULL,
    customer_id BIGINT NOT NULL,
    amount DECIMAL(10, 2) NOT NULL
);

CREATE TABLE customers (
    id BIGINT NOT NULL,
    name VARCHAR NOT NULL
);

CREATE MATERIALIZED VIEW enriched_orders AS
SELECT o.id, o.amount, c.name AS customer_name
FROM orders o
JOIN customers c ON o.customer_id = c.id;
```

### `seed` — Reference data via HTTP push

Seeds register a `CREATE TABLE` and push row data via Feldera's HTTP ingress
API after the pipeline is deployed. Use for small reference datasets (CSVs).

```bash
dbt seed                # push seed data
dbt seed --full-refresh # stop, clear storage, redeploy, then push
```

For ad-hoc queries, set `stored: true` on table models or seeds independently
of safe seed reuse. Floating-point seed columns are submitted as JSON numbers;
explicit `DECIMAL` columns retain their exact decimal text. Explicit boolean
columns parse trimmed, case-insensitive `true/t/yes/y/1` and `false/f/no/n/0`;
other strings, including empty strings, become SQL `NULL`.

### Unit tests

dbt unit tests run in uniquely named, connector-free scratch pipelines, not the
workload pipeline. The adapter infers actual output types before rendering the
expected query, preserves duplicate rows and nulls, and deletes each scratch
pipeline after success or failure. Unit-only invocations do not deploy the
workload pipeline. Only the compiler's intrinsic `now` clock input is allowed;
user input tables and all connectors are rejected. Scratch pipelines inherit
the profile's `runtime_config` unchanged, including storage bounds, class and
volume attributes. Workers default to one only when not configured. Configure
storage in the profile for your deployment; the adapter does not add storage
bounds or enable storage autoscaling.
Clock-dependent fixtures pause after a processed clock update so actual and
expected queries read a stable snapshot.

### Safe seed reuse

Set `feldera_safe_seed_reuse: true` in dbt vars to materialize seed tables and
reuse a running pipeline only when its program, UDFs, runtime settings, and
compilation profile match. The adapter verifies the full seed row multiset,
preserving duplicates. A nonempty seed is re-ingested if its stored table is
empty; partial or conflicting data fails and requires a cold rebuild. Before
re-ingesting an empty seed, the adapter waits until any earlier HTTP push into
that table, for example from an interrupted run, has been processed, then
checks again. This mode
rejects `--full-refresh`. Enabling it for a pipeline whose seed tables were not
materialized requires a cold rebuild first. Serialize builds and other writers
to seed tables while checking.

```yaml
vars:
  feldera_safe_seed_reuse: true
```

SQL assembly uses deterministic dependency ordering even with multiple dbt
threads. This changes statement ordering compared with older adapter versions,
so an existing pipeline whose program order differs needs a cold rebuild once.

### Summary

| Materialization                    | Feldera SQL                | Best for                                                                    |
| ---------------------------------- | -------------------------- | --------------------------------------------------------------------------- |
| `view`                             | `CREATE VIEW`              | Incrementally maintained intermediate transforms                            |
| `view` + `stored: true`            | `CREATE MATERIALIZED VIEW` | Queryable outputs                                                           |
| `table`                            | `CREATE TABLE`             | External input sources (Kafka, S3, HTTP)                                    |
| `streaming_pipeline`               | Full program               | Multi-table/view pipelines as a single unit                                 |
| `seed`                             | `CREATE TABLE` + data push | Small reference datasets (HTTP ingress; any connector can also be attached) |

## Documentation

- **[Feldera documentation](https://docs.feldera.com/)** — platform docs, SQL reference, connectors
  - [Pipelines (continuous queries)](https://docs.feldera.com/pipelines) — how Feldera compiles SQL into an incremental dataflow
  - [Ad-hoc queries](https://docs.feldera.com/sql/ad-hoc) — one-shot DataFusion queries for debugging materialized state
  - [Materialized tables and views](https://docs.feldera.com/sql/materialized) — prerequisite for ad-hoc query access
- **[dbt documentation](https://docs.getdbt.com/)** — general dbt usage and concepts

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for development setup, testing, and
project layout.

## Pipeline UDFs and runtime configuration

Set project variables to paths relative to the dbt project root. The SQL file
contains the `CREATE FUNCTION` declarations; the Rust and TOML files contain
the corresponding implementation and dependencies.

```yaml
vars:
  feldera_udf_sql: udf/functions.sql
  feldera_udf_rust: udf/functions.rs
  feldera_udf_toml: udf/dependencies.toml
```

In `profiles.yml`, configure runtime settings using Feldera's runtime config
fields. If `runtime_config.workers` is omitted, the profile's `workers` is used.
Use one dbt thread to keep registration order stable across runs.

```yaml
outputs:
  dev:
    type: feldera
    host: http://localhost:8080
    schema: my_pipeline
    threads: 1
    workers: 4
    runtime_config:
      storage: true
      resources:
        cpu_cores_max: 4
        memory_max: 8Gi
        storage_max: 20Gi
```

The on-run-end hook reuses an already running pipeline when its assembled SQL,
UDFs, runtime configuration, and compilation profile match. `--full-refresh`
clears state. Seed runs still replace the pipeline and reload seed data.
Tests in `dbt build` run before the on-run-end deployment; deploy models with
`dbt run` before testing a new or changed pipeline.

## License

Apache-2.0 — see [LICENSE](../../LICENSE) for details.
