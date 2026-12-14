#ifndef CORE_H
#define CORE_H

#define DEFAULT_MAX_TIMEOUT_MS 600000
// seconds, same as libcurl's default for CURLOPT_MAXAGE_CONN
#define DEFAULT_MAX_IDLE_CONN_AGE 118

// pg_net.max_timeout_ms
extern int guc_max_timeout_ms;

// pg_net.max_idle_conn_age
extern int guc_max_idle_conn_age;

typedef enum {
  WS_NOT_YET = 1,
  WS_RUNNING,
  WS_EXITED,
} WorkerStatus;

// The state of the background worker stored in shared memory.
// It is used to communicate between the background worker process
// and other backends.
typedef struct {
  pg_atomic_uint32 got_restart;
  pg_atomic_uint32 should_wake;
  pg_atomic_uint32 status;
  Latch *volatile shared_latch;
  ConditionVariable cv; // required to publish the state of the worker to other backends
} WorkerState;

// A row coming from the http_request_queue
typedef struct {
  int64         id;
  Datum         method;
  Datum         url;
  int32         timeout_milliseconds;
  NullableDatum headersBin;
  NullableDatum bodyBin;
  NullableDatum created; // isnull when the row predates the created column or the column is absent
} RequestQueueRow;

// What happened to a request, used for the SLI counters
typedef enum {
  NET_OUTCOME_SUCCESS = 0, // CURLE_OK and http status < 500 (4xx counts as delivered)
  NET_OUTCOME_HTTP_5XX,    // CURLE_OK and http status >= 500
  NET_OUTCOME_TIMEOUT,
  NET_OUTCOME_DNS_ERROR,
  NET_OUTCOME_CONNECT_ERROR,
  NET_OUTCOME_TLS_ERROR,
  NET_OUTCOME_TRANSFER_ERROR,
  NET_OUTCOME_INTERNAL_ERROR,
  NET_OUTCOME_REJECTED, // rejected before being sent
  NET_OUTCOME_COUNT,
} NetOutcome;

// Upper bounds in seconds of the queue wait histogram buckets, the last one is +Inf
#define NET_QUEUE_WAIT_BUCKETS 11
extern const double net_queue_wait_bounds[NET_QUEUE_WAIT_BUCKETS - 1];

// Counters kept in shared memory. The worker is the only writer (atomic adds, no locks),
// readers use pg_atomic_read_u64. The histogram buckets are stored non-cumulative.
typedef struct {
  pg_atomic_uint64 responses[NET_OUTCOME_COUNT];
  pg_atomic_uint64 batches;
  pg_atomic_uint64 batches_aborted;
  pg_atomic_uint64 requests_aborted;
  pg_atomic_uint64 worker_starts;
  pg_atomic_uint64 queue_wait_buckets[NET_QUEUE_WAIT_BUCKETS];
  pg_atomic_uint64 queue_wait_sum_us;
  pg_atomic_uint64 queue_wait_count;
  TimestampTz      stats_reset;
} NetStats;

// Per batch accumulator. It lives on the stack and is only flushed to shared memory after the
// batch transaction commits, since an aborted batch is retried.
typedef struct {
  uint64 responses[NET_OUTCOME_COUNT];
  uint64 queue_wait_buckets[NET_QUEUE_WAIT_BUCKETS];
  uint64 queue_wait_sum_us;
  uint64 queue_wait_count;
  uint64 requests_consumed;
} BatchStats;

void  net_stats_init(NetStats *stats);
void  batch_stats_record_wait(BatchStats *bs, int64 wait_us);
void  net_stats_flush(NetStats *stats, const BatchStats *bs);
char *net_stats_to_json(const NetStats *stats, bool worker_up);

// The curl easy handle plus additional data, this acts for both the request and
// response cycle
typedef struct {
  int64              id;
  StringInfo         body;
  struct curl_slist *request_headers;
  int32              timeout_milliseconds;
  char              *url;
  char              *req_body;
  char              *method;
  CURL              *ez_handle;
  char              *rejected_reason; // set when the request must not be sent
} CurlHandle;

uint64 delete_expired_responses(char *ttl, int batch_size);

uint64 consume_request_queue(const int batch_size, Oid queue_relid);

RequestQueueRow get_request_queue_row(HeapTuple spi_tupval, TupleDesc spi_tupdesc);

void set_curl_mhandle(CURLM *curl_mhandle);

NetOutcome insert_response(CurlHandle *handle, CURLcode curl_return_code);
NetOutcome insert_rejected_response(CurlHandle *handle);

void init_curl_handle(CurlHandle *handle, RequestQueueRow row);

void pfree_handle(CurlHandle *handle);

#endif
