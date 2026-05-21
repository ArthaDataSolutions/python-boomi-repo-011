"""Sample_HTTP_To_FlatFile_Integration.

Process: Sample_HTTP_To_FlatFile_Integration
Source: Boomi
Fetches order JSON from HTTP, maps records to CSV, and writes complete/pending
outputs to disk.
Inputs: HTTP API URL and output file paths
Outputs: CSV files for complete and pending orders

This module implements a simple integration pipeline that retrieves order data
from an HTTP endpoint, normalizes the payload into a flat row structure,
separates orders by completion status, writes the results to CSV files, and
sends an email notification if the process fails.
"""

import csv
import json
import logging
import os
import smtplib
from email.message import EmailMessage
from typing import Any, Dict, List, Tuple

import httpx


HTTP_ORDERS_URL = os.environ.get("HTTP_ORDERS_URL", "https://api.example.com/orders")
HTTP_TIMEOUT_SECONDS = float(os.environ.get("HTTP_TIMEOUT_SECONDS", "30"))
HTTP_AUTH_TYPE = os.environ.get("HTTP_AUTH_TYPE", "").strip().lower()
HTTP_OAUTH_TOKEN_URL = os.environ.get("HTTP_OAUTH_TOKEN_URL", "")
HTTP_OAUTH_CLIENT_ID = os.environ.get("HTTP_OAUTH_CLIENT_ID", "")
HTTP_OAUTH_CLIENT_SECRET = os.environ.get("HTTP_OAUTH_CLIENT_SECRET", "")
HTTP_OAUTH_SCOPE = os.environ.get("HTTP_OAUTH_SCOPE", "")
HTTP_BEARER_TOKEN = os.environ.get("HTTP_BEARER_TOKEN", "")

COMPLETE_OUTPUT_PATH = os.environ.get("COMPLETE_OUTPUT_PATH", "complete_orders.csv")
PENDING_OUTPUT_PATH = os.environ.get("PENDING_OUTPUT_PATH", "pending_orders.csv")

SMTP_HOST = os.environ.get("SMTP_HOST", "")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USERNAME = os.environ.get("SMTP_USERNAME", "")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
SMTP_USE_TLS = os.environ.get("SMTP_USE_TLS", "true").strip().lower() in {"1", "true", "yes", "y"}
ERROR_EMAIL_FROM = os.environ.get("ERROR_EMAIL_FROM", "")
ERROR_EMAIL_TO = os.environ.get("ERROR_EMAIL_TO", "")
ERROR_EMAIL_SUBJECT = os.environ.get("ERROR_EMAIL_SUBJECT", "Sample_HTTP_To_FlatFile_Integration Failure")

LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()


logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s - %(message)s",
)
logger = logging.getLogger(__name__)

_oauth_token_cache: Dict[str, Any] = {}


def _get_oauth_token() -> str:
    """Retrieve and cache an OAuth access token using client credentials.

    This function first checks the in-memory token cache for an existing
    ``access_token``. If no cached token is available, it requests a new token
    from the configured OAuth token endpoint using the client credentials grant.
    The returned access token and optional refresh token are stored in the
    module-level cache.

    Returns:
        str: The OAuth access token.

    Raises:
        ValueError: If the OAuth configuration is incomplete or the token
            response does not contain an ``access_token``.
        Exception: Propagates any HTTP or parsing errors encountered during
            token retrieval.
    """
    if _oauth_token_cache.get("access_token"):
        return str(_oauth_token_cache["access_token"])

    if not HTTP_OAUTH_TOKEN_URL or not HTTP_OAUTH_CLIENT_ID or not HTTP_OAUTH_CLIENT_SECRET:
        raise ValueError("OAuth configuration is incomplete for token retrieval")

    data = {
        "grant_type": "client_credentials",
        "client_id": HTTP_OAUTH_CLIENT_ID,
        "client_secret": HTTP_OAUTH_CLIENT_SECRET,
    }
    if HTTP_OAUTH_SCOPE:
        data["scope"] = HTTP_OAUTH_SCOPE

    try:
        response = httpx.post(HTTP_OAUTH_TOKEN_URL, data=data, timeout=HTTP_TIMEOUT_SECONDS)
        response.raise_for_status()
        token_payload = response.json()
        access_token = token_payload.get("access_token")
        if not access_token:
            raise ValueError("OAuth token response did not contain access_token")
        _oauth_token_cache["access_token"] = access_token
        _oauth_token_cache["refresh_token"] = token_payload.get("refresh_token")
        return str(access_token)
    except Exception as exc:
        logger.error("Failed to retrieve OAuth token", exc_info=exc)
        raise


def _refresh_oauth_token() -> str:
    """Refresh the cached OAuth access token when possible.

    If a cached refresh token is available, this function requests a new access
    token using the refresh token grant. If no refresh token is cached, it
    falls back to requesting a token through ``_get_oauth_token()``.

    Returns:
        str: The refreshed or newly retrieved OAuth access token.

    Raises:
        ValueError: If the refresh response does not contain an
            ``access_token``.
        Exception: Propagates any HTTP or parsing errors encountered during
            token refresh.
    """
    refresh_token = _oauth_token_cache.get("refresh_token")
    if not refresh_token:
        return _get_oauth_token()

    try:
        response = httpx.post(
            HTTP_OAUTH_TOKEN_URL,
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": HTTP_OAUTH_CLIENT_ID,
                "client_secret": HTTP_OAUTH_CLIENT_SECRET,
            },
            timeout=HTTP_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        token_payload = response.json()
        access_token = token_payload.get("access_token")
        if not access_token:
            raise ValueError("OAuth refresh response did not contain access_token")
        _oauth_token_cache["access_token"] = access_token
        _oauth_token_cache["refresh_token"] = token_payload.get("refresh_token", refresh_token)
        return str(access_token)
    except Exception as exc:
        logger.error("Failed to refresh OAuth token", exc_info=exc)
        raise


def _build_http_headers() -> Dict[str, str]:
    """Build HTTP request headers for the orders API call.

    The function always includes JSON content negotiation headers. If OAuth is
    configured, it adds a bearer token obtained from the OAuth token endpoint.
    Otherwise, if a static bearer token is configured, it uses that token.

    Returns:
        Dict[str, str]: A dictionary of HTTP headers to send with the request.
    """
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if HTTP_AUTH_TYPE == "oauth":
        headers["Authorization"] = f"Bearer {_get_oauth_token()}"
    elif HTTP_BEARER_TOKEN:
        headers["Authorization"] = f"Bearer {HTTP_BEARER_TOKEN}"
    return headers


def start_process() -> None:
    """Log the start of the integration process.

    This task acts as a process boundary marker and does not perform any
    business logic beyond emitting start/completion log entries.

    Returns:
        None
    """
    logger.info("Start task started")
    logger.info("Start task completed")


def get_orders_http() -> List[Dict[str, Any]]:
    """Fetch order data from the configured HTTP endpoint.

    The function sends a GET request to the orders API using configured
    authentication headers. If OAuth authentication is enabled and the initial
    request returns HTTP 401, it attempts to refresh the token and retries the
    request once.

    The response body is parsed as JSON and normalized into a list of order
    dictionaries. Supported payload shapes are:

    * A top-level list of orders.
    * A top-level object containing an ``orders`` list.
    * A top-level object containing a ``data`` list.
    * A single top-level object representing one order.

    Returns:
        List[Dict[str, Any]]: A list of order records from the HTTP response.

    Raises:
        ValueError: If the JSON payload structure is unsupported.
        Exception: Propagates HTTP, JSON parsing, or authentication errors.
    """
    logger.info("Get_Orders_HTTP task started")
    try:
        headers = _build_http_headers()
        with httpx.Client(timeout=HTTP_TIMEOUT_SECONDS) as client:
            response = client.get(HTTP_ORDERS_URL, headers=headers)
            if response.status_code == 401 and HTTP_AUTH_TYPE == "oauth":
                headers["Authorization"] = f"Bearer {_refresh_oauth_token()}"
                response = client.get(HTTP_ORDERS_URL, headers=headers)
            response.raise_for_status()

        payload = json.loads(response.text)

        if isinstance(payload, list):
            orders = payload
        elif isinstance(payload, dict):
            if isinstance(payload.get("orders"), list):
                orders = payload["orders"]
            elif isinstance(payload.get("data"), list):
                orders = payload["data"]
            else:
                orders = [payload]
        else:
            raise ValueError("Unsupported JSON structure returned by HTTP endpoint")

        logger.info("Get_Orders_HTTP task completed")
        return orders
    except Exception as exc:
        logger.error("Get_Orders_HTTP task failed", exc_info=exc)
        raise


def map_orders_to_csv(orders: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Map raw order JSON objects into flat CSV-ready row dictionaries.

    Each input order is transformed into a normalized row containing a fixed set
    of output fields. The function supports alternate source field names and can
    derive ``customer_name`` from a nested ``customer`` object when a direct
    name field is not present.

    Args:
        orders: A list of raw order dictionaries retrieved from the source API.

    Returns:
        List[Dict[str, Any]]: A list of flattened row dictionaries suitable for
        CSV output.

    Raises:
        Exception: Propagates any unexpected mapping errors.
    """
    logger.info("Map_Orders_To_CSV task started")
    try:
        mapped_rows: List[Dict[str, Any]] = []
        for order in orders:
            # Flatten common order fields from JSON into a CSV-friendly row structure.
            mapped_rows.append(
                {
                    "order_id": order.get("id", order.get("order_id", "")),
                    "customer_id": order.get("customer_id", ""),
                    "customer_name": (
                        order.get("customer_name")
                        or (
                            f"{order.get('customer', {}).get('first_name', '')} {order.get('customer', {}).get('last_name', '')}".strip()
                            if isinstance(order.get("customer"), dict)
                            else ""
                        )
                    ),
                    "status": str(order.get("status", "")).strip(),
                    "order_date": order.get("order_date", order.get("created_at", "")),
                    "total_amount": order.get("total_amount", order.get("amount", 0)),
                    "currency": order.get("currency", ""),
                }
            )
        logger.info("Map_Orders_To_CSV task completed")
        return mapped_rows
    except Exception as exc:
        logger.error("Map_Orders_To_CSV task failed", exc_info=exc)
        raise


def check_order_status(mapped_rows: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Split mapped order rows into complete and pending collections.

    Rows whose ``status`` value is ``complete`` or ``completed`` (case
    insensitive) are classified as complete. All other rows are classified as
    pending.

    Args:
        mapped_rows: A list of flattened order row dictionaries.

    Returns:
        Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]: A tuple containing
        two lists: complete orders first, pending orders second.

    Raises:
        Exception: Propagates any unexpected processing errors.
    """
    logger.info("Check_Order_Status task started")
    try:
        complete_orders: List[Dict[str, Any]] = []
        pending_orders: List[Dict[str, Any]] = []

        for row in mapped_rows:
            status = str(row.get("status", "")).strip().lower()
            if status in {"complete", "completed"}:
                complete_orders.append(row)
            else:
                pending_orders.append(row)

        logger.info("Check_Order_Status task completed")
        return complete_orders, pending_orders
    except Exception as exc:
        logger.error("Check_Order_Status task failed", exc_info=exc)
        raise


def _write_csv_file(output_path: str, rows: List[Dict[str, Any]]) -> None:
    """Write a list of row dictionaries to a CSV file.

    The function ensures that the destination directory exists before writing.
    It writes a fixed header row and ignores any extra keys present in the input
    row dictionaries.

    Args:
        output_path: The filesystem path of the CSV file to create or overwrite.
        rows: The row dictionaries to write.

    Returns:
        None
    """
    fieldnames = ["order_id", "customer_id", "customer_name", "status", "order_date", "total_amount", "currency"]
    output_dir = os.path.dirname(output_path)
    if output_dir:
        os.makedirs(output_dir, exist_ok=True)

    with open(output_path, "w", newline="", encoding="utf-8") as csv_file:
        writer = csv.DictWriter(csv_file, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def write_complete_orders(complete_orders: List[Dict[str, Any]]) -> None:
    """Write complete orders to the configured CSV output file.

    Args:
        complete_orders: A list of order rows classified as complete.

    Returns:
        None

    Raises:
        Exception: Propagates any file system or CSV writing errors.
    """
    logger.info("Write_Complete_Orders task started")
    try:
        _write_csv_file(COMPLETE_OUTPUT_PATH, complete_orders)
        logger.info("Write_Complete_Orders task completed")
    except Exception as exc:
        logger.error("Write_Complete_Orders task failed", exc_info=exc)
        raise


def write_pending_orders(pending_orders: List[Dict[str, Any]]) -> None:
    """Write pending orders to the configured CSV output file.

    Args:
        pending_orders: A list of order rows classified as pending.

    Returns:
        None

    Raises:
        Exception: Propagates any file system or CSV writing errors.
    """
    logger.info("Write_Pending_Orders task started")
    try:
        _write_csv_file(PENDING_OUTPUT_PATH, pending_orders)
        logger.info("Write_Pending_Orders task completed")
    except Exception as exc:
        logger.error("Write_Pending_Orders task failed", exc_info=exc)
        raise


def notify_on_error(error: Exception) -> None:
    """Send an email notification describing a process failure.

    The function builds a plain-text email containing the ``repr`` of the
    supplied exception and sends it using the configured SMTP server. TLS and
    SMTP authentication are applied when configured.

    Args:
        error: The exception that caused the integration to fail.

    Returns:
        None

    Raises:
        ValueError: If required SMTP or email configuration is missing.
        Exception: Propagates SMTP connection, authentication, or send errors.
    """
    logger.info("Notify_On_Error task started")
    try:
        if not (SMTP_HOST and ERROR_EMAIL_FROM and ERROR_EMAIL_TO):
            raise ValueError("SMTP/email notification configuration is incomplete")

        message = EmailMessage()
        message["From"] = ERROR_EMAIL_FROM
        message["To"] = ERROR_EMAIL_TO
        message["Subject"] = ERROR_EMAIL_SUBJECT
        message.set_content(f"Process failed with error:\n\n{repr(error)}")

        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as smtp:
            if SMTP_USE_TLS:
                smtp.starttls()
            if SMTP_USERNAME:
                smtp.login(SMTP_USERNAME, SMTP_PASSWORD)
            smtp.send_message(message)

        logger.info("Notify_On_Error task completed")
    except Exception as exc:
        logger.error("Notify_On_Error task failed", exc_info=exc)
        raise


def stop_process() -> None:
    """Log the end of the integration process.

    This task acts as a process boundary marker and does not perform any
    business logic beyond emitting start/completion log entries.

    Returns:
        None
    """
    logger.info("Stop task started")
    logger.info("Stop task completed")


def Sample_HTTP_To_FlatFile_Integration() -> None:
    """Execute the full HTTP-to-flat-file integration workflow.

    The process performs the following steps in order:

    1. Log process start.
    2. Retrieve orders from the HTTP source.
    3. Map raw orders into CSV-ready rows.
    4. Split rows into complete and pending groups.
    5. Write complete orders to one CSV file.
    6. Write pending orders to another CSV file.
    7. Log process stop.

    If any step fails, the function logs the failure, attempts to send an error
    notification email, and then re-raises the original exception.

    Returns:
        None

    Raises:
        Exception: Propagates any exception raised during processing after
            attempting error notification.
    """
    try:
        start_process()
        orders = get_orders_http()
        mapped_rows = map_orders_to_csv(orders)
        complete_orders, pending_orders = check_order_status(mapped_rows)
        write_complete_orders(complete_orders)
        write_pending_orders(pending_orders)
        stop_process()
    except Exception as exc:
        logger.error("Sample_HTTP_To_FlatFile_Integration failed", exc_info=exc)
        try:
            notify_on_error(exc)
        except Exception as notify_exc:
            logger.error("Error notification failed", exc_info=notify_exc)
        raise


if __name__ == "__main__":
    Sample_HTTP_To_FlatFile_Integration()