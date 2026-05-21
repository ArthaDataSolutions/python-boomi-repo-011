# OAuthApi_CustomerSync Module Reference

## Purpose

`OAuthApi_CustomerSync` synchronizes CRM customer records from an OAuth-protected HTTP API into a Postgres warehouse table. It is designed as a batch-style integration flow that:

- reads a persisted watermark from disk,
- acquires an OAuth access token using the client credentials grant,
- fetches customer records updated since the watermark,
- normalizes and maps source fields into a warehouse schema,
- upserts the results into Postgres, and
- writes a new watermark based on the latest processed `updated_at` value.

It also emits operational logs and sends an email alert if OAuth token acquisition fails.

---

## Data Flow

1. **Load configuration**
   - Environment variables are read at import time for OAuth, API, database, SMTP, logging, and watermark settings.

2. **Read watermark**
   - `_read_last_run_watermark()` loads the last successful run timestamp from `WATERMARK_FILE_PATH`.
   - If the file is missing or empty, `DEFAULT_LAST_RUN` is used.

3. **Acquire OAuth token**
   - `_request_oauth_token()` checks the in-memory token cache.
   - If no valid cached token exists, it posts a client credentials request to `OAUTH_TOKEN_URL`.

4. **Fetch CRM customers**
   - `_fetch_customers()` calls the configured customer endpoint with:
     - `updatedSince=<last_run>`
     - `pageSize=<PAGE_SIZE>`
   - Pagination is followed until no next-page URL is returned.

5. **Normalize API payload**
   - `_parse_customers_to_dataframe()` converts the raw list of customer dictionaries into a pandas DataFrame.

6. **Map to warehouse schema**
   - `_map_customer_to_warehouse()` standardizes source field variants into target columns such as `customer_id`, `customer_name`, and `updated_at`.
   - It derives `is_active` and stores the original source row as JSON in `raw_payload`.

7. **Upsert into Postgres**
   - `_upsert_customers_to_postgres()` performs a bulk `INSERT ... ON CONFLICT (customer_id) DO UPDATE` into `DB_TARGET_TABLE`.

8. **Compute and persist new watermark**
   - `_compute_new_watermark()` finds the maximum valid `updated_at` value from the mapped DataFrame.
   - `_write_last_run_watermark()` writes the resulting timestamp back to disk.

9. **Operational alerting**
   - If token acquisition returns an empty value, `_send_email_notification()` sends an alert before the flow raises an error.

---

## Function Reference

| Name | Type | Description | Returns |
|---|---|---|---|
| `_send_email_notification` | function | Sends a plain-text email using the configured SMTP server. | `None` |
| `_read_last_run_watermark` | function | Reads the last successful run timestamp from the watermark file or falls back to the default. | `str` |
| `_write_last_run_watermark` | function | Writes the new watermark timestamp to disk, creating parent directories if needed. | `None` |
| `_build_token_request_body` | function | Builds the OAuth client credentials request payload. | `Dict[str, str]` |
| `_token_is_valid` | function | Checks whether the cached OAuth token is still valid with a 60-second safety buffer. | `bool` |
| `_request_oauth_token` | function | Returns a cached token or requests a new one from the OAuth endpoint. | `str` |
| `_fetch_customers` | function | Retrieves customer records updated since the supplied watermark, following pagination. | `List[Dict[str, Any]]` |
| `_parse_customers_to_dataframe` | function | Normalizes raw customer payloads into a pandas DataFrame. | `pd.DataFrame` |
| `_map_customer_to_warehouse` | function | Maps CRM field variants into the warehouse customer dimension schema. | `pd.DataFrame` |
| `_upsert_customers_to_postgres` | function | Bulk upserts mapped customer rows into the configured Postgres table. | `int` |
| `_compute_new_watermark` | function | Derives the next watermark from the latest valid `updated_at` value. | `str` |
| `OAuthApi_CustomerSync` | function | Executes the full end-to-end customer sync flow. | `None` |

---

## Warehouse Mapping

The module maps multiple possible CRM field names into a consistent warehouse shape.

| Warehouse Column | Source Field Candidates |
|---|---|
| `customer_id` | `id`, `customerId`, `customer_id` |
| `customer_name` | `name`, `fullName`, `customerName` |
| `email` | `email`, `primaryEmail` |
| `phone` | `phone`, `primaryPhone` |
| `status` | `status` |
| `created_at` | `createdAt`, `created_at` |
| `updated_at` | `updatedAt`, `updated_at`, `lastModified` |
| `source_system` | constant value: `CRM` |
| `is_active` | derived from `status` values `active`, `enabled`, `true`, `1` |
| `raw_payload` | JSON serialization of the original normalized row |

Additional transformation behavior:

- rows with null `customer_id` are dropped,
- duplicate `customer_id` rows are deduplicated with `keep="last"`,
- `updated_at` is later used to compute the next watermark.

---

## Configuration and Environment Variables

All configuration is read from environment variables at module import time.

### OAuth and API

| Variable | Default | Description |
|---|---|---|
| `OAUTH_TOKEN_URL` | `https://api.acmecorp.com/oauth2/token` | OAuth token endpoint. |
| `OAUTH_CLIENT_ID` | `""` | OAuth client ID for client credentials flow. |
| `OAUTH_CLIENT_SECRET` | `""` | OAuth client secret. |
| `OAUTH_SCOPE` | `""` | Optional OAuth scope. |
| `CRM_API_BASE_URL` | `https://api.acmecorp.com` | Base URL for the CRM API. |
| `CRM_CUSTOMERS_ENDPOINT` | `/v1/customers` | Relative path to the customer endpoint. |
| `HTTP_TIMEOUT_SECONDS` | `60` | Timeout used for HTTP and SMTP operations. |
| `PAGE_SIZE` | `500` | Page size sent to the customer API on the initial request. |

### Watermark

| Variable | Default | Description |
|---|---|---|
| `WATERMARK_FILE_PATH` | `./oauthapi_customer_sync_last_run.txt` | File path used to persist the last successful run timestamp. |
| `DEFAULT_LAST_RUN` | `1970-01-01T00:00:00Z` | Fallback watermark when no file exists or the file is empty. |

### Database

| Variable | Default | Description |
|---|---|---|
| `DB_URL` | `postgresql+psycopg2://postgres:postgres@localhost:5432/postgres` | SQLAlchemy database URL for the Postgres warehouse. |
| `DB_TARGET_TABLE` | `dw.dim_customer` | Fully qualified target table for customer upserts. |

### SMTP / Notifications

| Variable | Default | Description |
|---|---|---|
| `SMTP_HOST` | `localhost` | SMTP server hostname. |
| `SMTP_PORT` | `25` | SMTP server port. |
| `SMTP_USERNAME` | `""` | Optional SMTP username. |
| `SMTP_PASSWORD` | `""` | Optional SMTP password. |
| `SMTP_USE_TLS` | `false` | Whether to call `starttls()` before authentication. |
| `MAIL_FROM` | `noreply@acmecorp.com` | Sender address for notifications. |
| `MAIL_TO` | `integration-ops@acmecorp.com` | Recipient list for operational alerts. |

### Logging

| Variable | Default | Description |
|---|---|---|
| `LOG_LEVEL` | `INFO` | Root logging level used by `logging.basicConfig()`. |

---

## Operational Notes

- The OAuth token is cached in memory only for the current process.
- Token validity includes a 60-second expiration buffer.
- The module assumes the target Postgres table has a unique or primary key constraint on `customer_id` to support `ON CONFLICT (customer_id)`.
- The module does not validate required configuration values before execution.
- The default `DB_URL` contains local development credentials and should be overridden in production.
- `DB_TARGET_TABLE` is interpolated directly into SQL text, so it should come only from trusted configuration.

---

## Usage Example

### Run as a script

```python
from oauth_api_customer_sync import OAuthApi_CustomerSync

OAuthApi_CustomerSync()
```

### Example environment setup

```bash
export OAUTH_TOKEN_URL="https://api.example.com/oauth2/token"
export OAUTH_CLIENT_ID="your-client-id"
export OAUTH_CLIENT_SECRET="your-client-secret"
export OAUTH_SCOPE="customers.read"
export CRM_API_BASE_URL="https://api.example.com"
export CRM_CUSTOMERS_ENDPOINT="/v1/customers"
export DB_URL="postgresql+psycopg2://user:password@dbhost:5432/warehouse"
export DB_TARGET_TABLE="dw.dim_customer"
export WATERMARK_FILE_PATH="/var/lib/integrations/oauthapi_customer_sync_last_run.txt"
export MAIL_TO="integration-ops@example.com"
export LOG_LEVEL="INFO"
python oauth_api_customer_sync.py
```

### Expected execution sequence

1. Read prior watermark.
2. Request or reuse OAuth token.
3. Fetch all updated customer pages.
4. Normalize and map records.
5. Upsert rows into Postgres.
6. Write the newest `updated_at` as the next watermark.

---

## Failure Behavior

- Any helper failure is logged and re-raised.
- If the OAuth token is missing or blank after token retrieval, the module:
  1. logs an error,
  2. sends an email alert, and
  3. raises `RuntimeError`.
- Other failures in HTTP, parsing, transformation, database access, or filesystem operations propagate to the caller after logging.

---

## Entry Point

When executed directly, the module runs:

```python
if __name__ == "__main__":
    OAuthApi_CustomerSync()
```

This makes the file suitable for scheduled execution by a job runner, orchestrator, or cron-like scheduler.