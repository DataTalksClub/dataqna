# DataQnA HTTP and PostgreSQL rehearsal

The same image runs two HTTP origins. Route `/admin`, `/admin/*` and
`/auth/*` to the admin origin. Route `/`, `/live`, `/r/*`, `/assets/*`
and `/api/v1/*` to the public origin. The REST API still authorizes each
request, including moderation calls. Both origins expose `/health`, which
checks the PostgreSQL connection and schema. An origin returns 404 for paths
assigned to the other origin.

| Environment | Public | Admin |
| --- | --- | --- |
| `DATAQNA_ROLE` | `public` | `admin` |
| `DATABASE_URL` | Restricted read/write PostgreSQL login | Read-only PostgreSQL login |
| `SITE_URL`, `ROOT_ADMIN` | Same canonical HTTPS site and root grant | Same canonical HTTPS site and root grant |
| `SESSION_SECRET` | Existing signing value from approved secret storage | Same signing value |
| `AUTH_BASE_URL`, `AUTH_CLIENT_ID`, `AUTH_ISSUER`, `AUTH_JWKS_URL`, `AUTH_CALLBACK_URL` | Omit OIDC settings | Existing login provider and registered callback |
| `DATAQNA_TRUSTED_PROXIES` | Comma-separated CIDRs of immediate trusted proxies | Same proxy policy |

Bind both origins privately behind the TLS edge. Preserve the request path,
query, cookies, authorization and response Set-Cookie headers. Configure the
trusted edge to overwrite X-Forwarded-For with one validated client address
for rate limiting. All pages, API responses, redirects, failures and responses
setting cookies use `Cache-Control: no-store`. Successful public assets and QR
images retain their existing cache directives. Include the query string in QR
cache keys because it controls PNG size. Disable access logs that would retain
credentials, callback query strings or user identifiers.

From the repository root, synchronize the `http` dependency group and run
Gunicorn with the relevant environment. Use separate ports when running the
origins on the same host. The Dockerfile uses the same WSGI factory on port
8080.

```sh
uv sync --locked --group http --python 3.12
PYTHONPATH=src:. uv run --no-sync gunicorn --bind 127.0.0.1:8080 --threads 8 --no-control-socket 'local_runtime.wsgi:create_app()'
```

## Baseline and writer fence

Use a dedicated PostgreSQL 16 database. Run management commands with its
schema-owner credentials from private operator infrastructure. Grant the
service roles only the following table and schema permissions, substituting
their role names.

```sql
GRANT USAGE ON SCHEMA dataqna TO dataqna_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON dataqna.items TO dataqna_app;
GRANT SELECT ON dataqna.writer TO dataqna_app;
GRANT USAGE ON SCHEMA dataqna TO dataqna_admin;
GRANT SELECT ON dataqna.items, dataqna.writer TO dataqna_admin;
```

Run the following with `DATABASE_URL` supplied by the operator's secret store.
The input is DynamoDB JSON Lines in export format, each line containing an
`Item` map of AttributeValues. Decompress approved input before streaming.
The copy and verification commands print only counts or a sanitized error.

```sh
uv run --no-sync python -m local_runtime init
uv run --no-sync python -m local_runtime copy < /private/path/fenced-snapshot.jsonl
uv run --no-sync python -m local_runtime verify-copy < /private/path/fenced-snapshot.jsonl
```

COPY stages typed DynamoDB JSON with the original keys, GSI keys and numeric
expiry. It preserves exact decimals, sets, binary and the distinction between
null and missing. An invalid or duplicate row aborts the transaction. Each
successful COPY replaces the entire unopened baseline. Verification compares
both key sets and all typed values, including expired rows. It also checks the
projected index and expiry columns. The file, database and journal require the
same access controls as the source table.

The AWS inventory lists PITR and TTL on this table, with no active stream.
A pre-copy can use an approved point-in-time export. A final full snapshot
during the source write fence or a separately approved and rehearsed capture
must account for all intervening writes and TTL deletions. A paginated
consistent scan with source writes active cannot serve as the final snapshot.
Before opening the target writer, verify the final key census and content,
confirm health and authorization at the private edge, and record the source
fence and baseline. The initial PostgreSQL writer is closed.

```sh
uv run --no-sync python -m local_runtime fence open
```

A request that uses PostgreSQL runs in one serializable transaction. Brief
transaction conflicts retry in the origin. A fenced write returns 503 with
Retry-After. Ordinary reads remain available. Requests that lazily close a room
or touch a bearer key can also return 503 during the fence.

Rows are hidden at their epoch TTL. Schedule bounded physical purge batches
while PostgreSQL holds write authority. Reconcile purge deletes through the
same journal as application deletes. Room grants and pointers keep the TTL
behavior of their existing records.

```sh
uv run --no-sync python -m local_runtime purge --limit 500
```

## Rollback after PostgreSQL writes

1. Fence PostgreSQL before restoring any write traffic to the old origin.
   `fence close` waits for transactions that have acquired write authority
   and prints the final journal watermark. Keep the old source application
   fenced during replay and verification.
2. Run `verify-watermark` with that watermark. The journal stores before and
   after images in the transaction that changes the item. The rollback plan
   takes the first and last image per key, including TTL deletions.
3. In an approved operator runner, call
   `local_runtime.migration.reverse_replay(conn, watermark, dynamodb, table_name)`
   with the private PostgreSQL connection and an explicitly authorized
   low-level DynamoDB client and table. The library never discovers a client
   or credentials. It verifies source images before applying changes, skips
   rows already at the final image and then verifies every affected key with
   consistent reads. Repeat with the same watermark after an interrupted
   replay. An unexpected source change or TTL race leaves both writers fenced
   pending reconciliation. Verify the untouched key census independently.
4. Reopen the old writer and switch the edge only after replay verification
   and the authorized canaries pass. Retain the journal through the agreed
   rollback window. Preserve the old and new restore paths until recovery
   evidence passes.

The opt-in repository test below exercises both origins over loopback HTTP
with a disposable PostgreSQL 16 container and Moto's DynamoDB simulation.
The container uses a private Unix socket, has networking disabled and is
stopped in fixture cleanup. The browser uses Secure cookies in deployment.
The test supplies those cookies explicitly for loopback HTTP and substitutes
the external OIDC token endpoint and claims validation. The existing OIDC
unit tests cover token validation behavior.

```sh
DATAQNA_TEST_POSTGRES=1 DATAQNA_TEST_SESSION=your-session-id \
  uv run --locked --group http --python 3.12 pytest tests/test_postgres_http.py
```

## Bounded synthetic load

With the same disposable database fixture, run the load rehearsal against
two separate loopback Gunicorn processes. Four clients interleave audience
pages, question polls, allow/deny presentation views, static and QR reads,
votes on one shared question, and question submissions. The test stops at
120 HTTP attempts including setup, health and verification. It verifies
durable question and vote counts and checks that a question ETag from one
viewer cannot return 304 for a different viewer representation.

```sh
DATAQNA_TEST_POSTGRES=1 DATAQNA_TEST_LOAD=1 DATAQNA_TEST_SESSION=your-session-id \
  uv run --locked --group http --python 3.12 pytest -q -s tests/test_postgres_http.py \
  -k bounded_synthetic_load
```

The report shows elapsed time and nearest-rank p50, p95 and p99 for the
concurrent phase, including expected auth and route denials. Setup and
verification count against the request cap. This small, local fixture checks
behavior under overlapping requests. Production traffic, edge TLS and caching,
upstream login outages, network latency and capacity remain separate validation
gates.
