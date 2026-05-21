"""
JsonToXml_OrderIntake

Receives a JSON order payload, maps it to cXML, posts it to SAP ERP,
and returns an acknowledgment payload to the caller.

The module is designed to mirror an integration-style flow similar to a
Boomi process:

1. Receive an inbound JSON order.
2. Generate a correlation ID for traceability.
3. Parse the JSON into a Python dictionary.
4. Transform the order into a cXML OrderRequest document.
5. POST the cXML payload to an SAP ERP endpoint.
6. Return an ACK payload indicating acceptance or rejection.
7. Send an email alert when ERP rejects the order.

Configuration is driven primarily through environment variables for ERP
connectivity, authentication, SMTP alerting, and logging.
"""

import json
import logging
import os
import smtplib
import uuid
from email.message import EmailMessage
from typing import Any, Dict, Optional

import httpx
from lxml import etree

ERP_BASE_URL = os.environ.get("ERP_BASE_URL", "http://localhost:8080")
ERP_ORDER_PATH = os.environ.get("ERP_ORDER_PATH", "/sap/order")
ERP_TIMEOUT_SECONDS = float(os.environ.get("ERP_TIMEOUT_SECONDS", "30"))
ERP_USERNAME = os.environ.get("ERP_USERNAME", "")
ERP_PASSWORD = os.environ.get("ERP_PASSWORD", "")
ERP_AUTH_TYPE = os.environ.get("ERP_AUTH_TYPE", "basic")
ERP_OAUTH_TOKEN_URL = os.environ.get("ERP_OAUTH_TOKEN_URL", "")
ERP_OAUTH_CLIENT_ID = os.environ.get("ERP_OAUTH_CLIENT_ID", "")
ERP_OAUTH_CLIENT_SECRET = os.environ.get("ERP_OAUTH_CLIENT_SECRET", "")
ERP_OAUTH_SCOPE = os.environ.get("ERP_OAUTH_SCOPE", "")
SMTP_HOST = os.environ.get("SMTP_HOST", "localhost")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "25"))
SMTP_USERNAME = os.environ.get("SMTP_USERNAME", "")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
SMTP_USE_TLS = os.environ.get("SMTP_USE_TLS", "false").lower() == "true"
ALERT_SENDER = os.environ.get("ALERT_SENDER", "noreply@acmecorp.com")
ALERT_RECIPIENTS = os.environ.get("ALERT_RECIPIENTS", "integration-ops@acmecorp.com")

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger(__name__)

_oauth_token_cache: Dict[str, Any] = {}


def _get_oauth_token() -> str:
    """Retrieve and cache an OAuth access token for ERP requests.

    This function returns a cached token when one is already available.
    Otherwise, it performs a client-credentials token request using the
    configured OAuth settings and stores the returned access token in the
    module-level cache.

    Returns:
        str: The OAuth access token.

    Raises:
        ValueError: If the OAuth configuration is incomplete.
        Exception: Propagates any HTTP, parsing, or transport exception
            encountered during token retrieval.
    """
    if _oauth_token_cache.get("access_token"):
        return _oauth_token_cache["access_token"]

    if not ERP_OAUTH_TOKEN_URL or not ERP_OAUTH_CLIENT_ID or not ERP_OAUTH_CLIENT_SECRET:
        raise ValueError("OAuth configuration is incomplete for ERP connector")

    data = {
        "grant_type": "client_credentials",
        "client_id": ERP_OAUTH_CLIENT_ID,
        "client_secret": ERP_OAUTH_CLIENT_SECRET,
    }
    if ERP_OAUTH_SCOPE:
        data["scope"] = ERP_OAUTH_SCOPE

    try:
        with httpx.Client(timeout=ERP_TIMEOUT_SECONDS) as client:
            response = client.post(ERP_OAUTH_TOKEN_URL, data=data)
            response.raise_for_status()
            token_payload = response.json()
            access_token = token_payload["access_token"]
            _oauth_token_cache["access_token"] = access_token
            return access_token
    except Exception as exc:
        logger.error("OAuth token request failed: %s", exc, exc_info=True)
        raise


def _build_auth_headers() -> Dict[str, str]:
    """Build HTTP authorization headers for the ERP request.

    For OAuth authentication, this function retrieves a bearer token and
    returns an ``Authorization`` header. For basic authentication, it returns
    an empty dictionary because credentials are passed separately via the HTTP
    client's ``auth`` parameter.

    Returns:
        Dict[str, str]: A dictionary of HTTP headers to merge into the ERP
        request.

    Raises:
        Exception: Propagates any exception raised while obtaining an OAuth
            token.
    """
    if ERP_AUTH_TYPE.lower() == "oauth":
        token = _get_oauth_token()
        return {"Authorization": f"Bearer {token}"}
    return {}


def _send_failure_email(correlation_id: str, status_code: Optional[int], response_text: str) -> None:
    """Send an email alert when ERP rejects an order.

    The recipient list is derived from the comma-separated
    ``ALERT_RECIPIENTS`` environment variable. If no recipients are configured,
    the function exits without sending anything.

    Args:
        correlation_id: Unique identifier associated with the order flow.
        status_code: ERP HTTP status code, if available.
        response_text: Raw ERP response body to include in the alert.

    Raises:
        Exception: Propagates any SMTP or transport exception encountered while
            sending the message.
    """
    recipients = [email.strip() for email in ALERT_RECIPIENTS.split(",") if email.strip()]
    if not recipients:
        return

    message = EmailMessage()
    message["Subject"] = f"ERP rejected order {correlation_id}"
    message["From"] = ALERT_SENDER
    message["To"] = ", ".join(recipients)
    message.set_content(
        f"ERP rejected order {correlation_id}\n"
        f"status={status_code}\n\n"
        f"response:\n{response_text}"
    )

    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as smtp:
            if SMTP_USE_TLS:
                smtp.starttls()
            if SMTP_USERNAME:
                smtp.login(SMTP_USERNAME, SMTP_PASSWORD)
            smtp.send_message(message)
    except Exception as exc:
        logger.error("Failed to send failure email: %s", exc, exc_info=True)
        raise


def _parse_inbound_json(raw_json: str) -> Dict[str, Any]:
    """Parse the inbound JSON order payload.

    Args:
        raw_json: Raw JSON string received from the caller or environment.

    Returns:
        Dict[str, Any]: Parsed JSON document as a Python dictionary.

    Raises:
        Exception: Propagates any JSON parsing exception.
    """
    try:
        return json.loads(raw_json)
    except Exception as exc:
        logger.error("Failed to parse inbound JSON: %s", exc, exc_info=True)
        raise


def _safe_text(value: Any) -> str:
    """Convert a value to a safe string for XML text or attribute usage.

    ``None`` is converted to an empty string. All other values are converted
    using ``str()``.

    Args:
        value: Value to normalize.

    Returns:
        str: A string representation suitable for XML population.
    """
    if value is None:
        return ""
    return str(value)


def _map_json_order_to_cxml(order: Dict[str, Any], correlation_id: str) -> str:
    """Transform a JSON order document into a cXML OrderRequest payload.

    The generated cXML includes a top-level ``cXML`` element, a minimal header,
    an ``OrderRequestHeader``, optional total amount information, and one
    ``ItemOut`` element per order line.

    Args:
        order: Parsed inbound order document.
        correlation_id: Unique identifier used as the cXML ``payloadID``.

    Returns:
        str: UTF-8 XML document string with declaration and pretty printing.

    Raises:
        Exception: Propagates any XML construction or serialization exception.
    """
    try:
        root = etree.Element("cXML", payloadID=correlation_id, timestamp=_safe_text(order.get("timestamp", "")))

        header = etree.SubElement(root, "Header")
        frm = etree.SubElement(header, "From")
        etree.SubElement(frm, "Credential", domain="NetworkID")
        to = etree.SubElement(header, "To")
        etree.SubElement(to, "Credential", domain="NetworkID")
        sender = etree.SubElement(header, "Sender")
        etree.SubElement(sender, "Credential", domain="NetworkID")

        request = etree.SubElement(root, "Request")
        order_request = etree.SubElement(request, "OrderRequest")

        order_header = etree.SubElement(
            order_request,
            "OrderRequestHeader",
            orderID=_safe_text(order.get("orderId") or order.get("id")),
            orderDate=_safe_text(order.get("orderDate") or order.get("timestamp")),
            type="new",
        )

        total = order.get("total")
        if total is not None:
            total_el = etree.SubElement(order_header, "Total")
            money_el = etree.SubElement(total_el, "Money", currency=_safe_text(order.get("currency", "USD")))
            money_el.text = _safe_text(total)

        items = order.get("items", [])
        for index, item in enumerate(items, start=1):
            # Map line-level JSON fields into cXML ItemOut attributes/elements.
            item_out = etree.SubElement(
                order_request,
                "ItemOut",
                quantity=_safe_text(item.get("quantity", 1)),
                lineNumber=str(index),
            )
            item_id = etree.SubElement(item_out, "ItemID")
            supplier_part_id = etree.SubElement(item_id, "SupplierPartID")
            supplier_part_id.text = _safe_text(item.get("sku") or item.get("itemId"))

            item_detail = etree.SubElement(item_out, "ItemDetail")
            description = etree.SubElement(item_detail, "Description", **{"xml:lang": "en"})
            description.text = _safe_text(item.get("description"))

            unit_price = etree.SubElement(item_detail, "UnitPrice")
            money = etree.SubElement(unit_price, "Money", currency=_safe_text(item.get("currency") or order.get("currency", "USD")))
            money.text = _safe_text(item.get("unitPrice") or item.get("price"))

            unit_of_measure = etree.SubElement(item_detail, "UnitOfMeasure")
            unit_of_measure.text = _safe_text(item.get("uom", "EA"))

        return etree.tostring(root, encoding="utf-8", xml_declaration=True, pretty_print=True).decode("utf-8")
    except Exception as exc:
        logger.error("Failed to map JSON order to cXML: %s", exc, exc_info=True)
        raise


def _post_cxml_to_erp(cxml_payload: str) -> httpx.Response:
    """POST a cXML payload to the configured SAP ERP endpoint.

    The request uses either basic authentication or OAuth bearer token
    authentication depending on ``ERP_AUTH_TYPE``. If an OAuth-authenticated
    request receives a 401 response, the cached token is cleared and the
    request is retried once with a newly obtained token.

    Args:
        cxml_payload: Serialized cXML document to send to ERP.

    Returns:
        httpx.Response: The ERP HTTP response object.

    Raises:
        Exception: Propagates any HTTP client or transport exception.
    """
    url = f"{ERP_BASE_URL.rstrip('/')}/{ERP_ORDER_PATH.lstrip('/')}"
    headers = {
        "Content-Type": "application/xml",
        "Accept": "application/xml, application/json, text/plain",
    }
    headers.update(_build_auth_headers())

    try:
        with httpx.Client(timeout=ERP_TIMEOUT_SECONDS) as client:
            if ERP_AUTH_TYPE.lower() == "basic" and ERP_USERNAME:
                response = client.post(
                    url,
                    content=cxml_payload.encode("utf-8"),
                    headers=headers,
                    auth=(ERP_USERNAME, ERP_PASSWORD),
                )
            else:
                response = client.post(
                    url,
                    content=cxml_payload.encode("utf-8"),
                    headers=headers,
                )

            if response.status_code == 401 and ERP_AUTH_TYPE.lower() == "oauth":
                _oauth_token_cache.clear()
                headers.update(_build_auth_headers())
                response = client.post(url, content=cxml_payload.encode("utf-8"), headers=headers)

            return response
    except Exception as exc:
        logger.error("Failed to POST cXML to ERP: %s", exc, exc_info=True)
        raise


def _build_ack(correlation_id: str, status_code: int, accepted: bool, erp_response: str) -> Dict[str, Any]:
    """Build the acknowledgment payload returned to the caller.

    Args:
        correlation_id: Unique identifier for the processed order.
        status_code: ERP HTTP status code.
        accepted: Whether the ERP accepted the order.
        erp_response: Raw ERP response body.

    Returns:
        Dict[str, Any]: A structured acknowledgment document containing the
        correlation ID, status, acceptance flag, message, and ERP response.
    """
    return {
        "correlationId": correlation_id,
        "statusCode": status_code,
        "accepted": accepted,
        "message": "Order accepted by ERP" if accepted else "Order rejected by ERP",
        "erpResponse": erp_response,
    }


def JsonToXml_OrderIntake(inbound_json: Optional[str] = None) -> Dict[str, Any]:
    """Execute the end-to-end JSON-to-cXML order intake flow.

    When no inbound payload is provided, the function falls back to the
    ``INBOUND_JSON`` environment variable or a built-in sample order. The flow
    then parses the JSON, maps it to cXML, posts it to ERP, optionally sends a
    failure email for non-2xx ERP responses, and returns an acknowledgment
    payload.

    Args:
        inbound_json: Optional raw JSON order payload. If omitted, the function
            uses ``INBOUND_JSON`` or a default sample payload.

    Returns:
        Dict[str, Any]: A caller-facing acknowledgment payload describing the
        ERP result.

    Raises:
        Exception: Propagates any exception raised during parsing,
            transformation, ERP communication, or alerting.
    """
    logger.info("Receive JSON Order (Web Services Listener) (start)")

    try:
        if inbound_json is None:
            inbound_json = os.environ.get(
                "INBOUND_JSON",
                json.dumps(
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
                                "uom": "EA",
                            }
                        ],
                    }
                ),
            )

        logger.info("Boomi shape: Set Correlation Properties")
        correlation_id = str(uuid.uuid4())

        logger.info("Boomi shape: Parse Inbound JSON")
        order_document = _parse_inbound_json(inbound_json)

        logger.info("Boomi shape: Map JSON Order -> cXML OrderRequest")
        cxml_payload = _map_json_order_to_cxml(order_document, correlation_id)

        logger.info("Connector step: POST cXML to SAP ERP")
        response = _post_cxml_to_erp(cxml_payload)
        status_code = response.status_code

        logger.info("Routing step: HTTP 2xx?")
        if str(status_code).startswith("2"):
            logger.info("Order accepted by ERP for correlationId=%s", correlation_id)
            ack = _build_ack(correlation_id, status_code, True, response.text)
        else:
            logger.error("ERP rejected order %s status=%s", correlation_id, status_code)
            _send_failure_email(correlation_id, status_code, response.text)
            ack = _build_ack(correlation_id, status_code, False, response.text)

        logger.info("Boomi shape: Return ACK to Caller")
        return ack

    except Exception as exc:
        logger.error("JsonToXml_OrderIntake failed: %s", exc, exc_info=True)
        raise


if __name__ == "__main__":
    JsonToXml_OrderIntake()