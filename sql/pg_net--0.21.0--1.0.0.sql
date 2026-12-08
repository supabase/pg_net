-- pg_net used to grant PUBLIC everything on net: usage on the schema, all on the tables and the
-- sequence, and every function was callable. So every role could send requests, read everyone's
-- responses, and plant a trigger on the queue that runs as the worker. No role could be locked
-- out, and "revoke from PUBLIC" broke the worker.
--
-- From here on pg_net grants nothing on the schema, the tables and the sequence. A role gets them
-- from whoever administers the database. See the README.
--
-- Privileges add up: a role can do whatever it holds itself plus whatever PUBLIC holds. So as long
-- as PUBLIC keeps anything here, revoking it from one role does nothing.
revoke usage on schema net from public;
revoke all on all tables in schema net from public;
revoke all on all sequences in schema net from public;
-- Only the owner may restart the worker. Every other function runs as the caller and touches the
-- tables, so the table grants decide what a role can do with it.
revoke execute on function net.worker_restart() from public;

-- The worker reads the queue and writes the responses. With nothing granted to PUBLIC it needs
-- grants of its own. A superuser needs none, so this only matters when pg_net.username names an
-- ordinary role. A role the worker is pointed at later has to be granted by hand.
do $$
declare
    worker_role text := nullif(current_setting('pg_net.username', true), '');
begin
    if worker_role is not null and exists (select from pg_roles where rolname = worker_role) then
        execute format('grant usage on schema net to %I', worker_role);
        execute format('grant select, delete on net.http_request_queue to %I', worker_role);
        execute format('grant select, insert, delete on net._http_response to %I', worker_role);
    end if;
end
$$;
