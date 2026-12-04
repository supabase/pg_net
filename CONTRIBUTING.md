# Contributing

pg_net is OSS. PR and issues are welcome.


## Development

Nix with flakes is required.

### Set up Nix

First, [Install Nix](https://nixos.org/download.html).

#### Enable flakes

Edit `/etc/nix/nix.conf`, add:

```nix.conf
experimental-features = nix-command flakes
```

and restart the daemon, on macOS:

```
sudo launchctl kickstart -k system/org.nixos.nix-daemon
```

#### Use binary cache

If you are a repo member, you can skip building for hours and download packages instead by configuring the `nxpg` binary cache.

1. Go to https://app.cachix.org, log in with Github and create a **personal auth token**.

2. Use auth token:
  ```sh
  nix run nixpkgs#cachix authtoken <token>
  ```

3. Use the cache:
  ```sh
  nix run nixpkgs#cachix use nxpg
  ```

> [!CAUTION]
> DO NOT use `trusted-users` in `/etc/nix/nix.conf` as it [grants root without password](https://nix.dev/manual/nix/stable/command-ref/conf-file.html#conf-trusted-users). Instead, add the binary cache to `extra-substituters` and `extra-trusted-public-keys`.

### Testing

For testing locally, execute:

```bash
# Open a development shell with all deps and tools present
$ nix develop

# test on latest pg
$ xpg test

# test on pg 14
$ xpg -v 14 test

# test on pg 15
$ xpg -v 15 test
```

This will spawn a local db and an nginx server for testing.

The HTTP/2 tests in `test/test_http_retry.py` use a cleartext HTTP/2 server. pg_net only gets HTTP/2 through TLS, so the dev shell sets the test-only `PG_NET_TEST_H2C` variable, which makes pg_net use HTTP/2 over plain TCP for that server's URLs. Outside the dev shell, set `PG_NET_TEST_H2C=1` yourself or those tests are skipped.

To run a single test , set `PYTEST_ARGS` to `-k test_function_name`. For example:

```bash
$ nix develop
$ PYTEST_ARGS="-k test_connect" xpg test
```

Will run the `test_connect` test only. `PYTEST_ARGS` is passed through to pytest, so you can pass other arguments to pytest as well. in fact you can pass any args via `PYTEST_ARGS`. You can e.g. run all tests in a file:

```bash
$ nix develop
$ PYTEST_ARGS="PYTEST_ARGS="test/test_user_db.py" xpg test
```

Will run tests in `test/test_user_db.py`, or:

### Writing new tests
Currently the test suite uses SQLAlchemy for many tests. We are moving away from SQLAlchemy and towards using psycopg directly. Please do not write any new tests using SQLAlchemy.

### Debugging

You can turn on logging level to see curl traces with

```
$ export LOG_MIN_MESSAGES=debug2
```

```sql
select net.http_get('http://localhost:3000/projects');

-- * Trying ::1:3000...
-- * connect to ::1 port 3000 failed: Connection refused
-- * Trying 127.0.0.1:3000...
-- * Connected to localhost (127.0.0.1) port 3000 (#0)
-- > GET /projects HTTP/1.1
-- Host: localhost:3000
-- Accept: */*
-- User-Agent: pg_net/0.2
--
-- * Mark bundle as not supporting multiuse
-- < HTTP/1.1 200 OK
-- < Transfer-Encoding: chunked
-- < Date: Fri, 27 Aug 2021 00:14:37 GMT
-- < Server: postgrest/7.0.0 (UNKNOWN)
-- < Content-Type: application/json; charset=utf-8
-- < Content-Range: 0-58/*
-- < Content-Location: /projects
-- <
-- * Connection #0 to host localhost left intact
```

### GDB

To debug the background worker, there's a script that wraps GDB. It automatically obtains the pid of the latest started worker:

```
$ nix-shell
$ sudo net-with-gdb
```

## Versioning

Bump the major version when a change breaks existing users. That includes a change in what the
extension grants, because a restore of an older dump installs the new version fresh and then
applies only the grants the administrator made on top. Anything a role had through the old
defaults is gone after the restore. Everything else is a minor or patch bump.

## Load Testing

The `net-loadtest` launchs a temporary db and a nginx server, waiting until a number of requests are done, then reporting results (plus process monitoring) at the end.

It takes up to four optional parameters: the number of requests (GETs), the `pg_net.batch_size`, and a server delay in ms with its standard deviation in ms (normally distributed). Run `net-loadtest --help` for details.

```bash
$ net-loadtest 1000 200
...

## Loadtest results

|   requests |   batch_size | time_taken      |   request_successes |   request_failures | last_failure_error   |
|-----------:|-------------:|:----------------|--------------------:|-------------------:|:---------------------|
|       1000 |          200 | 00:00:04.198886 |                1000 |                  0 |                      |

## Loadtest elapsed seconds vs CPU/MEM

|   Elapsed time |   CPU (%) |   Real (MB) |   Virtual (MB) |
|----------------|-----------|-------------|----------------|
|          0     |         0 |      20.227 |        437.426 |
|          1     |         2 |      20.227 |        437.566 |
|          2.001 |         4 |      20.418 |        437.566 |
|          3.002 |         3 |      20.418 |        437.566 |
```
