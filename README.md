# orderflow

Order intake and processing backend. REST and gRPC front doors over the same
service layer, DynamoDB as the write of record, an Aurora MySQL projection for
reporting, Redis for cache-aside and distributed rate limiting, and an S3-driven
batch pipeline for daily aggregation.

```mermaid
flowchart LR
    C["clients"] --> ALB["ALB"]
    ALB --> API["api (FastAPI)"]
    SVC["internal services"] -->|gRPC| API2["grpc servicer"]
    API --> DDB[("DynamoDB<br/>write of record")]
    API2 --> DDB
    API --> R[("Redis<br/>cache + limiter")]
    API --> P["RDS Proxy"] --> AUR[("Aurora<br/>read model")]
    S3[("S3 raw/")] -->|event| L["ingest Lambda"] --> DDB
    EB["EventBridge daily"] --> B["batch job"] --> AUR
    B --> S3A[("S3 aggregates/")]
```

Deeper docs: [architecture](./docs/architecture.md) ·
[data model](./docs/data-model.md) · [API contracts](./docs/api.md) ·
[pipelines](./docs/pipelines.md) · [resilience](./docs/resilience.md) ·
[operations](./docs/operations.md)

## Why this shape

Most of the interesting decisions are about *where* work happens:

- **DynamoDB owns writes.** Single-table design (`pk=ORDER#<id>`, `sk=META`,
  `gsi1` = customer timeline) with optimistic locking via a `version` attribute.
  Order ids are the only thing the write path needs to look up, which is exactly
  what a key-value store is good at.
- **Aurora owns reporting.** "Give me every order for customer X sorted by date"
  or "counts by status over 30 days" are scans on DynamoDB and index lookups on
  MySQL. The projection is eventually consistent and reconciled by the batch job.
- **Redis is a cache and a limiter, never a source of truth.** If it goes away,
  reads fall back to L1 and the rate limiter falls back to an in-process bucket.
  Degrading is better than failing for a read path.
- **gRPC is internal.** Batch reads for fulfilment and reporting avoided per-call
  JSON parsing. The public surface stays REST.

## Layout

```
src/orderflow/
  domain/        entities, money, events, errors — no I/O, no AWS imports
  services/      use cases; the only place status transitions are decided
  storage/       adapters: dynamo, mysql, redis_cache, memory
  api/           FastAPI app, routers, middleware, error envelope
  grpc_api/      servicer, interceptors, auth decorator, generated stubs
  ingest/        S3 Lambda: stream, validate, batch-write, DLQ
  batch/         offline aggregation job (ECS Fargate, EventBridge daily)
  patterns/      circuit breaker, retry with jitter, token bucket, LRU, hash ring
  security/      JWT issue/verify, RBAC scopes
  container.py   composition root
infra/
  sql/schema.sql Aurora DDL
  terraform/     VPC, DynamoDB, Aurora, ElastiCache, Lambda, ECS, S3
proto/orderflow/v1/orders.proto
docs/            architecture, data model, API, pipelines, resilience, ops
```

## Running locally

The API runs with in-memory adapters and no external services:

```bash
make install
make run                 # http://127.0.0.1:8000/docs
make grpc                # :50051
```

To exercise the real adapters:

```bash
make compose-up          # MySQL 8, Redis 7, DynamoDB Local + table creation
export ORDERFLOW_ENV=staging
export ORDERFLOW_DYNAMO_ENDPOINT_URL=http://127.0.0.1:8000
make run
```

`ORDERFLOW_ENV=local|test` selects the in-memory container; anything else builds
the AWS adapters from the environment (see `.env.example`).

## Tests

```bash
make test
make test-cov            # fails under 80%
```

247 tests, ~86% line coverage. The interesting ones are not the CRUD tests:

- `tests/unit/test_storage.py` runs the DynamoDB adapter against moto, including
  the conditional-write paths that back optimistic locking.
- `tests/integration/test_read_model.py` runs the Aurora adapter against SQLite,
  so both upsert dialects are executed for real.
- `tests/integration/test_lambda_ingest.py` drives the S3 handler with a fake
  boto3: duplicate delivery, DLQ routing, size guard.
- `tests/integration/test_cache.py` kills Redis mid-test and asserts the fallback.
- `tests/unit/test_patterns.py` covers the circuit breaker state machine, the
  consistent hash ring distribution, and LRU eviction order.

## API

```
POST   /v1/orders                 create (draft)
GET    /v1/orders                 list by customer
GET    /v1/orders/{id}
POST   /v1/orders/{id}/place
POST   /v1/orders/{id}/cancel
POST   /v1/orders/{id}/ship
GET    /v1/stats/orders
GET    /health  /health/ready
POST   /v1/auth/token             dev token minting (API key)
```

Errors use one envelope everywhere: `{code, message, details, request_id}`.
`x-request-id` is echoed or generated per request and appears in the logs.

Status is a small state machine (`draft → placed → reserved → shipped`, plus
`cancelled` from draft/placed). Illegal transitions return 409 with the current
status, not a generic 400.

## gRPC

```protobuf
service OrderService {
  rpc GetOrder(GetOrderRequest) returns (Order);
  rpc BatchGetOrders(BatchGetOrdersRequest) returns (BatchGetOrdersResponse);
  rpc WatchOrders(WatchOrdersRequest) returns (stream OrderEvent);
  rpc GetDailyStats(GetDailyStatsRequest) returns (DailyStats);
}
```

Auth is a decorator that reads `authorization` from call metadata, because
`grpc.aio.ServicerContext` refuses attribute injection. Domain errors map to
status codes in one interceptor.

Regenerate stubs after editing the proto:

```bash
make proto
```

## Batch pipeline

1. Upstream drops JSONL into `s3://<ingest-bucket>/raw/...`.
2. `ingest/handler` streams it, validates record by record, writes in DynamoDB
   batches of 25, and re-queues rejects to `rejects/` with an `AES256` object.
   Idempotency is an `INGEST#<key>#<etag>` marker with a 90-day TTL, because S3
   delivers at least once.
3. `batch/aggregate` runs daily on Fargate: paginated scan for one day, map to
   per-day aggregates, write the summary to S3, upsert Aurora rows. The scan is
   partitioned by day so a re-run is bounded and cheap.

## Money

`Decimal` everywhere, quantised at construction to the currency exponent
(`Money`). Prices are strings in the API and in protobuf. There is no float in
the money path, and a test asserts a float price is rejected with 422.

## Security notes

- JWT HS256 with issuer/audience validation and `exp`/`nbf` checks; roles map to
  scopes, and every route/RPC declares the scope it needs.
- Rate limiting is a Lua token bucket in Redis (atomic across instances) with an
  in-process fallback.
- `/docs` and `/openapi.json` are disabled outside local/test.
- Responses carry `x-content-type-options`, `x-frame-options`,
  `content-security-policy`, `referrer-policy`.
- Sandboxed task definitions, non-root container user, S3 SSE, TLS-only bucket
  policy, and DynamoDB PITR are set in `infra/terraform`.
