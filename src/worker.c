#include <errno.h>
#include <inttypes.h>
#include <string.h>
#include <unistd.h>

#define PG_PRELUDE_IMPL
#include "pg_prelude.h"

#include "curl_prelude.h"

#include "core.h"
#include "errors.h"
#include "event.h"
#include "util.h"

#define MIN_LIBCURL_VERSION_NUM                                                                    \
  0x075300 // This is the 7.83.0 version in hex as defined in curl/curlver.h
#define REQUIRED_LIBCURL_ERR_MSG                                                                   \
  "libcurl >= 7.83.0 is required, we use the curl_easy_nextheader() function added in this "       \
  "version"
_Static_assert(LIBCURL_VERSION_NUM,
               REQUIRED_LIBCURL_ERR_MSG); // test for older libcurl versions that don't even have
                                          // LIBCURL_VERSION_NUM defined (e.g. libcurl 6.5).
_Static_assert(LIBCURL_VERSION_NUM >= MIN_LIBCURL_VERSION_NUM, REQUIRED_LIBCURL_ERR_MSG);

PG_MODULE_MAGIC;

typedef enum {
  WORKER_WAIT_NO_TIMEOUT,
  WORKER_WAIT_ONE_SECOND,
} WorkerWait;

static WorkerState *worker_state = NULL;
static NetStats    *net_stats    = NULL;

// Set while a batch transaction is open with consumed requests; if the worker exits in this window
// the transaction rolls back and the requests will be re-sent.
static bool   batch_in_flight         = false;
static uint64 batch_inflight_requests = 0;

// dummy storage for the pg_net.stats GUC, the value comes from the show hook
static char  *guc_stats_dummy         = NULL;
static CURLM *curl_mhandle            = NULL;
static bool   curl_global_initialized = false;

static const int    curl_handle_event_timeout_ms = 1000;
static const int    net_worker_restart_time_sec  = 1;
static const long   no_timeout                   = -1L;
static bool         wake_commit_cb_active        = false;
static bool         wake_commit_cb_registered    = false;
static const size_t total_extension_tables       = 2;

static char *guc_ttl;
static int   guc_batch_size;
static char *guc_database_name;
static char *guc_username;

#if PG15_GTE
static shmem_request_hook_type prev_shmem_request_hook = NULL;
#endif

static shmem_startup_hook_type prev_shmem_startup_hook = NULL;
static volatile sig_atomic_t   got_sighup              = false;

void _PG_init(void);

#if PG_VERSION_NUM >= 180000
PGDLLEXPORT pg_noreturn void pg_net_worker(Datum main_arg);
#else
PGDLLEXPORT void pg_net_worker(Datum main_arg) pg_attribute_noreturn();
#endif

/*
 * Set the shared latch.
 *
 * It avoids a narrow race condition in which the latch is set to
 * NULL by the pg_net background worker between checking the latch
 * pointer for null and calling SetLatch. To avoid this race the
 * shared_latch in the WorkerState struct is marked as a volatile
 * pointer. This volatile pointer is then loaded once in this
 * function and only that loaded value is then checked for NULL
 * and passed to SetLatch.
 */
static void SetSharedLatch(void) {
  Latch *latch = worker_state->shared_latch;
  if (latch) SetLatch(latch);
}

PG_FUNCTION_INFO_V1(worker_restart);
Datum worker_restart(__attribute__((unused)) PG_FUNCTION_ARGS) {
  bool result = DatumGetBool(DirectFunctionCall1(pg_reload_conf, (Datum)NULL)); // reload the config
  pg_atomic_write_u32(&worker_state->got_restart, 1);
  SetSharedLatch();
  PG_RETURN_BOOL(result); // TODO is not necessary to return a bool here, but we do it to maintain
                          // backward compatibility
}

static void wait_until_state(WorkerState *ws, WorkerStatus expected_status) {
  if (pg_atomic_read_u32(&ws->status) ==
      expected_status) // fast return without sleeping, in case condition is fulfilled
    return;

  ConditionVariablePrepareToSleep(&ws->cv);
  while (pg_atomic_read_u32(&ws->status) != expected_status) {
    ConditionVariableSleep(&ws->cv, PG_WAIT_EXTENSION);
  }
  ConditionVariableCancelSleep();
}

PG_FUNCTION_INFO_V1(wait_until_running);
Datum wait_until_running(__attribute__((unused)) PG_FUNCTION_ARGS) {
  wait_until_state(worker_state, WS_RUNNING);

  PG_RETURN_VOID();
}

// only wake at commit time to prevent excessive and unnecessary wakes.
// e.g only one wake when doing `select
// net.http_get('http://localhost:8080/pathological?status=200') from generate_series(1,100000);`
static void wake_at_commit(XactEvent event, __attribute__((unused)) void *arg) {
  elog(DEBUG2, "pg_net xact callback received: %s", xact_event_name(event));

  switch (event) {
  case XACT_EVENT_COMMIT:
  case XACT_EVENT_PARALLEL_COMMIT:
    if (wake_commit_cb_active) {
      uint32 expected = 0;
      bool   success  = pg_atomic_compare_exchange_u32(&worker_state->should_wake, &expected, 1);

      if (success) {
        // only wake the worker on first put, so if many concurrent wakes come we only
        // wake once
        SetSharedLatch();
      }

      wake_commit_cb_active = false;
    }
    break;
  // TODO: `PREPARE TRANSACTION 'xx';` and `COMMIT PREPARED TRANSACTION 'xx';` do not wake the
  // worker automatically, they require a manual `net.wake()` These are disabled by default and
  // rarely used, see `max_prepared_transactions`
  // https://www.postgresql.org/docs/17/runtime-config-resource.html#GUC-MAX-PREPARED-TRANSACTIONS
  case XACT_EVENT_PREPARE:
  // abort the callback on rollback
  case XACT_EVENT_ABORT         :
  case XACT_EVENT_PARALLEL_ABORT: wake_commit_cb_active = false; break;
  default                       : break;
  }
}

PG_FUNCTION_INFO_V1(wake);
Datum wake(__attribute__((unused)) PG_FUNCTION_ARGS) {
  // RegisterXactCallback appends a new entry to a backend-wide list on every call and never
  // deduplicates, so it must be called at most once per backend. Otherwise every transaction that
  // calls wake() leaks one entry in TopMemoryContext and CallXactCallbacks gets slower on every
  // transaction of this backend for the rest of its life. `wake_commit_cb_active` is the
  // per-transaction gate that decides whether the callback does anything at commit.
  if (!wake_commit_cb_registered) {
    RegisterXactCallback(wake_at_commit, NULL);
    wake_commit_cb_registered = true;
  }

  wake_commit_cb_active = true;

  PG_RETURN_VOID();
}

static void handle_sigterm(PG_SIGNAL_PARAMS) {
  int save_errno = errno;
  pg_atomic_write_u32(&worker_state->got_restart, 1);
  SetSharedLatch();
  errno = save_errno;
}

static void handle_sighup(PG_SIGNAL_PARAMS) {
  int save_errno = errno;
  got_sighup     = true;
  SetSharedLatch();
  errno = save_errno;
}

static void publish_state(WorkerStatus s) {
  pg_atomic_write_u32(&worker_state->status, (uint32)s);
  ConditionVariableBroadcast(&worker_state->cv);
}

static void net_on_exit(__attribute__((unused)) int code, __attribute__((unused)) Datum arg) {
  if (batch_in_flight && net_stats) {
    pg_atomic_fetch_add_u64(&net_stats->batches_aborted, 1);
    pg_atomic_fetch_add_u64(&net_stats->requests_aborted, batch_inflight_requests);
    batch_in_flight = false;
  }

  pg_atomic_write_u32(&worker_state->should_wake,
                      1); // ensure the remaining work will continue since we'll restart

  worker_state->shared_latch = NULL;

  if (curl_mhandle) {
    curl_multi_cleanup(curl_mhandle);
    curl_mhandle = NULL;
  }
  if (curl_global_initialized) {
    curl_global_cleanup();
    curl_global_initialized = false;
  }

  // Must be closed after curl cleanup functions because they depend
  // on epfd being valid
  event_monitor_close();
}

// wait according to the wait type while ensuring interrupts are processed while waiting
static void wait_while_processing_interrupts(WorkerWait ww, bool *should_restart) {
  switch (ww) {
  case WORKER_WAIT_NO_TIMEOUT:
    WaitLatch(worker_state->shared_latch, WL_LATCH_SET | WL_EXIT_ON_PM_DEATH, no_timeout,
              PG_WAIT_EXTENSION);
    ResetLatch(worker_state->shared_latch);
    break;
  case WORKER_WAIT_ONE_SECOND:
    WaitLatch(worker_state->shared_latch, WL_LATCH_SET | WL_TIMEOUT | WL_EXIT_ON_PM_DEATH, 1000,
              PG_WAIT_EXTENSION);
    ResetLatch(worker_state->shared_latch);
    break;
  }

  CHECK_FOR_INTERRUPTS();

  if (got_sighup) {
    got_sighup = false;
    ProcessConfigFile(PGC_SIGHUP);
  }

  if (pg_atomic_exchange_u32(&worker_state->got_restart, 0)) {
    *should_restart = true;
  }
}

static bool is_extension_locked(Oid ext_table_oids[static total_extension_tables]) {
  Oid net_oid = get_namespace_oid("net", true);

  if (!OidIsValid(net_oid)) {
    return false;
  }

  Oid queue_oid = get_relname_relid("http_request_queue", net_oid);
  Oid resp_oid  = get_relname_relid("_http_response", net_oid);

  /*
   * The "net" schema can exist without the extension tables, e.g. when another
   * extension is installed into a schema named "net". ConditionalLockRelationOid
   * doesn't validate the oid, so locking InvalidOid would succeed and the worker
   * would crash loop on the queries that follow.
   */
  if (!OidIsValid(queue_oid) || !OidIsValid(resp_oid)) {
    ereport(WARNING,
            errmsg("schema \"net\" exists but the pg_net extension tables are missing, skipping "
                   "request processing"),
            errhint("The schema \"net\" might be used by another extension or be left over from a "
                    "partially dropped pg_net installation."));
    return false;
  }

  bool is_locked = ConditionalLockRelationOid(queue_oid, AccessShareLock) &&
                   ConditionalLockRelationOid(resp_oid, AccessShareLock);

  if (is_locked) {
    ext_table_oids[0] = queue_oid;
    ext_table_oids[1] = resp_oid;
  }

  return is_locked;
}

static void unlock_extension(Oid ext_table_oids[static total_extension_tables]) {
  UnlockRelationOid(ext_table_oids[0], AccessShareLock);
  UnlockRelationOid(ext_table_oids[1], AccessShareLock);
}

void pg_net_worker(__attribute__((unused)) Datum main_arg) {
  worker_state->shared_latch = &MyProc->procLatch;
  on_proc_exit(net_on_exit, 0);

  pqsignal(SIGTERM, handle_sigterm);
  pqsignal(SIGHUP, handle_sighup);
  BackgroundWorkerUnblockSignals();

  BackgroundWorkerInitializeConnection(guc_database_name, guc_username, 0);
  pgstat_report_appname("pg_net " EXTVERSION); // set appname for pg_stat_activity

  elog(INFO,
       "pg_net worker started with a config of: pg_net.ttl=%s, pg_net.batch_size=%d, "
       "pg_net.username=%s, pg_net.database_name=%s",
       guc_ttl, guc_batch_size, guc_username, guc_database_name);

  int curl_ret = curl_global_init(CURL_GLOBAL_ALL);
  if (curl_ret != CURLE_OK)
    ereport(ERROR, errmsg("curl_global_init() returned %s\n", curl_easy_strerror(curl_ret)));
  curl_global_initialized = true;

  event_monitor_init();

  curl_mhandle = curl_multi_init();
  if (!curl_mhandle) ereport(ERROR, errmsg("curl_multi_init()"));

  set_curl_mhandle(curl_mhandle);

  publish_state(WS_RUNNING);
  pg_atomic_fetch_add_u64(&net_stats->worker_starts, 1);

  // Initial state: we go straight into the outer loop and wait for a wake.
  pgstat_report_activity(STATE_IDLE, NULL);

  bool worker_should_restart = false;

  do {

    uint32 expected = 1;
    if (!pg_atomic_compare_exchange_u32(&worker_state->should_wake, &expected, 0)) {
      elog(DEBUG1, "pg_net worker waiting for wake");
      wait_while_processing_interrupts(WORKER_WAIT_NO_TIMEOUT, &worker_should_restart);
      continue;
    }

    pgstat_report_activity(STATE_RUNNING, NULL);

    uint64 requests_consumed = 0;
    uint64 expired_responses = 0;

    do {
      BatchStats batch_stats = {0};

      SetCurrentStatementStartTimestamp();
      StartTransactionCommand();
      PushActiveSnapshot(GetTransactionSnapshot());

      Oid ext_table_oids[total_extension_tables];

      if (!is_extension_locked(ext_table_oids)) {
        elog(DEBUG1, "pg_net extension not loaded");
        PopActiveSnapshot();
        AbortCurrentTransaction();
        break;
      }

      int ret = SPI_connect();
      if (ret != SPI_OK_CONNECT) elog(ERROR, "SPI_connect failed with error %d", ret);

      expired_responses = delete_expired_responses(guc_ttl, guc_batch_size);

      elog(DEBUG1, "Deleted " UINT64_FORMAT " expired rows", expired_responses);

      requests_consumed = consume_request_queue(guc_batch_size, ext_table_oids[0]);

      elog(DEBUG1, "Consumed " UINT64_FORMAT " request rows", requests_consumed);

      if (requests_consumed > 0) {
        batch_in_flight               = true;
        batch_inflight_requests       = requests_consumed;
        batch_stats.requests_consumed = requests_consumed;

        TimestampTz dispatch_ts = GetCurrentTimestamp();

        CurlHandle *handles = palloc(mul_size(sizeof(CurlHandle), requests_consumed));

        // insert_rejected_response() runs SPI, which resets SPI_tuptable, so keep our own pointer
        // to the consumed rows
        SPITupleTable *queue_rows = SPI_tuptable;

        // initialize curl handles
        int running_handles = 0;
        for (size_t j = 0; j < requests_consumed; j++) {
          RequestQueueRow row = get_request_queue_row(queue_rows->vals[j], queue_rows->tupdesc);

          if (!row.created.isnull)
            batch_stats_record_wait(&batch_stats,
                                    dispatch_ts - DatumGetTimestampTz(row.created.value));

          init_curl_handle(&handles[j], row);

          if (handles[j].rejected_reason) {
            batch_stats.responses[insert_rejected_response(&handles[j])]++;
            continue;
          }

          EREPORT_MULTI(curl_multi_add_handle(curl_mhandle, handles[j].ez_handle));
          running_handles++;
        }

        // start curl event loop
        int   maxevents = requests_consumed + 1; // 1 extra for the timer
        event events[maxevents];

        // run while there are curl handles, some won't finish in a single iteration
        // since they could be slow and waiting for a timeout
        while (running_handles > 0) {
          int nfds = wait_event(events, maxevents, curl_handle_event_timeout_ms);

          if (nfds < 0) {
            int save_errno = errno;
            // EINTR is returned when a signal is delivered to the process while
            // it's waiting inside `wait_event` (`epoll_wait`/`kqueue` to be precise).
            // This could be SIGTRAP from GDB or SIGHUP from a pg_reload_conf call (or
            // any other signal). In any case, we need to retry the `wait_event` call,
            // hence we continue.
            if (save_errno == EINTR) {
              elog(DEBUG1, "wait_event() got %s, continuing", strerror(save_errno));
              continue;
            } else {
              ereport(ERROR, errmsg("wait_event() failed: %s", strerror(save_errno)));
              break;
            }
          }

          for (int i = 0; i < nfds; i++) {
            if (is_timer(events[i])) {
              EREPORT_MULTI(
                  curl_multi_socket_action(curl_mhandle, CURL_SOCKET_TIMEOUT, 0, &running_handles));
            } else {
              int curl_event = get_curl_event(events[i]);
              int sockfd     = get_socket_fd(events[i]);

              EREPORT_MULTI(
                  curl_multi_socket_action(curl_mhandle, sockfd, curl_event, &running_handles));
            }
          }

          // insert finished responses
          CURLMsg *msg       = NULL;
          int      msgs_left = 0;
          while ((msg = curl_multi_info_read(curl_mhandle, &msgs_left))) {
            if (msg->msg == CURLMSG_DONE) {
              CurlHandle *handle = NULL;
              EREPORT_CURL_GETINFO(msg->easy_handle, CURLINFO_PRIVATE, &handle);
              batch_stats.responses[insert_response(handle, msg->data.result)]++;
            } else {
              ereport(ERROR, errmsg("curl_multi_info_read(), CURLMsg=%d\n", msg->msg));
            }
          }

          elog(DEBUG1, "Pending curl running_handles: %d", running_handles);
        }

        // cleanup
        for (uint64 i = 0; i < requests_consumed; i++) {
          if (!handles[i].rejected_reason) {
            EREPORT_MULTI(curl_multi_remove_handle(curl_mhandle, handles[i].ez_handle));
          }

          curl_easy_cleanup(handles[i].ez_handle);

          pfree_handle(&handles[i]);
        }

        pfree(handles);
      }

      ret = SPI_finish();
      if (ret != SPI_OK_FINISH) elog(ERROR, "SPI_finish failed with error %d", ret);

      unlock_extension(ext_table_oids);

      PopActiveSnapshot();
      CommitTransactionCommand();

      // Only now are the outcomes final, an aborted batch is retried and must not be counted
      net_stats_flush(net_stats, &batch_stats);
      batch_in_flight = false;

      // Background workers that modify tables must flush their pending
      // pgstat counters themselves. Regular user backends do this
      // automatically after each query via the main loop in
      // tcop/postgres.c; background workers have no equivalent. Without
      // this call, per-write counters (n_tup_ins, n_tup_del,
      // n_mod_since_analyze) for the worker's writes never reach shared
      // stats.
      pgstat_report_stat(false);

      // slow down queue processing to avoid using too much CPU
      wait_while_processing_interrupts(WORKER_WAIT_ONE_SECOND, &worker_should_restart);

    } while (!worker_should_restart && (requests_consumed > 0 || expired_responses > 0));

    // Inner loop drained; back to waiting for the next wake.
    pgstat_report_activity(STATE_IDLE, NULL);

  } while (!worker_should_restart);

  publish_state(WS_EXITED);

  // causing a failure on exit will make the postmaster process restart the bg worker
  proc_exit(EXIT_FAILURE);
}

// GUC check hook for pg_net.ttl. The value is parsed with interval_in so that an invalid value is
// rejected at SET/ALTER SYSTEM/config-reload time instead of making the worker fail when it tries
// to delete expired responses. Negative intervals are rejected too since they'd expire every
// response immediately.
static bool check_ttl(char **newval, __attribute__((unused)) void **extra,
                      __attribute__((unused)) GucSource source) {
  if (*newval == NULL) return true;

  MemoryContext ccxt      = CurrentMemoryContext;
  Datum         ttl_datum = (Datum)0;
  bool          parsed    = false;

  PG_TRY();
  {
    ttl_datum = DirectFunctionCall3(interval_in, CStringGetDatum(*newval),
                                    ObjectIdGetDatum(InvalidOid), Int32GetDatum(-1));
    parsed    = true;
  }
  PG_CATCH();
  {
    MemoryContextSwitchTo(ccxt);
    ErrorData *edata = CopyErrorData();
    FlushErrorState();
    GUC_check_errdetail("%s", edata->message);
    FreeErrorData(edata);
  }
  PG_END_TRY();

  if (!parsed) return false;

  Datum zero = DirectFunctionCall3(interval_in, CStringGetDatum("0"), ObjectIdGetDatum(InvalidOid),
                                   Int32GetDatum(-1));

  if (DatumGetInt32(DirectFunctionCall2(interval_cmp, ttl_datum, zero)) < 0) {
    GUC_check_errdetail("\"%s\" is a negative interval", *newval);
    return false;
  }

  return true;
}

static Size net_memsize(void) {
  return add_size(MAXALIGN(sizeof(WorkerState)), MAXALIGN(sizeof(NetStats)));
}

#if PG15_GTE
static void net_shmem_request(void) {
  if (prev_shmem_request_hook) prev_shmem_request_hook();

  RequestAddinShmemSpace(net_memsize());
}
#endif

static void net_shmem_startup(void) {
  if (prev_shmem_startup_hook) prev_shmem_startup_hook();

  bool found;

  LWLockAcquire(AddinShmemInitLock, LW_EXCLUSIVE);

  worker_state = ShmemInitStruct("pg_net worker state", sizeof(WorkerState), &found);

  if (!found) {
    pg_atomic_init_u32(&worker_state->got_restart, 0);
    pg_atomic_init_u32(&worker_state->status, WS_NOT_YET);
    pg_atomic_init_u32(&worker_state->should_wake, 1);
    worker_state->shared_latch = NULL;

    ConditionVariableInit(&worker_state->cv);
  }

  net_stats = ShmemInitStruct("pg_net stats", sizeof(NetStats), &found);

  if (!found) {
    MemSet(net_stats, 0, sizeof(NetStats));
    net_stats_init(net_stats);
  }

  LWLockRelease(AddinShmemInitLock);
}

// Show hook for pg_net.stats. Safe to call when shared memory isn't attached.
static const char *show_stats(void) {
  if (net_stats == NULL || worker_state == NULL) return "";

  bool worker_up = pg_atomic_read_u32(&worker_state->status) == WS_RUNNING;

  return net_stats_to_json(net_stats, worker_up);
}

// Reject any attempt to set pg_net.stats, only the boot value is accepted
static bool check_stats(__attribute__((unused)) char **newval, __attribute__((unused)) void **extra,
                        GucSource source) {
  if (source == PGC_S_DEFAULT) return true;

  GUC_check_errmsg("parameter \"pg_net.stats\" cannot be changed");
  return false;
}

PG_FUNCTION_INFO_V1(stats_fn);
Datum stats_fn(__attribute__((unused)) PG_FUNCTION_ARGS) {
  if (net_stats == NULL || worker_state == NULL) PG_RETURN_NULL();

  bool worker_up = pg_atomic_read_u32(&worker_state->status) == WS_RUNNING;

  char *json = net_stats_to_json(net_stats, worker_up);

  PG_RETURN_DATUM(DirectFunctionCall1(jsonb_in, CStringGetDatum(json)));
}

void _PG_init(void) {
  if (IsBinaryUpgrade) {
    return;
  }

  if (!process_shared_preload_libraries_in_progress) {
    ereport(ERROR, errmsg("pg_net is not in shared_preload_libraries"),
            errhint("Add pg_net to the shared_preload_libraries "
                    "configuration variable in postgresql.conf."));
  }

  RegisterBackgroundWorker(&(BackgroundWorker){
    .bgw_flags         = BGWORKER_SHMEM_ACCESS | BGWORKER_BACKEND_DATABASE_CONNECTION,
    .bgw_start_time    = BgWorkerStart_RecoveryFinished,
    .bgw_library_name  = "pg_net",
    .bgw_function_name = "pg_net_worker",
    .bgw_name          = "pg_net " EXTVERSION " worker",
    .bgw_restart_time  = net_worker_restart_time_sec,
  });

#if PG15_GTE
  prev_shmem_request_hook = shmem_request_hook;
  shmem_request_hook      = net_shmem_request;
#else
  RequestAddinShmemSpace(net_memsize());
#endif

  prev_shmem_startup_hook = shmem_startup_hook;
  shmem_startup_hook      = net_shmem_startup;

  DefineCustomStringVariable("pg_net.ttl", "time to live for request/response rows",
                             "should be a valid, non-negative interval", &guc_ttl, "6 hours",
                             PGC_SIGHUP, 0, check_ttl, NULL, NULL);

  DefineCustomIntVariable(
      "pg_net.batch_size", "number of requests executed in one iteration of the background worker",
      NULL, &guc_batch_size, 200, 0, PG_INT16_MAX, PGC_SIGHUP, 0, NULL, NULL, NULL);

  DefineCustomIntVariable(
      "pg_net.max_timeout_ms", "upper bound for the timeout_milliseconds of a request", NULL,
      &guc_max_timeout_ms, DEFAULT_MAX_TIMEOUT_MS, 1, PG_INT32_MAX, PGC_SUSET, 0, NULL, NULL, NULL);

  DefineCustomIntVariable(
      "pg_net.max_idle_conn_age",
      "max idle time in seconds a pooled connection stays eligible for reuse", NULL,
      &guc_max_idle_conn_age, DEFAULT_MAX_IDLE_CONN_AGE, 1, PG_INT32_MAX, PGC_SIGHUP, GUC_UNIT_S, NULL, NULL, NULL);

  DefineCustomStringVariable("pg_net.database_name", "Database where the worker will connect to",
                             NULL, &guc_database_name, "postgres", PGC_SU_BACKEND, 0, NULL, NULL,
                             NULL);

  DefineCustomStringVariable("pg_net.stats", "JSON snapshot of the pg_net SLI counters", NULL,
                             &guc_stats_dummy, "", PGC_SUSET,
                             GUC_NO_SHOW_ALL | GUC_NO_RESET_ALL | GUC_NOT_IN_SAMPLE |
                                 GUC_DISALLOW_IN_FILE | GUC_SUPERUSER_ONLY,
                             check_stats, NULL, show_stats);

  DefineCustomStringVariable("pg_net.username", "Connection user for the worker", NULL,
                             &guc_username, NULL, PGC_SU_BACKEND, 0, NULL, NULL, NULL);
}
