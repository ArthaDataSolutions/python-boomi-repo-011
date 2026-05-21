"""
OAuthApi_CustomerSync

Syncs CRM customer data from an OAuth-protected API into a Postgres warehouse.

This module reads runtime configuration from environment variables, retrieves an
OAuth access token using the client credentials grant, fetches customer records
updated since the last successful run, normalizes and maps those records into a
warehouse-compatible shape, performs an upsert into the configured Postgres
target table, and finally updates a local watermark file.

Source:
    Boomi

Inputs:
    - OAuth, API, SMTP, and database environment variables
    - Watermark file containing the last successful run timestamp

Outputs:
    - Upserted rows in ``dw.dim_customer`` or the configured target table
    - Updated watermark file
    - Summary and error logs
"""

import json
import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx
import pandas as pd
from sqlalchemy import create_engine, text

# Environment reads grouped at top
OAUTH_TOKEN_URL: str = os.environ.get("OAUTH_TOKEN_URL", "https://api.acmecorp.com/oauth2/token")
OAUTH_CLIENT_ID: str = os.environ.get("OAUTH_CLIENT_ID", "")
OAUTH_CLIENT_SECRET: str = os.environ.get("OAUTH_CLIENT_SECRET", "")
OAUTH_SCOPE: str = os.environ.get("OAUTH_SCOPE", "")
CRM_API_BASE_URL: str = os.environ.get("CRM_API_BASE_URL", "https://api.acmecorp.com")
CRM_CUSTOMERS_ENDPOINT: str = os.environ.get("CRM_CUSTOMERS_ENDPOINT", "/v1/customers")
HTTP_TIMEOUT_SECONDS: float = float(os.environ.get("HTTP_TIMEOUT_SECONDS", "60"))
WATERMARK_FILE_PATH: str = os.environ.get("WATERMARK_FILE_PATH", "./oauthapi_customer_sync_last_run.txt")
DEFAULT_LAST_RUN: str = os.environ.get("DEFAULT_LAST_RUN", "1970-01-01T00:00:00Z")
DB_URL: str = os.environ.get("DB_URL", "postgresql+psycopg2://postgres:postgres@localhost:5432/postgres")
DB_TARGET_TABLE: str = os.environ.get("DB_TARGET_TABLE", "dw.dim_customer")
SMTP_HOST: str = os.environ.get("SMTP_HOST", "localhost")
SMTP_PORT: int = int(os.environ.get("SMTP_PORT", "25"))
SMTP_USERNAME: str = os.environ.get("SMTP_USERNAME", "")
SMTP_PASSWORD: str = os.environ.get("SMTP_PASSWORD", "")
SMTP_USE_TLS: bool = os.environ.get("SMTP_USE_TLS", "false").lower() == "true"
MAIL_FROM: str = os.environ.get("MAIL_FROM", "noreply@acmecorp.com")
MAIL_TO: str = os.environ.get("MAIL_TO", "integration-ops@acmecorp.com")
PAGE_SIZE: int = int(os.environ.get("PAGE_SIZE", "500"))

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger(__name__)

_oauth_token_cache: Dict[str, Any] = {
    "access_token": None,
    "expires_at": None,
    "token_type": "Bearer",
}


def _send_email_notification(subject: str, body: str, recipients: str) -> None:
    """Send an email notification using the configured SMTP server.

    This helper is used for operational alerting, such as notifying support
    recipients when OAuth token acquisition fails.

    Args:
        subject: Email subject line.
        body: Plain-text email body.
        recipients: Recipient address or comma-separated recipient list.

    Raises:
        Exception: Propagates any SMTP or message-construction error after
            logging it.
    """
    import smtplib
    from email.message import EmailMessage

    logger.info("Starting notify task: send_email_notification")
    try:
        message = EmailMessage()
        message["Subject"] = subject
        message["From"] = MAIL_FROM
        message["To"] = recipients
        message.set_content(body)

        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=HTTP_TIMEOUT_SECONDS) as smtp:
            if SMTP_USE_TLS:
                smtp.starttls()
            if SMTP_USERNAME:
                smtp.login(SMTP_USERNAME, SMTP_PASSWORD)
            smtp.send_message(message)
        logger.info("Completed notify task: send_email_notification")
    except Exception as exc:
        logger.error("Error in send_email_notification: %s", exc, exc_info=True)
        raise


def _read_last_run_watermark() -> str:
    """Read the last successful run timestamp from the watermark file.

    If the configured watermark file does not exist or is empty, the configured
    default timestamp is returned instead.

    Returns:
        The last-run watermark as an ISO-8601 timestamp string.

    Raises:
        Exception: Propagates any filesystem error after logging it.
    """
    logger.info("Starting task: read_last_run_watermark")
    try:
        if os.path.exists(WATERMARK_FILE_PATH):
            with open(WATERMARK_FILE_PATH, "r", encoding="utf-8") as handle:
                value = handle.read().strip()
                if value:
                    logger.info("Completed task: read_last_run_watermark")
                    return value
        logger.info("Completed task: read_last_run_watermark")
        return DEFAULT_LAST_RUN
    except Exception as exc:
        logger.error("Error in read_last_run_watermark: %s", exc, exc_info=True)
        raise


def _write_last_run_watermark(value: str) -> None:
    """Persist the latest successful run timestamp to the watermark file.

    The parent directory is created if it does not already exist.

    Args:
        value: ISO-8601 timestamp string to write as the new watermark.

    Raises:
        Exception: Propagates any filesystem error after logging it.
    """
    logger.info("Starting task: write_last_run_watermark")
    try:
        directory = os.path.dirname(os.path.abspath(WATERMARK_FILE_PATH))
        os.makedirs(directory, exist_ok=True)
        with open(WATERMARK_FILE_PATH, "w", encoding="utf-8") as handle:
            handle.write(value)
        logger.info("Completed task: write_last_run_watermark")
    except Exception as exc:
        logger.error("Error in write_last_run_watermark: %s", exc, exc_info=True)
        raise


def _build_token_request_body() -> Dict[str, str]:
    """Build the OAuth client credentials token request payload.

    Returns:
        A form-encoded request body containing the OAuth grant type, client ID,
        client secret, and optional scope.

    Raises:
        Exception: Propagates unexpected errors after logging them.
    """
    logger.info("Starting task: build_token_request_body")
    try:
        body = {
            "grant_type": "client_credentials",
            "client_id": OAUTH_CLIENT_ID,
            "client_secret": OAUTH_CLIENT_SECRET,
        }
        if OAUTH_SCOPE:
            body["scope"] = OAUTH_SCOPE
        logger.info("Completed task: build_token_request_body")
        return body
    except Exception as exc:
        logger.error("Error in build_token_request_body: %s", exc, exc_info=True)
        raise


def _token_is_valid() -> bool:
    """Determine whether the cached OAuth token is still usable.

    A token is considered valid only when both an access token and expiration
    timestamp are present and the current UTC time is at least 60 seconds before
    the cached expiration time.

    Returns:
        ``True`` if the cached token is still valid; otherwise ``False``.
    """
    access_token = _oauth_token_cache.get("access_token")
    expires_at = _oauth_token_cache.get("expires_at")
    if not access_token or not expires_at:
        return False
    return datetime.now(timezone.utc).timestamp() < float(expires_at) - 60


def _request_oauth_token() -> str:
    """Retrieve an OAuth access token, using the cache when possible.

    If a non-expired token is already present in the in-memory cache, that token
    is returned. Otherwise, the function requests a new token from the configured
    OAuth token endpoint and updates the cache with the returned token metadata.

    Returns:
        The OAuth access token as a string. Returns an empty string if the token
        response does not contain an ``access_token`` value.

    Raises:
        Exception: Propagates HTTP, parsing, or other runtime errors after
            logging them.
    """
    logger.info("Starting task: request_oauth_token")
    try:
        if _token_is_valid():
            logger.info("Completed task: request_oauth_token")
            return str(_oauth_token_cache["access_token"])

        token_request_body = _build_token_request_body()
        headers = {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}

        with httpx.Client(timeout=HTTP_TIMEOUT_SECONDS) as client:
            response = client.post(OAUTH_TOKEN_URL, data=token_request_body, headers=headers)
            response.raise_for_status()
            token_payload = json.loads(response.text)

        access_token = token_payload.get("access_token")
        token_type = token_payload.get("token_type", "Bearer")
        expires_in = int(token_payload.get("expires_in", 3600))

        _oauth_token_cache["access_token"] = access_token
        _oauth_token_cache["token_type"] = token_type
        _oauth_token_cache["expires_at"] = datetime.now(timezone.utc).timestamp() + expires_in

        logger.info("Completed task: request_oauth_token")
        return str(access_token) if access_token is not None else ""
    except Exception as exc:
        logger.error("Error in request_oauth_token: %s", exc, exc_info=True)
        raise


def _fetch_customers(access_token: str, last_run: str) -> List[Dict[str, Any]]:
    """Fetch customer records updated since the provided watermark.

    The function supports multiple common API pagination response shapes,
    including payloads that expose records under ``customers``, ``items``, or
    ``data``, and pagination links under ``next``, ``nextPageUrl``, or
    ``links.next``.

    Args:
        access_token: OAuth bearer token used to authorize API requests.
        last_run: Watermark timestamp used to request only records updated since
            the previous successful run.

    Returns:
        A list of raw customer payload dictionaries aggregated across all pages.

    Raises:
        Exception: Propagates HTTP, parsing, or other runtime errors after
            logging them.
    """
    logger.info("Starting task: fetch_customers")
    try:
        all_customers: List[Dict[str, Any]] = []
        next_url: Optional[str] = None

        headers = {
            "Authorization": f"{_oauth_token_cache.get('token_type', 'Bearer')} {access_token}",
            "Accept": "application/json",
        }

        with httpx.Client(timeout=HTTP_TIMEOUT_SECONDS) as client:
            while True:
                if next_url:
                    url = next_url
                    params = None
                else:
                    url = f"{CRM_API_BASE_URL.rstrip('/')}/{CRM_CUSTOMERS_ENDPOINT.lstrip('/')}"
                    params = {"updatedSince": last_run, "pageSize": PAGE_SIZE}

                response = client.get(url, headers=headers, params=params)
                response.raise_for_status()
                payload = json.loads(response.text)

                # Support common API pagination response shapes.
                if isinstance(payload, dict):
                    page_customers = payload.get("customers") or payload.get("items") or payload.get("data") or []
                    next_url = payload.get("next") or payload.get("nextPageUrl") or payload.get("links", {}).get("next")
                elif isinstance(payload, list):
                    page_customers = payload
                    next_url = None
                else:
                    page_customers = []
                    next_url = None

                if not isinstance(page_customers, list):
                    page_customers = []

                all_customers.extend(page_customers)

                if not next_url:
                    break

        logger.info("Completed task: fetch_customers")
        return all_customers
    except Exception as exc:
        logger.error("Error in fetch_customers: %s", exc, exc_info=True)
        raise


def _parse_customers_to_dataframe(customers: List[Dict[str, Any]]) -> pd.DataFrame:
    """Normalize raw customer payloads into a pandas DataFrame.

    Args:
        customers: List of raw customer dictionaries returned by the CRM API.

    Returns:
        A normalized DataFrame produced by ``pandas.json_normalize``.

    Raises:
        Exception: Propagates normalization errors after logging them.
    """
    logger.info("Starting task: parse_customers_to_dataframe")
    try:
        df = pd.json_normalize(customers)
        logger.info("Completed task: parse_customers_to_dataframe")
        return df
    except Exception as exc:
        logger.error("Error in parse_customers_to_dataframe: %s", exc, exc_info=True)
        raise


def _map_customer_to_warehouse(df: pd.DataFrame) -> pd.DataFrame:
    """Map CRM customer fields into the warehouse dimension schema.

    This transformation normalizes several possible source field variants into a
    consistent target structure expected by the warehouse table. It also derives
    ``is_active`` from the textual status value and stores the original source
    payload as JSON in ``raw_payload``.

    Args:
        df: Source customer DataFrame produced from the CRM API payload.

    Returns:
        A DataFrame aligned to the warehouse schema with duplicate and null-key
        records removed.

    Raises:
        Exception: Propagates transformation errors after logging them.
    """
    logger.info("Starting task: map_customer_to_warehouse")
    try:
        if df.empty:
            mapped = pd.DataFrame(
                columns=[
                    "customer_id",
                    "customer_name",
                    "email",
                    "phone",
                    "status",
                    "created_at",
                    "updated_at",
                    "source_system",
                    "is_active",
                    "raw_payload",
                ]
            )
            logger.info("Completed task: map_customer_to_warehouse")
            return mapped

        mapped = pd.DataFrame()

        # Non-obvious map: normalize possible CRM field variants into warehouse dimension columns.
        mapped["customer_id"] = (
            df.get("id")
            .fillna(df.get("customerId"))
            .fillna(df.get("customer_id"))
            if "id" in df.columns or "customerId" in df.columns or "customer_id" in df.columns
            else None
        )
        mapped["customer_name"] = (
            df.get("name")
            .fillna(df.get("fullName"))
            .fillna(df.get("customerName"))
            if "name" in df.columns or "fullName" in df.columns or "customerName" in df.columns
            else None
        )
        mapped["email"] = (
            df.get("email")
            .fillna(df.get("primaryEmail"))
            if "email" in df.columns or "primaryEmail" in df.columns
            else None
        )
        mapped["phone"] = (
            df.get("phone")
            .fillna(df.get("primaryPhone"))
            if "phone" in df.columns or "primaryPhone" in df.columns
            else None
        )
        mapped["status"] = df.get("status") if "status" in df.columns else None
        mapped["created_at"] = (
            df.get("createdAt")
            .fillna(df.get("created_at"))
            if "createdAt" in df.columns or "created_at" in df.columns
            else None
        )
        mapped["updated_at"] = (
            df.get("updatedAt")
            .fillna(df.get("updated_at"))
            .fillna(df.get("lastModified"))
            if "updatedAt" in df.columns or "updated_at" in df.columns or "lastModified" in df.columns
            else None
        )
        mapped["source_system"] = "CRM"
        mapped["is_active"] = mapped["status"].astype(str).str.lower().isin(["active", "enabled", "true", "1"])
        mapped["raw_payload"] = df.apply(lambda row: json.dumps(row.dropna().to_dict(), default=str), axis=1)

        mapped = mapped.dropna(subset=["customer_id"]).drop_duplicates(subset=["customer_id"], keep="last")
        logger.info("Completed task: map_customer_to_warehouse")
        return mapped
    except Exception as exc:
        logger.error("Error in map_customer_to_warehouse: %s", exc, exc_info=True)
        raise


def _upsert_customers_to_postgres(df: pd.DataFrame) -> int:
    """Upsert mapped customer records into the configured Postgres table.

    The function performs a bulk insert using SQLAlchemy and resolves conflicts
    on ``customer_id`` by updating all mutable target columns.

    Args:
        df: Warehouse-shaped customer DataFrame to persist.

    Returns:
        The number of rows submitted for upsert.

    Raises:
        Exception: Propagates database or SQL execution errors after logging
            them.
    """
    logger.info("Starting task: upsert_customers_to_postgres")
    try:
        if df.empty:
            logger.info("Completed task: upsert_customers_to_postgres")
            return 0

        engine = create_engine(DB_URL)
        rows: List[Dict[str, Any]] = df.to_dict(orient="records")

        upsert_sql = text(
            f"""
            INSERT INTO {DB_TARGET_TABLE} (
                customer_id,
                customer_name,
                email,
                phone,
                status,
                created_at,
                updated_at,
                source_system,
                is_active,
                raw_payload
            ) VALUES (
                :customer_id,
                :customer_name,
                :email,
                :phone,
                :status,
                :created_at,
                :updated_at,
                :source_system,
                :is_active,
                :raw_payload
            )
            ON CONFLICT (customer_id) DO UPDATE SET
                customer_name = EXCLUDED.customer_name,
                email = EXCLUDED.email,
                phone = EXCLUDED.phone,
                status = EXCLUDED.status,
                created_at = EXCLUDED.created_at,
                updated_at = EXCLUDED.updated_at,
                source_system = EXCLUDED.source_system,
                is_active = EXCLUDED.is_active,
                raw_payload = EXCLUDED.raw_payload
            """
        )

        with engine.begin() as connection:
            connection.execute(upsert_sql, rows)

        logger.info("Completed task: upsert_customers_to_postgres")
        return len(rows)
    except Exception as exc:
        logger.error("Error in upsert_customers_to_postgres: %s", exc, exc_info=True)
        raise


def _compute_new_watermark(df: pd.DataFrame, prior_last_run: str) -> str:
    """Compute the next watermark from the mapped customer DataFrame.

    The latest non-null ``updated_at`` value is parsed as UTC and returned in
    ISO-8601 format with a trailing ``Z``. If no usable timestamp is available,
    the prior watermark is preserved.

    Args:
        df: Warehouse-shaped customer DataFrame.
        prior_last_run: Previously persisted watermark value.

    Returns:
        The new watermark timestamp, or ``prior_last_run`` when no newer value
        can be derived.

    Raises:
        Exception: Propagates timestamp parsing or other runtime errors after
            logging them.
    """
    logger.info("Starting task: compute_new_watermark")
    try:
        if df.empty or "updated_at" not in df.columns:
            logger.info("Completed task: compute_new_watermark")
            return prior_last_run

        updated_series = pd.to_datetime(df["updated_at"], errors="coerce", utc=True).dropna()
        if updated_series.empty:
            logger.info("Completed task: compute_new_watermark")
            return prior_last_run

        new_value = updated_series.max().isoformat().replace("+00:00", "Z")
        logger.info("Completed task: compute_new_watermark")
        return new_value
    except Exception as exc:
        logger.error("Error in compute_new_watermark: %s", exc, exc_info=True)
        raise


def OAuthApi_CustomerSync() -> None:
    """Run the end-to-end CRM customer synchronization flow.

    The flow performs the following steps:

    1. Read the last successful run watermark.
    2. Acquire an OAuth access token.
    3. Fetch customer records updated since the watermark.
    4. Normalize and map the records into warehouse format.
    5. Upsert the mapped records into Postgres.
    6. Compute and persist the new watermark.

    If token acquisition fails, an email alert is sent before the flow raises an
    exception.

    Raises:
        RuntimeError: If no usable OAuth token is acquired.
        Exception: Propagates any other runtime error after logging it.
    """
    logger.info("Starting flow: OAuthApi_CustomerSync")
    try:
        last_run = _read_last_run_watermark()

        access_token = _request_oauth_token()

        if access_token is None or str(access_token).strip() == "":
            message = "Failed to acquire CRM OAuth token; customer sync aborted."
            logger.error(message)
            _send_email_notification("Alert: OAuth Token Failed", message, MAIL_TO)
            raise RuntimeError(message)

        customers = _fetch_customers(access_token, last_run)
        customer_df = _parse_customers_to_dataframe(customers)
        warehouse_df = _map_customer_to_warehouse(customer_df)
        upserted_count = _upsert_customers_to_postgres(warehouse_df)

        new_last_run = _compute_new_watermark(warehouse_df, last_run)
        _write_last_run_watermark(new_last_run)

        logger.info("CRM customer sync complete. Rows upserted: %s", upserted_count)
        logger.info("Completed flow: OAuthApi_CustomerSync")
    except Exception as exc:
        logger.error("Error in OAuthApi_CustomerSync: %s", exc, exc_info=True)
        raise


if __name__ == "__main__":
    OAuthApi_CustomerSync()