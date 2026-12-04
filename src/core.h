#ifndef CORE_H
#define CORE_H

#define DEFAULT_MAX_TIMEOUT_MS 600000

// pg_net.max_timeout_ms
extern int guc_max_timeout_ms;

// Which requests are retried when the server closes a reused connection before responding
typedef enum {
  RETRY_POLICY_OFF,
  RETRY_POLICY_IDEMPOTENT, // GET, DELETE, and requests with an Idempotency-Key header
  RETRY_POLICY_ALWAYS,
} RetryPolicy;

#define DEFAULT_MAX_RETRIES 1
#define MAX_MAX_RETRIES 10

// pg_net.retry_policy
extern int guc_retry_policy;
// pg_net.max_retries
extern int guc_max_retries;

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
} RequestQueueRow;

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
  int                retries;         // times the request was sent again on a new connection
  long               elapsed_ms;      // time used by failed attempts, retries share the timeout
  char *retry_note; // why a failure on a reused connection wasn't retried, added to error_msg
} CurlHandle;

uint64 delete_expired_responses(char *ttl, int batch_size);

uint64 consume_request_queue(const int batch_size);

RequestQueueRow get_request_queue_row(HeapTuple spi_tupval, TupleDesc spi_tupdesc);

void set_curl_mhandle(CURLM *curl_mhandle);

void insert_response(CurlHandle *handle, CURLcode curl_return_code);

bool should_retry(CurlHandle *handle, CURLcode curl_return_code);
void prepare_retry(CurlHandle *handle);
void insert_rejected_response(CurlHandle *handle);

void init_curl_handle(CurlHandle *handle, RequestQueueRow row);

void pfree_handle(CurlHandle *handle);

#endif
