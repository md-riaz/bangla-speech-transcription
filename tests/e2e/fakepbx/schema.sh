# Minimal FusionPBX schema (only the columns the service reads) and the read-only role,
# created with the same statements as in docs/DEPLOY.md.
psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v pw="$PBX_DB_PASSWORD" <<'SQL'
CREATE TABLE v_xml_cdr (
    xml_cdr_uuid uuid PRIMARY KEY, domain_uuid uuid, extension_uuid uuid, direction text,
    caller_id_name text, caller_id_number text, destination_number text,
    start_epoch numeric, end_epoch numeric, billsec numeric,
    record_path text, record_name text, record_length numeric,
    cc_side text, cc_agent text, cc_queue text, call_center_queue_uuid uuid
);
CREATE TABLE v_extensions (
    extension_uuid uuid PRIMARY KEY, domain_uuid uuid, extension text,
    effective_caller_id_name text
);
CREATE TABLE v_call_center_agents (
    call_center_agent_uuid uuid PRIMARY KEY, domain_uuid uuid, agent_name text
);
CREATE TABLE v_call_center_queues (
    call_center_queue_uuid uuid PRIMARY KEY, domain_uuid uuid, queue_name text
);

CREATE ROLE callmonitor LOGIN PASSWORD :'pw';
ALTER ROLE callmonitor SET default_transaction_read_only = on;
GRANT CONNECT ON DATABASE fusionpbx TO callmonitor;
GRANT USAGE ON SCHEMA public TO callmonitor;
GRANT SELECT ON v_xml_cdr, v_extensions, v_call_center_agents, v_call_center_queues
    TO callmonitor;
SQL
