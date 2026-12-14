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
  Datum         rolename;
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
  char              *rolename;        // set when the request must not be sent
} CurlHandle;

uint64 delete_expired_responses(char *ttl, int batch_size);

uint64 consume_request_queue(const int batch_size);

RequestQueueRow get_request_queue_row(HeapTuple spi_tupval, TupleDesc spi_tupdesc);

void set_curl_mhandle(CURLM *curl_mhandle);

void insert_response(CurlHandle *handle, CURLcode curl_return_code);
void insert_rejected_response(CurlHandle *handle);

void init_curl_handle(CurlHandle *handle, RequestQueueRow row);

void pfree_handle(CurlHandle *handle);

#endif
