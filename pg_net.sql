CREATE SCHEMA net;

ALTER SCHEMA net OWNER TO postgres;

CREATE DOMAIN net.http_method AS text CONSTRAINT http_method_check CHECK (value ~~* CAST('get' AS text)
                                                                       OR value ~~* CAST('post' AS text)
                                                                       OR value ~~* CAST('delete' AS text));

ALTER DOMAIN net.http_method OWNER TO postgres;

CREATE TYPE net.http_response AS (   status_code integer
                                  ,  headers jsonb
                                  ,  body text);

ALTER TYPE net.http_response OWNER TO postgres;

CREATE TYPE net.request_status AS ENUM ('PENDING'
                                      , 'SUCCESS'
                                      , 'ERROR');

ALTER TYPE net.request_status OWNER TO postgres;

CREATE TYPE net.http_response_result AS (   status net.request_status
                                         ,  message text
                                         ,  response net.http_response);

ALTER TYPE net.http_response_result OWNER TO postgres;

CREATE FUNCTION net._await_response(request_id bigint)
RETURNS boolean
LANGUAGE plpgsql
AS $$
declare
    rec net._http_response;
begin
    while rec is null loop
        select *
        into rec
        from net._http_response
        where id = request_id;

        if rec is null then
            -- Wait 50 ms before checking again
            perform pg_sleep(0.05);
        end if;
    end loop;

    return true;
end;
$$;

ALTER FUNCTION net._await_response (request_id bigint) OWNER TO postgres;

CREATE FUNCTION net._encode_url_with_params_array(url text
                                                , params_array text[])
RETURNS text
LANGUAGE c IMMUTABLE AS '$libdir/pg_net'
                      , '_encode_url_with_params_array';

ALTER FUNCTION net._encode_url_with_params_array (url text, params_array text[]) OWNER TO postgres;

CREATE FUNCTION net._http_collect_response(request_id bigint
                                         , async boolean = TRUE)
RETURNS net.http_response_result
LANGUAGE plpgsql
AS $$
declare
    rec net._http_response;
begin

    if not async then
        perform net._await_response(request_id);
    end if;

    select *
    into rec
    from net._http_response
    where id = request_id;

    if rec is null or rec.error_msg is not null then
        -- The request is either still processing or the request_id provided does not exist

        -- TODO: request in progress is indistinguishable from request that doesn't exist

        -- No request matching request_id found
        return (
            'ERROR',
            coalesce(rec.error_msg, 'request matching request_id not found'),
            null
        )::net.http_response_result;

    end if;

    -- Return a valid, populated http_response_result
    return (
        'SUCCESS',
        'ok',
        (
            rec.status_code,
            rec.headers,
            rec.content
        )::net.http_response
    )::net.http_response_result;
end;
$$;

ALTER FUNCTION net._http_collect_response (request_id bigint, async boolean) OWNER TO postgres;

CREATE FUNCTION net._urlencode_string(string varchar)
RETURNS text
LANGUAGE c IMMUTABLE AS '$libdir/pg_net'
                      , '_urlencode_string';

ALTER FUNCTION net._urlencode_string (string varchar) OWNER TO postgres;

CREATE FUNCTION net.check_worker_is_up()
RETURNS void
LANGUAGE plpgsql
AS $$
begin
  if not exists (select pid from pg_stat_activity where backend_type ilike '%pg_net%') then
    raise exception using
      message = 'the pg_net background worker is not up'
    , detail  = 'the pg_net background worker is down due to an internal error and cannot process requests'
    , hint    = 'make sure that you didn''t modify any of pg_net internal tables';
  end if;
end
$$;

ALTER FUNCTION net.check_worker_is_up () OWNER TO postgres;

COMMENT ON FUNCTION net.check_worker_is_up ()
  IS 'raises an exception if the pg_net background worker is not up, otherwise it doesn''t return anything';

CREATE FUNCTION net.http_collect_response(request_id bigint
                                        , async boolean = TRUE)
RETURNS net.http_response_result
LANGUAGE plpgsql
AS $$
begin
  raise notice 'The net.http_collect_response function is deprecated.';
  return net._http_collect_response(request_id, async);
end;
$$;

ALTER FUNCTION net.http_collect_response (request_id bigint, async boolean) OWNER TO postgres;

CREATE FUNCTION net.http_delete(url text
                              , params jsonb = CAST('{}' AS jsonb)
                              , headers jsonb = CAST('{}' AS jsonb)
                              , timeout_milliseconds integer = 5000
                              , body jsonb = CAST(NULL AS jsonb)
                              , rolename text = CAST('public' AS text))
RETURNS bigint
LANGUAGE plpgsql
AS $$
declare
    request_id bigint;
    params_array text[];
begin
    select coalesce(array_agg(net._urlencode_string(key) || '=' || net._urlencode_string(value)), '{}')
    into params_array
    from jsonb_each_text(params);

    -- Add to the request queue
    insert into net.http_request_queue(method, url, headers, body, timeout_milliseconds, rolename)
    values (
        'DELETE',
        net._encode_url_with_params_array(url, params_array),
        headers,
        convert_to(body::text, 'UTF8'),
        timeout_milliseconds,
	rolename
    )
    returning id
    into request_id;

    perform net.wake();

    return request_id;
end
$$;

ALTER FUNCTION net.http_delete (url text, params jsonb, headers jsonb, timeout_milliseconds integer, body jsonb, rolename text) OWNER TO postgres;

CREATE FUNCTION net.http_get(url text
                           , params jsonb = CAST('{}' AS jsonb)
                           , headers jsonb = CAST('{}' AS jsonb)
                           , timeout_milliseconds integer = 5000
                           , rolename text = CAST('public' AS text))
RETURNS bigint
LANGUAGE plpgsql
AS $$
declare
    request_id bigint;
    params_array text[];
begin
    select coalesce(array_agg(net._urlencode_string(key) || '=' || net._urlencode_string(value)), '{}')
    into params_array
    from jsonb_each_text(params);

    -- Add to the request queue
    insert into net.http_request_queue(method, url, headers, timeout_milliseconds, rolename)
    values (
        'GET',
        net._encode_url_with_params_array(url, params_array),
        headers,
        timeout_milliseconds,
	rolename
    )
    returning id
    into request_id;

    perform net.wake();

    return request_id;
end
$$;

ALTER FUNCTION net.http_get (url text, params jsonb, headers jsonb, timeout_milliseconds integer, rolename text) OWNER TO postgres;

CREATE FUNCTION net.http_post(url text
                            , body jsonb = CAST('{}' AS jsonb)
                            , params jsonb = CAST('{}' AS jsonb)
                            , headers jsonb = CAST('{"Content-Type": "application/json"}' AS jsonb)
                            , timeout_milliseconds integer = 5000
                            , rolename text = CAST('public' AS text))
RETURNS bigint
LANGUAGE plpgsql
AS $$
declare
    request_id bigint;
    params_array text[];
    content_type text;
begin

    -- Exctract the content_type from headers
    select
        header_value into content_type
    from
        jsonb_each_text(coalesce(headers, '{}'::jsonb)) r(header_name, header_value)
    where
        lower(header_name) = 'content-type'
    limit
        1;

    -- If the user provided new headers and omitted the content type
    -- add it back in automatically
    if content_type is null then
        select headers || '{"Content-Type": "application/json"}'::jsonb into headers;
    end if;

    -- Confirm that the content-type is set as "application/json"
    if content_type <> 'application/json' then
        raise exception 'Content-Type header must be "application/json"';
    end if;

    select
        coalesce(array_agg(net._urlencode_string(key) || '=' || net._urlencode_string(value)), '{}')
    into
        params_array
    from
        jsonb_each_text(params);

    -- Add to the request queue
    insert into net.http_request_queue(method, url, headers, body, timeout_milliseconds, rolename)
    values (
        'POST',
        net._encode_url_with_params_array(url, params_array),
        headers,
        convert_to(body::text, 'UTF8'),
        timeout_milliseconds,
	rolename
    )
    returning id
    into request_id;

    perform net.wake();

    return request_id;
end
$$;

ALTER FUNCTION net.http_post (url text, body jsonb, params jsonb, headers jsonb, timeout_milliseconds integer, rolename text) OWNER TO postgres;

CREATE FUNCTION net.wait_until_running()
RETURNS void
LANGUAGE c AS '$libdir/pg_net'
            , 'wait_until_running';

ALTER FUNCTION net.wait_until_running () OWNER TO postgres;

COMMENT ON FUNCTION net.wait_until_running ()
  IS 'waits until the worker is running';

CREATE FUNCTION net.wake()
RETURNS void
LANGUAGE c AS '$libdir/pg_net'
            , 'wake';

ALTER FUNCTION net.wake () OWNER TO postgres;

CREATE FUNCTION net.worker_restart()
RETURNS boolean
LANGUAGE c AS '$libdir/pg_net'
            , 'worker_restart';

ALTER FUNCTION net.worker_restart () OWNER TO postgres;

CREATE UNLOGGED TABLE net._http_response (
    id bigint
  , status_code integer
  , content_type text
  , headers jsonb
  , content text
  , timed_out boolean
  , error_msg text
  , created timestamp with time zone DEFAULT now() NOT NULL
  , rolename text DEFAULT CAST('public' AS text) NOT NULL
);

ALTER TABLE net._http_response OWNER TO postgres;

CREATE UNLOGGED TABLE net.http_request_queue (
    id bigint NOT NULL
  , method net.http_method NOT NULL
  , url text NOT NULL
  , headers jsonb
  , body bytea
  , timeout_milliseconds integer NOT NULL
  , rolename text DEFAULT CAST('public' AS text) NOT NULL
);

ALTER TABLE net.http_request_queue OWNER TO postgres;

CREATE UNLOGGED SEQUENCE net.http_request_queue_id_seq
  START WITH 1
  INCREMENT BY 1
  NO MINVALUE
  NO MAXVALUE
  CACHE 1;

ALTER SEQUENCE net.http_request_queue_id_seq OWNER TO postgres;

ALTER SEQUENCE net.http_request_queue_id_seq OWNED BY net.http_request_queue.id;

ALTER TABLE ONLY net.http_request_queue ALTER COLUMN id SET DEFAULT nextval(CAST('net.http_request_queue_id_seq' AS regclass));

CREATE INDEX _http_response_created_idx
  ON net._http_response (created);

ALTER TABLE net._http_response ENABLE ROW LEVEL SECURITY ;

ALTER TABLE net.http_request_queue ENABLE ROW LEVEL SECURITY ;

CREATE POLICY net_request_policy ON net.http_request_queue AS PERMISSIVE FOR all TO PUBLIC USING (CASE
                                                                                                    WHEN rolename = CAST('public' AS text)
                                                                                                      THEN TRUE
                                                                                                    ELSE COALESCE(pg_has_role(CURRENT_USER
                                                                                                                            , CAST(to_regrole(quote_ident(rolename)) AS oid)
                                                                                                                            , CAST('member' AS text))
                                                                                                                , FALSE)
                                                                                                  END) WITH CHECK (CASE
                                                                                                                     WHEN rolename = CAST('public' AS text)
                                                                                                                       THEN TRUE
                                                                                                                     ELSE pg_has_role(CURRENT_USER
                                                                                                                                    , CAST(rolename AS name)
                                                                                                                                    , CAST('member' AS text))
                                                                                                                   END);

CREATE POLICY net_response_policy ON net._http_response AS PERMISSIVE FOR all TO PUBLIC USING (CASE
                                                                                                 WHEN rolename = CAST('public' AS text)
                                                                                                   THEN TRUE
                                                                                                 ELSE COALESCE(pg_has_role(CURRENT_USER
                                                                                                                         , CAST(to_regrole(quote_ident(rolename)) AS oid)
                                                                                                                         , CAST('member' AS text))
                                                                                                             , FALSE)
                                                                                               END);

GRANT USAGE
  ON SCHEMA net
  TO PUBLIC;

GRANT ALL PRIVILEGES
  ON TABLE net._http_response
  TO PUBLIC;

GRANT ALL PRIVILEGES
  ON TABLE net.http_request_queue
  TO PUBLIC;

GRANT ALL PRIVILEGES
  ON SEQUENCE net.http_request_queue_id_seq
  TO PUBLIC
