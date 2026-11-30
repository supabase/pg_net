import pytest
from sqlalchemy import text
from common import collect_response_sync, http_request, http_requests, CURL_VERSION, DEBUG_BUILD

wrong_port = 6666


@pytest.mark.skipif(not DEBUG_BUILD, reason="Test needs access to curl version, only exposed with debug builds")
def test_get_bad_url(conn):
    """Test net.http_get returns a descriptive errors for bad urls"""

    # error messaged changed in curl v7.86.0
    if int(CURL_VERSION, 0) >= int("0x075600", 0):
        expected_string = "Unsupported URL scheme"
    else:
        expected_string = "Bad scheme"

    with pytest.raises(Exception) as execinfo:
        conn.execute(
            f"""
            select net.http_get('localhost:{wrong_port}');
        """
        )

    assert expected_string in str(execinfo.value)


def test_http_get_rejects_relative_url(sess):
    """Test net.http_get with a correct error when given a relative url"""

    with pytest.raises(Exception) as execinfo:
        sess.execute(
            text(
                """
            select net.http_get('/malformed_url');
        """
            )
        )

    assert 'invalid URL "/malformed_url"' in str(execinfo.value)


def test_bad_post(sess):
    """Test net.http_post with an empty url + body returns an error"""

    with pytest.raises(Exception) as execinfo:
        sess.execute(
            text(
                """
            select net.http_post(null, '{"hello": "world"}');
        """
            )
        )
    assert 'null value in column "url"' in str(execinfo)


def test_bad_get(sess):
    """Test net.http_get with an empty url + body returns an error"""

    with pytest.raises(Exception) as execinfo:
        sess.execute(
            text(
                """
            select net.http_get(null);
        """
            )
        )
    assert 'null value in column "url"' in str(execinfo)


def test_bad_delete(sess):
    """Test net.http_delete with an empty url + body returns an error"""

    with pytest.raises(Exception) as execinfo:
        sess.execute(
            text(
                """
            select net.http_delete(null);
        """
            )
        )
    assert 'null value in column "url"' in str(execinfo)


def test_bad_utils(sess):
    """Test util functions of pg_net return null"""

    res = sess.execute(
        text(
            """
        select net._encode_url_with_params_array(null, null);
    """
        )
    ).scalar_one()

    assert res is None

    res = sess.execute(
        text(
            """
        select net._urlencode_string(null);
    """
        )
    ).scalar_one()

    assert res is None


def test_it_keeps_working_after_many_connection_refused(sess):
    """
    Test the worker doesn't crash on many failed responses
    with connection refused
    """

    request_id = http_requests(
        sess,
        text(
            f"""
        select net.http_get('http://localhost:{wrong_port}') from generate_series(1,10) offset 9;
    """
        ),
    )

    response = collect_response_sync(sess, request_id)

    assert response is not None
    assert response["status"] == "ERROR"

    (error_msg, count) = sess.execute(
        text(
            """
        select error_msg, count(*) from net._http_response where status_code is null group by error_msg;
    """
        )
    ).fetchone()

    # newer curl version changes the error message
    expected = ("Couldn't connect to server", "Could not connect to server")
    assert error_msg in expected
    assert count == 10

    request_id = http_request(
        sess,
        text(
            """
        select net.http_get('http://localhost:8080/pathological?status=200');
    """
        ),
    )

    response = collect_response_sync(sess, request_id)

    assert response["status"] == "SUCCESS"
    assert response["message"] == "ok"
    assert response["status_code"] == 200


def test_it_keeps_working_after_server_returns_nothing(sess):
    """
    Test the worker doesn't crash on many failed responses
    with server returned nothing
    """

    request_id = http_requests(
        sess,
        text(
            """
        select net.http_get('http://localhost:8080/pathological?disconnect=true') from generate_series(1,10) offset 9;
    """
        ),
    )

    response = collect_response_sync(sess, request_id)

    assert response is not None
    assert response["status"] == "ERROR"

    (error_msg, count) = sess.execute(
        text(
            """
        select error_msg, count(*) from net._http_response where status_code is null group by error_msg;
    """
        )
    ).fetchone()

    assert error_msg == "Server returned nothing (no headers, no data)"
    assert count == 10

    request_id = http_requests(
        sess,
        text(
            """
        select net.http_get('http://localhost:8080/pathological?status=200') from generate_series(1,10) offset 9;
    """
        ),
    )

    response = collect_response_sync(sess, request_id)

    assert response["status"] == "SUCCESS"

    (status_code, count) = sess.execute(
        text(
            """
        select status_code, count(*) from net._http_response where status_code = 200 group by status_code;
    """
        )
    ).fetchone()

    assert status_code == 200
    assert count == 10
