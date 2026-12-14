-- Two steps so the volatile default doesn't force a table rewrite. Rows already
-- queued keep a NULL created and are skipped by the queue wait histogram.
alter table net.http_request_queue add column created timestamptz;
alter table net.http_request_queue alter column created set default clock_timestamp();

create or replace function net.stats()
  returns jsonb
  language 'c'
as 'MODULE_PATHNAME', 'stats_fn';
revoke all on function net.stats() from public;
comment on function net.stats() is 'returns the pg_net SLI counters (same JSON as the pg_net.stats setting)';
