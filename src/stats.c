#include <string.h>

#include "pg_prelude.h"

#include "curl_prelude.h"

#include "core.h"

#include <utils/timestamp.h>

const double net_queue_wait_bounds[NET_QUEUE_WAIT_BUCKETS - 1] = {0.1, 0.25, 0.5, 1,  2.5,
                                                                  5,   10,   30,  60, 300};

static const char *const outcome_names[NET_OUTCOME_COUNT] = {
  [NET_OUTCOME_SUCCESS]        = "success",
  [NET_OUTCOME_HTTP_5XX]       = "http_5xx",
  [NET_OUTCOME_TIMEOUT]        = "timeout",
  [NET_OUTCOME_DNS_ERROR]      = "dns_error",
  [NET_OUTCOME_CONNECT_ERROR]  = "connect_error",
  [NET_OUTCOME_TLS_ERROR]      = "tls_error",
  [NET_OUTCOME_TRANSFER_ERROR] = "transfer_error",
  [NET_OUTCOME_INTERNAL_ERROR] = "internal_error",
  [NET_OUTCOME_REJECTED]       = "rejected",
};

void net_stats_init(NetStats *stats) {
  for (int i = 0; i < NET_OUTCOME_COUNT; i++)
    pg_atomic_init_u64(&stats->responses[i], 0);
  for (int i = 0; i < NET_QUEUE_WAIT_BUCKETS; i++)
    pg_atomic_init_u64(&stats->queue_wait_buckets[i], 0);
  pg_atomic_init_u64(&stats->batches, 0);
  pg_atomic_init_u64(&stats->batches_aborted, 0);
  pg_atomic_init_u64(&stats->requests_aborted, 0);
  pg_atomic_init_u64(&stats->worker_starts, 0);
  pg_atomic_init_u64(&stats->queue_wait_sum_us, 0);
  pg_atomic_init_u64(&stats->queue_wait_count, 0);
  stats->stats_reset = GetCurrentTimestamp();
}

void batch_stats_record_wait(BatchStats *bs, int64 wait_us) {
  if (wait_us < 0) wait_us = 0; // clock skew between enqueuer and worker
  double secs = (double)wait_us / 1000000.0;

  int bucket = 0;
  while (bucket < NET_QUEUE_WAIT_BUCKETS - 1 && secs > net_queue_wait_bounds[bucket])
    bucket++;

  bs->queue_wait_buckets[bucket]++;
  bs->queue_wait_sum_us += (uint64)wait_us;
  bs->queue_wait_count++;
}

// Must only be called after the batch transaction committed
void net_stats_flush(NetStats *stats, const BatchStats *bs) {
  if (bs->requests_consumed > 0) pg_atomic_fetch_add_u64(&stats->batches, 1);

  for (int i = 0; i < NET_OUTCOME_COUNT; i++)
    if (bs->responses[i]) pg_atomic_fetch_add_u64(&stats->responses[i], bs->responses[i]);

  for (int i = 0; i < NET_QUEUE_WAIT_BUCKETS; i++)
    if (bs->queue_wait_buckets[i])
      pg_atomic_fetch_add_u64(&stats->queue_wait_buckets[i], bs->queue_wait_buckets[i]);

  if (bs->queue_wait_sum_us)
    pg_atomic_fetch_add_u64(&stats->queue_wait_sum_us, bs->queue_wait_sum_us);
  if (bs->queue_wait_count) pg_atomic_fetch_add_u64(&stats->queue_wait_count, bs->queue_wait_count);
}

// Returns a palloc'd JSON string. The reads are not a consistent snapshot, the histogram count is
// derived from the +Inf bucket so it is always self-consistent.
char *net_stats_to_json(const NetStats *stats, bool worker_up) {
  StringInfoData buf;
  initStringInfo(&buf);

  // TimestampTz is microseconds since 2000-01-01, convert to unix epoch seconds
  double reset_epoch =
      (double)(stats->stats_reset + ((POSTGRES_EPOCH_JDATE - UNIX_EPOCH_JDATE) * USECS_PER_DAY)) /
      1000000.0;

  appendStringInfo(&buf,
                   "{\"v\":1,\"worker_up\":%d,\"stats_reset\":%.6f,\"worker_starts\":" UINT64_FORMAT
                   ",\"batches\":" UINT64_FORMAT ",\"batches_aborted\":" UINT64_FORMAT
                   ",\"requests_aborted\":" UINT64_FORMAT ",\"responses\":{",
                   worker_up ? 1 : 0, reset_epoch,
                   pg_atomic_read_u64((pg_atomic_uint64 *)&stats->worker_starts),
                   pg_atomic_read_u64((pg_atomic_uint64 *)&stats->batches),
                   pg_atomic_read_u64((pg_atomic_uint64 *)&stats->batches_aborted),
                   pg_atomic_read_u64((pg_atomic_uint64 *)&stats->requests_aborted));

  for (int i = 0; i < NET_OUTCOME_COUNT; i++)
    appendStringInfo(&buf, "%s\"%s\":" UINT64_FORMAT, i ? "," : "", outcome_names[i],
                     pg_atomic_read_u64((pg_atomic_uint64 *)&stats->responses[i]));

  appendStringInfoString(&buf, "},\"queue_wait\":{\"buckets\":{");

  uint64 cumulative = 0;
  for (int i = 0; i < NET_QUEUE_WAIT_BUCKETS; i++) {
    cumulative += pg_atomic_read_u64((pg_atomic_uint64 *)&stats->queue_wait_buckets[i]);
    if (i < NET_QUEUE_WAIT_BUCKETS - 1)
      appendStringInfo(&buf, "%s\"%g\":" UINT64_FORMAT, i ? "," : "", net_queue_wait_bounds[i],
                       cumulative);
    else
      appendStringInfo(&buf, ",\"+Inf\":" UINT64_FORMAT, cumulative);
  }

  appendStringInfo(&buf, "},\"sum_seconds\":%.6f,\"count\":" UINT64_FORMAT "}}",
                   (double)pg_atomic_read_u64((pg_atomic_uint64 *)&stats->queue_wait_sum_us) /
                       1000000.0,
                   cumulative);

  return buf.data;
}
