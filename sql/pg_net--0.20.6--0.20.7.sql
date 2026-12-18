create or replace function net._await_response(request_id bigint)
returns boolean
volatile
parallel safe
strict
language plpgsql
as $$
declare
    ready boolean;
    queued boolean;
begin
    loop
        -- The worker deletes the request and stores its response in one transaction.
        -- Check both tables in the same snapshot across that transition.
        select exists (select 1 from net._http_response where id = request_id),
               exists (select 1 from net.http_request_queue where id = request_id)
        into ready, queued;

        if ready or not queued then
            return ready;
        end if;

        perform pg_sleep(0.05);
    end loop;
end;
$$;
