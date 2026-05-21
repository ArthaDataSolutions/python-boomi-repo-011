# Sample_HTTP_To_FlatFile_Integration

## Purpose

`Sample_HTTP_To_FlatFile_Integration` is a Python integration module that retrieves order data from an HTTP API, transforms the JSON payload into a flat CSV-friendly structure, separates orders into complete and pending groups based on status, writes each group to its own CSV file, and optionally sends an email notification if the process fails.

This module is designed as a straightforward task-oriented pipeline with environment-variable-driven configuration.

## Data Flow

The integration follows this sequence:

1. **Start process**
   - Emits log entries indicating the process has started.

2. **Fetch orders from HTTP**
   - Sends a GET request to `HTTP_ORDERS_URL`.
   - Applies authentication headers if configured.
   - Supports OAuth client credentials and refresh-token retry behavior.
   - Parses the response JSON into a list of order objects.

3. **Map orders to flat rows**
   - Extracts a fixed set of output fields:
     - `order_id`
     - `customer_id`
     - `customer_name`
     - `status`
     - `order_date`
     - `total_amount`
     - `currency`

4. **Split by status**
   - Orders with status `complete` or `completed` are routed to the complete output.
   - All other statuses are routed to the pending output.

5. **Write CSV outputs**
   - Complete orders are written to `COMPLETE_OUTPUT_PATH`.
   - Pending orders are written to `PENDING_OUTPUT_PATH`.

6. **Stop process**
   - Emits log entries indicating the process has completed.

7. **Error handling**
   - Any exception is logged.
   - The module attempts to send an email notification using SMTP.
   - The original exception is re-raised.

## Function Reference

| Function | Description | Inputs | Returns |
|---|---|---|---|
| `start_process()` | Logs process start markers. | None | `None` |
| `_get_oauth_token()` | Retrieves and caches an OAuth access token using client credentials. | None | `str` |
| `_refresh_oauth_token()` | Refreshes the OAuth token using a cached refresh token, or falls back to token retrieval. | None | `str` |
| `_build_http_headers()` | Builds request headers for the HTTP API call. | None | `Dict[str, str]` |
| `get_orders_http()` | Fetches and normalizes order JSON from the HTTP endpoint. | None | `List[Dict[str, Any]]` |
| `map_orders_to_csv(orders)` | Flattens raw order JSON into CSV-ready row dictionaries. | `List[Dict[str, Any]]` | `List[Dict[str, Any]]` |
| `check_order_status(mapped_rows)` | Splits rows into complete and pending collections. | `List[Dict[str, Any]]` | `Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]` |
| `_write_csv_file(output_path, rows)` | Writes rows to a CSV file with a fixed schema. | `str`, `List[Dict[str, Any]]` | `None` |
| `write_complete_orders(complete_orders)` | Writes complete-order rows to the configured output file. | `List[Dict[str, Any]]` | `None` |
| `write_pending_orders(pending_orders)` | Writes pending-order rows to the configured output file. | `List[Dict[str, Any]]` | `None` |
| `notify_on_error(error)` | Sends an SMTP email describing a process failure. | `Exception` | `None` |
| `stop_process()` | Logs process stop markers. | None | `None` |
| `Sample_HTTP_To_FlatFile_Integration()` | Runs the full end-to-end integration workflow. | None | `None` |

## Configuration and Environment Variables

### HTTP source configuration

| Variable | Default | Description |
|---|---|---|
| `HTTP_ORDERS_URL` | `https://api.example.com/orders` | Source endpoint used to retrieve order data. |
| `HTTP_TIMEOUT_SECONDS` | `30` | Timeout used for HTTP requests and OAuth token calls. |
| `HTTP_AUTH_TYPE` | empty | Authentication mode. When set to `oauth`, OAuth token retrieval is used. |
| `HTTP_OAUTH_TOKEN_URL` | empty | OAuth token endpoint URL. Required for OAuth mode. |
| `HTTP_OAUTH_CLIENT_ID` | empty | OAuth client ID. Required for OAuth mode. |
| `HTTP_OAUTH_CLIENT_SECRET` | empty | OAuth client secret. Required for OAuth mode. |
| `HTTP_OAUTH_SCOPE` | empty | Optional OAuth scope sent during token retrieval. |
| `HTTP_BEARER_TOKEN` | empty | Static bearer token used when OAuth mode is not enabled. |

### Output file configuration

| Variable | Default | Description |
|---|---|---|
| `COMPLETE_OUTPUT_PATH` | `complete_orders.csv` | Destination path for complete orders CSV. |
| `PENDING_OUTPUT_PATH` | `pending_orders.csv` | Destination path for pending orders CSV. |

### SMTP and error notification configuration

| Variable | Default | Description |
|---|---|---|
| `SMTP_HOST` | empty | SMTP server hostname for error notifications. |
| `SMTP_PORT` | `587` | SMTP server port. |
| `SMTP_USERNAME` | empty | Optional SMTP username. |
| `SMTP_PASSWORD` | empty | Optional SMTP password. |
| `SMTP_USE_TLS` | `true` | Whether to enable STARTTLS. Accepted truthy values include `1`, `true`, `yes`, and `y`. |
| `ERROR_EMAIL_FROM` | empty | Sender email address for failure notifications. |
| `ERROR_EMAIL_TO` | empty | Recipient email address for failure notifications. |
| `ERROR_EMAIL_SUBJECT` | `Sample_HTTP_To_FlatFile_Integration Failure` | Subject line for failure emails. |

### Logging configuration

| Variable | Default | Description |
|---|---|---|
| `LOG_LEVEL` | `INFO` | Logging level used by `logging.basicConfig()`. |

## Input and Output Shapes

### Supported input JSON shapes

The HTTP response may be any of the following:

```json
[
  {
    "id": "1001",
    "customer_id": "C001",
    "customer_name": "Jane Doe",
    "status": "complete",
    "order_date": "2024-01-15",
    "total_amount": 125.50,
    "currency": "USD"
  }
]
```

```json
{
  "orders": [
    {
      "id": "1001",
      "status": "pending"
    }
  ]
}
```

```json
{
  "data": [
    {
      "order_id": "1002",
      "amount": 42.00,
      "created_at": "2024-01-16T10:00:00Z"
    }
  ]
}
```

```json
{
  "id": "1003",
  "customer": {
    "first_name": "John",
    "last_name": "Smith"
  },
  "status": "completed"
}
```

### Output CSV columns

Both output files use the same schema:

- `order_id`
- `customer_id`
- `customer_name`
- `status`
- `order_date`
- `total_amount`
- `currency`

## Error Handling Behavior

- Each task logs start and completion messages.
- Most task functions catch broad exceptions, log them with stack trace context, and re-raise.
- The top-level process function attempts to send an email notification if any step fails.
- If notification also fails, that failure is logged, and the original processing exception is still re-raised.

## Usage Example

### Environment setup

```bash
export HTTP_ORDERS_URL="https://api.example.com/orders"
export COMPLETE_OUTPUT_PATH="./out/complete_orders.csv"
export PENDING_OUTPUT_PATH="./out/pending_orders.csv"
export LOG_LEVEL="INFO"
```

### Optional bearer token authentication

```bash
export HTTP_BEARER_TOKEN="your-token-here"
```

### Optional OAuth authentication

```bash
export HTTP_AUTH_TYPE="oauth"
export HTTP_OAUTH_TOKEN_URL="https://auth.example.com/oauth/token"
export HTTP_OAUTH_CLIENT_ID="client-id"
export HTTP_OAUTH_CLIENT_SECRET="client-secret"
export HTTP_OAUTH_SCOPE="orders.read"
```

### Optional SMTP error notification

```bash
export SMTP_HOST="smtp.example.com"
export SMTP_PORT="587"
export SMTP_USERNAME="smtp-user"
export SMTP_PASSWORD="smtp-password"
export SMTP_USE_TLS="true"
export ERROR_EMAIL_FROM="integration@example.com"
export ERROR_EMAIL_TO="ops@example.com"
```

### Run as a script

```bash
python sample_http_to_flatfile_integration.py
```

### Run from Python

```python
from sample_http_to_flatfile_integration import Sample_HTTP_To_FlatFile_Integration

Sample_HTTP_To_FlatFile_Integration()
```

## Notes

- OAuth tokens are cached in memory for the lifetime of the process.
- Output directories are created automatically when needed.
- Extra keys in mapped rows are ignored during CSV writing.
- File paths and endpoint values come directly from environment variables and should be validated by deployment controls if stricter safety is required.