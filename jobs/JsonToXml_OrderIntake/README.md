# JsonToXml_OrderIntake

## Purpose

`JsonToXml_OrderIntake` implements an order-ingestion integration flow in Python. It accepts an inbound JSON order, transforms it into a cXML `OrderRequest`, submits that payload to an SAP ERP HTTP endpoint, and returns a structured acknowledgment to the caller.

The module also supports:

- Basic or OAuth-based ERP authentication
- SMTP email alerts when ERP rejects an order
- Correlation IDs for traceability
- Environment-driven configuration for runtime portability

## Data Flow

1. **Receive inbound JSON**
   - The main entry point accepts a raw JSON string.
   - If no payload is provided, it falls back to `INBOUND_JSON` or a built-in sample order.

2. **Generate correlation ID**
   - A UUID is created for end-to-end tracking.

3. **Parse JSON**
   - The raw payload is deserialized into a Python dictionary.

4. **Map to cXML**
   - Order header fields and line items are transformed into a cXML `OrderRequest` document.

5. **Authenticate and POST to ERP**
   - For `basic` auth, credentials are sent via the HTTP client.
   - For `oauth`, a bearer token is requested and cached.
   - If an OAuth request returns `401`, the token cache is cleared and the request is retried once.

6. **Handle ERP response**
   - `2xx` responses are treated as accepted.
   - Non-`2xx` responses are treated as rejected and trigger an email alert.

7. **Return ACK**
   - A JSON-compatible dictionary is returned with correlation ID, status code, acceptance flag, message, and ERP response body.

## Function Reference

| Function | Description | Inputs | Returns |
|---|---|---|---|
| `_get_oauth_token()` | Retrieves and caches an OAuth access token using client credentials. | None | `str` |
| `_build_auth_headers()` | Builds authorization headers for ERP requests. | None | `Dict[str, str]` |
| `_send_failure_email(correlation_id, status_code, response_text)` | Sends an SMTP alert when ERP rejects an order. | `str`, `Optional[int]`, `str` | `None` |
| `_parse_inbound_json(raw_json)` | Parses the inbound JSON payload. | `str` | `Dict[str, Any]` |
| `_safe_text(value)` | Normalizes values for XML text/attribute usage. | `Any` | `str` |
| `_map_json_order_to_cxml(order, correlation_id)` | Converts a parsed order document into cXML. | `Dict[str, Any]`, `str` | `str` |
| `_post_cxml_to_erp(cxml_payload)` | Sends the cXML payload to ERP and returns the HTTP response. | `str` | `httpx.Response` |
| `_build_ack(correlation_id, status_code, accepted, erp_response)` | Builds the caller acknowledgment payload. | `str`, `int`, `bool`, `str` | `Dict[str, Any]` |
| `JsonToXml_OrderIntake(inbound_json=None)` | Executes the full order intake flow. | `Optional[str]` | `Dict[str, Any]` |

## Configuration / Environment Variables

### ERP connectivity

| Variable | Default | Description |
|---|---|---|
| `ERP_BASE_URL` | `http://localhost:8080` | Base URL for the ERP service. |
| `ERP_ORDER_PATH` | `/sap/order` | Relative path for order submission. |
| `ERP_TIMEOUT_SECONDS` | `30` | HTTP timeout for token and ERP requests. |

### ERP authentication

| Variable | Default | Description |
|---|---|---|
| `ERP_AUTH_TYPE` | `basic` | Authentication mode: `basic` or `oauth`. |
| `ERP_USERNAME` | empty | Username for basic auth. |
| `ERP_PASSWORD` | empty | Password for basic auth. |
| `ERP_OAUTH_TOKEN_URL` | empty | OAuth token endpoint URL. |
| `ERP_OAUTH_CLIENT_ID` | empty | OAuth client ID. |
| `ERP_OAUTH_CLIENT_SECRET` | empty | OAuth client secret. |
| `ERP_OAUTH_SCOPE` | empty | Optional OAuth scope. |

### SMTP alerting

| Variable | Default | Description |
|---|---|---|
| `SMTP_HOST` | `localhost` | SMTP server hostname. |
| `SMTP_PORT` | `25` | SMTP server port. |
| `SMTP_USERNAME` | empty | SMTP username, if authentication is required. |
| `SMTP_PASSWORD` | empty | SMTP password. |
| `SMTP_USE_TLS` | `false` | Whether to call `starttls()`. |
| `ALERT_SENDER` | `noreply@acmecorp.com` | Sender address for rejection alerts. |
| `ALERT_RECIPIENTS` | `integration-ops@acmecorp.com` | Comma-separated recipient list for alerts. |

### Logging and input

| Variable | Default | Description |
|---|---|---|
| `LOG_LEVEL` | `INFO` | Root logging level used by `logging.basicConfig()`. |
| `INBOUND_JSON` | sample payload | Fallback inbound order payload when no function argument is supplied. |

## Input Shape

The module expects a JSON object similar to the following:

```json
{
  "orderId": "TEST-ORDER-001",
  "orderDate": "2026-01-01T00:00:00Z",
  "currency": "USD",
  "total": 100.0,
  "items": [
    {
      "sku": "ABC123",
      "description": "Sample Item",
      "quantity": 1,
      "unitPrice": 100.0,
      "uom": "EA"
    }
  ]
}
```

Recognized fields include:

- Order-level: `orderId`, `id`, `orderDate`, `timestamp`, `currency`, `total`, `items`
- Item-level: `sku`, `itemId`, `description`, `quantity`, `unitPrice`, `price`, `currency`, `uom`

## Output Shape

The main function returns a dictionary like:

```json
{
  "correlationId": "<uuid>",
  "statusCode": 200,
  "accepted": true,
  "message": "Order accepted by ERP",
  "erpResponse": "<raw ERP response body>"
}
```

## Usage Example

```python
import json
from JsonToXml_OrderIntake import JsonToXml_OrderIntake

order = {
    "orderId": "PO-10001",
    "orderDate": "2026-02-15T10:30:00Z",
    "currency": "USD",
    "total": 250.00,
    "items": [
        {
            "sku": "SKU-001",
            "description": "Widget",
            "quantity": 2,
            "unitPrice": 125.00,
            "uom": "EA",
        }
    ],
}

ack = JsonToXml_OrderIntake(json.dumps(order))
print(ack)
```

## Operational Notes

- OAuth tokens are cached in a module-level dictionary for reuse.
- A `401` response during OAuth submission triggers a one-time token refresh and retry.
- Non-2xx ERP responses trigger `_send_failure_email()` before the ACK is returned.
- Exceptions are logged and re-raised rather than converted into error ACKs.

## Testing Considerations

This module is well-suited to unit testing with mocked dependencies:

- Mock `httpx.Client` for token and ERP calls.
- Mock `smtplib.SMTP` for alerting behavior.
- Validate cXML output from `_map_json_order_to_cxml()`.
- Verify ACK generation for both accepted and rejected ERP responses.
- Verify OAuth retry behavior after a `401` response.
