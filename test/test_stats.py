import json
import os
import subprocess
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from common import PSYCOPG_CONNSTR
from common import restart_worker, wait_for_postgres_ready, wait_for_queue_drain
from common import wait_for_worker_up, wait_until, wakeup_worker

OUTCOMES = [
    "success",
    "http_5xx",
    "timeout",
    "dns_error",
    "connect_error",
    "tls_error",
    "transfer_error",
    "internal_error",
    "rejected",
]

BUCKETS = ["0.1", "0.25", "0.5", "1", "2.5", "5", "10", "30", "60", "300", "+Inf"]

OK_URL = "http://localhost:8080/pathological?status=200"


@pytest.fixture
def db(autocommit_sess):
    """Autocommit session with the extension installed and the worker running"""
    autocommit_sess.execute(text("create extension if not exists pg_net;"))
    autocommit_sess.execute(text("select net.wait_until_running();"))
    wait_for_queue_drain(autocommit_sess)

    yield autocommit_sess

    autocommit_sess.execute(text("drop extension if exists pg_net cascade;"))


def get_stats(sess):
    (raw,) = sess.execute(text("select current_setting('pg_net.stats')")).fetchone()
    return json.loads(raw)


def wait_for_stats(sess, predicate, description, timeout=15):
    return wait_until(
        lambda: get_stats(sess),
        predicate,
        timeout=timeout,
        description=description,
    )


def get_request(sess, url=OK_URL, timeout_ms=None):
    if timeout_ms is None:
        sess.execute(text("select net.http_get(url := :url)"), {"url": url})
    else:
        sess.execute(
            text("select net.http_get(url := :url, timeout_milliseconds := :t)"),
            {"url": url, "t": timeout_ms},
        )


def test_stats_shape(db):
    """The setting is valid JSON with every key and net.stats() agrees with it"""

    from_guc = get_stats(db)
    (from_fn,) = db.execute(text("select net.stats()")).fetchone()

    assert from_guc["v"] == 1
    assert from_guc["worker_up"] in (0, 1)
    assert isinstance(from_guc["stats_reset"], float)
    for key in ["worker_starts", "batches", "batches_aborted", "requests_aborted"]:
        assert isinstance(from_guc[key], int)

    assert list(from_guc["responses"].keys()) == OUTCOMES
    assert list(from_guc["queue_wait"]["buckets"].keys()) == BUCKETS
    assert "sum_seconds" in from_guc["queue_wait"]
    assert "count" in from_guc["queue_wait"]

    # buckets are cumulative and count is the +Inf bucket
    values = list(from_guc["queue_wait"]["buckets"].values())
    assert values == sorted(values)
    assert from_guc["queue_wait"]["count"] == values[-1]

    # the worker may have moved the counters between the two reads
    assert set(from_fn.keys()) == set(from_guc.keys())
    assert from_fn["v"] == 1
    assert from_fn["stats_reset"] == from_guc["stats_reset"]
    # jsonb doesn't keep key order
    assert sorted(from_fn["responses"].keys()) == sorted(OUTCOMES)
    assert sorted(from_fn["queue_wait"]["buckets"].keys()) == sorted(BUCKETS)


def test_net_stats_is_not_public(db):
    """net.stats() can't be called by an unprivileged role"""

    (has_priv,) = db.execute(
        text("select has_function_privilege('public', 'net.stats()', 'execute')")
    ).fetchone()
    assert not has_priv


def test_stats_setting_is_read_only(db):
    with pytest.raises(Exception) as execinfo:
        db.execute(text("set pg_net.stats = 'foo'"))
    assert "cannot be changed" in str(execinfo.value)


@pytest.mark.parametrize(
    "outcome,url,timeout_ms",
    [
        ("success", "http://localhost:8080/anything", None),
        ("http_5xx", "http://localhost:8080/pathological?status=500", None),
        # a 4xx is a delivered request
        ("success", "http://localhost:8080/pathological?status=404", None),
        (
            "timeout",
            "http://localhost:8080/pathological?status=200&delay=2",
            100,
        ),
        ("connect_error", "http://localhost:6666", None),
        ("dns_error", "http://does-not-exist.invalid", None),
        # above pg_net.max_timeout_ms, rejected by the worker before sending
        ("rejected", OK_URL, 700000),
    ],
)
def test_outcome_counters(db, outcome, url, timeout_ms):
    before = get_stats(db)

    get_request(db, url, timeout_ms)

    after = wait_for_stats(
        db,
        lambda s: s["responses"][outcome] > before["responses"][outcome],
        f"{outcome} counter to increase",
    )

    assert after["responses"][outcome] == before["responses"][outcome] + 1
    assert after["batches"] >= before["batches"] + 1


def test_rejected_crlf_header(db):
    before = get_stats(db)

    db.execute(
        text(
            """select net.http_get(
                url := 'http://localhost:8080/headers',
                headers := '{"X-Test": "a\\nb"}'::jsonb)"""
        )
    )

    after = wait_for_stats(
        db,
        lambda s: s["responses"]["rejected"] > before["responses"]["rejected"],
        "rejected counter to increase",
    )
    assert after["responses"]["rejected"] == before["responses"]["rejected"] + 1


def test_batch_counter(db):
    """Requests enqueued in one transaction are one batch"""

    before = get_stats(db)

    db.execute(text(f"select net.http_get('{OK_URL}') from generate_series(1, 5)"))

    after = wait_for_stats(
        db,
        lambda s: s["responses"]["success"] >= before["responses"]["success"] + 5,
        "5 successes",
    )

    assert after["responses"]["success"] == before["responses"]["success"] + 5
    assert after["batches"] == before["batches"] + 1
    assert after["batches_aborted"] == before["batches_aborted"]


def test_counters_survive_worker_restart(db):
    get_request(db)
    before = wait_for_stats(db, lambda s: s["responses"]["success"] > 0, "a success")

    restart_worker(db)
    wait_for_worker_up(db)

    after = wait_for_stats(
        db,
        lambda s: s["worker_starts"] > before["worker_starts"],
        "worker_starts to increase",
    )

    assert after["worker_starts"] == before["worker_starts"] + 1
    assert after["responses"]["success"] >= before["responses"]["success"]
    assert after["stats_reset"] == before["stats_reset"]


def test_counters_reset_after_postmaster_restart():
    engine = create_engine(PSYCOPG_CONNSTR)
    ac_engine = engine.execution_options(isolation_level="AUTOCOMMIT")
    tmp_sess = Session(ac_engine)

    try:
        tmp_sess.execute(text("create extension if not exists pg_net;"))
        tmp_sess.execute(text("select net.wait_until_running();"))

        get_request(tmp_sess)
        before = wait_for_stats(
            tmp_sess, lambda s: s["responses"]["success"] > 0, "a success"
        )

        engine.dispose()

        subprocess.run(["pg_ctl", "restart", "-D", os.getenv("PGDATA")])
        wait_for_postgres_ready(engine, tmp_sess)

        engine = create_engine(PSYCOPG_CONNSTR)
        ac_engine = engine.execution_options(isolation_level="AUTOCOMMIT")
        tmp_sess = Session(ac_engine)

        after = wait_for_stats(
            tmp_sess, lambda s: s["worker_up"] == 1, "worker to be up", timeout=30
        )

        assert after["stats_reset"] > before["stats_reset"]
        assert after["responses"]["success"] == 0
        assert after["worker_starts"] >= 1
    finally:
        engine.dispose()


def insert_queue_row(sess, created_sql):
    sess.execute(
        text(
            f"""
        insert into net.http_request_queue(method, url, headers, timeout_milliseconds, created)
        values (
            'GET',
            net._encode_url_with_params_array('{OK_URL}', '{{}}'),
            '{{}}',
            5000,
            {created_sql}
        );
    """
        )
    )
    sess.execute(text("select net.wake()"))


def test_queue_wait_histogram(db):
    before = get_stats(db)

    insert_queue_row(db, "clock_timestamp() - interval '20 seconds'")

    after = wait_for_stats(
        db,
        lambda s: s["queue_wait"]["count"] > before["queue_wait"]["count"],
        "queue wait observation",
    )

    b0, b1 = before["queue_wait"], after["queue_wait"]
    assert b1["count"] == b0["count"] + 1
    assert b1["buckets"]["10"] == b0["buckets"]["10"]
    assert b1["buckets"]["30"] == b0["buckets"]["30"] + 1
    assert b1["buckets"]["+Inf"] == b0["buckets"]["+Inf"] + 1
    assert b1["sum_seconds"] >= b0["sum_seconds"] + 20


def test_null_created_is_skipped(db):
    before = get_stats(db)

    insert_queue_row(db, "null")

    after = wait_for_stats(
        db,
        lambda s: s["responses"]["success"] > before["responses"]["success"],
        "success counter to increase",
    )

    assert after["queue_wait"]["count"] == before["queue_wait"]["count"]
    assert after["queue_wait"]["sum_seconds"] == before["queue_wait"]["sum_seconds"]


def test_works_without_created_column(db):
    """The consume plan without created is used when the column is missing"""

    db.execute(text("alter table net.http_request_queue drop column created"))
    try:
        before = get_stats(db)

        get_request(db)

        after = wait_for_stats(
            db,
            lambda s: s["responses"]["success"] > before["responses"]["success"],
            "success counter to increase",
        )

        assert after["queue_wait"]["count"] == before["queue_wait"]["count"]
    finally:
        db.execute(
            text("alter table net.http_request_queue add column created timestamptz")
        )
        db.execute(
            text(
                "alter table net.http_request_queue alter column created set default clock_timestamp()"
            )
        )

    # and the plan with created is used again
    before = get_stats(db)
    get_request(db)
    wait_for_stats(
        db,
        lambda s: s["queue_wait"]["count"] > before["queue_wait"]["count"],
        "queue wait observation after restoring the column",
    )


def test_setting_survives_drop_extension(db):
    try:
        db.execute(text("drop extension pg_net cascade"))

        (raw,) = db.execute(
            text("select current_setting('pg_net.stats', true)")
        ).fetchone()
        assert raw is not None
        assert json.loads(raw)["v"] == 1
    finally:
        db.execute(text("create extension if not exists pg_net"))


WORKER_UP_SQL = """SELECT (j->>'worker_up')::float8 AS worker_up, (j->>'stats_reset')::float8 AS stats_reset_timestamp_seconds, (j->>'worker_starts')::float8 AS worker_starts_total, (j->>'batches')::float8 AS batches_total, (j->>'batches_aborted')::float8 AS batches_aborted_total, (j->>'requests_aborted')::float8 AS requests_aborted_total, (j->'queue_wait'->>'sum_seconds')::float8 AS queue_wait_seconds_sum, (j->'queue_wait'->>'count')::float8 AS queue_wait_seconds_count FROM (SELECT current_setting('pg_net.stats', true)::jsonb AS j WHERE EXISTS (SELECT 1 FROM pg_catalog.pg_extension WHERE extname = 'pg_net')) s WHERE j IS NOT NULL;"""

OUTCOMES_SQL = """SELECT o.key AS outcome, o.value::float8 AS total FROM (SELECT current_setting('pg_net.stats', true)::jsonb AS j WHERE EXISTS (SELECT 1 FROM pg_catalog.pg_extension WHERE extname = 'pg_net')) s, LATERAL jsonb_each_text(s.j -> 'responses') o;"""

BUCKETS_SQL = """SELECT b.key AS le, b.value::float8 AS bucket FROM (SELECT current_setting('pg_net.stats', true)::jsonb AS j WHERE EXISTS (SELECT 1 FROM pg_catalog.pg_extension WHERE extname = 'pg_net')) s, LATERAL jsonb_each_text(s.j -> 'queue_wait' -> 'buckets') b;"""


def test_exporter_queries(db):
    """The queries the fleet exporter runs"""

    result = db.execute(text(WORKER_UP_SQL))
    assert list(result.keys()) == [
        "worker_up",
        "stats_reset_timestamp_seconds",
        "worker_starts_total",
        "batches_total",
        "batches_aborted_total",
        "requests_aborted_total",
        "queue_wait_seconds_sum",
        "queue_wait_seconds_count",
    ]
    rows = result.fetchall()
    assert len(rows) == 1
    assert rows[0].worker_up == 1.0

    result = db.execute(text(OUTCOMES_SQL))
    assert list(result.keys()) == ["outcome", "total"]
    assert sorted(r.outcome for r in result.fetchall()) == sorted(OUTCOMES)

    result = db.execute(text(BUCKETS_SQL))
    assert list(result.keys()) == ["le", "bucket"]
    assert sorted(r.le for r in result.fetchall()) == sorted(BUCKETS)
