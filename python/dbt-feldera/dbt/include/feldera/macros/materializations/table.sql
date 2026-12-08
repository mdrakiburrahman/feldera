{#
    Table materialization for Feldera.

    Creates a CREATE TABLE statement in the pipeline SQL. Tables are input
    sources in Feldera — they define the schema for data ingress (HTTP, Kafka,
    S3, etc.). The model SQL should define the column list, not a SELECT.
#}
{% materialization table, adapter='feldera' %}
    {%- set pipeline_name = config.get('pipeline_name', model.schema) -%}
    {%- set table_name = this.identifier -%}
    {%- set connectors = config.get('connectors', []) -%}
    {%- if adapter.seed_input_mode() == 'file' -%}
        {%- set seed_graph = namespace(has_seeds=false) -%}
        {%- for node in graph.nodes.values() -%}
            {%- if node.resource_type == 'seed' and node.config.enabled -%}
                {%- set seed_graph.has_seeds = true -%}
            {%- endif -%}
        {%- endfor -%}
        {%- if seed_graph.has_seeds -%}
            {%- for connector in connectors -%}
                {%- set transport = connector.get('transport', {}) -%}
                {%- if transport.get('name') == 'delta_table_input' and not connector.get('paused', false) -%}
                    {%- set start_after = connector.get('start_after', []) -%}
                    {%- if start_after is string -%}
                        {%- set start_after = [start_after] -%}
                    {%- elif not start_after -%}
                        {%- set start_after = [] -%}
                    {%- endif -%}
                    {%- if 'dbt_seed' not in start_after -%}
                        {%- do start_after.append('dbt_seed') -%}
                    {%- endif -%}
                    {%- do connector.update({'start_after': start_after}) -%}
                {%- endif -%}
            {%- endfor -%}
        {%- endif -%}
    {%- endif -%}
    {%- set stored = config.get('stored', false) -%}
    {%- set lateness = config.get('lateness', {}) -%}
    {%- set table_options = [] -%}
    {%- if stored -%}
        {%- do table_options.append("'materialized' = 'true'") -%}
    {%- endif -%}
    {%- if config.get('append_only', false) -%}
        {%- do table_options.append("'append_only' = 'true'") -%}
    {%- endif -%}
    {%- if connectors -%}
        {%- do table_options.append("'connectors' = '" ~ (connectors | tojson) ~ "'") -%}
    {%- endif -%}

    {%- set table_sql -%}
        CREATE TABLE {{ this }} (
            {{ adapter.apply_column_lateness(sql, lateness) if lateness else sql }}
        )
        {%- if table_options %}
        WITH ({{ table_options | join(', ') }})
        {%- endif %}
    {%- endset -%}

    {{ adapter.register_table(pipeline_name, table_name, table_sql) }}

    {# dbt requires a 'main' statement to be called during model execution #}
    {% call statement('main') %}
        -- Feldera: table '{{ table_name }}' registered (deployed on-run-end)
    {% endcall %}

    {{ return({'relations': [this]}) }}
{% endmaterialization %}
