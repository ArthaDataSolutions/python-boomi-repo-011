"""
XmlToJson_PartnerCatalogSync
Source: Dell Boomi
Syncs supplier catalog XML from SFTP, maps products to JSON, routes by stock, posts to APIs, and emails a run summary.
Inputs: SFTP XML catalog, API credentials/config, SMTP config
Outputs: Storefront/archive API posts, summary email
"""

import json
import logging
import os
import smtplib
from email.message import EmailMessage
from io import BytesIO
from typing import Any, Dict, List, Optional, Tuple

import httpx
import paramiko
from lxml import etree

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger(__name__)

SFTP_HOST = os.environ.get("SFTP_HOST", "localhost")
SFTP_PORT = int(os.environ.get("SFTP_PORT", "22"))
SFTP_USERNAME = os.environ.get("SFTP_USERNAME", "supplier_user")
SFTP_PASSWORD = os.environ.get("SFTP_PASSWORD", "")
SFTP_PRIVATE_KEY_PATH = os.environ.get("SFTP_PRIVATE_KEY_PATH", "")
SFTP_PRIVATE_KEY_PASSPHRASE = os.environ.get("SFTP_PRIVATE_KEY_PASSPHRASE", "")
SFTP_REMOTE_PATH = os.environ.get("SFTP_REMOTE_PATH", "/inbound/catalog.xml")

ECOM_API_BASE_URL = os.environ.get("ECOM_API_BASE_URL", "https://api.example.com")
ECOM_API_TIMEOUT_SECONDS = float(os.environ.get("ECOM_API_TIMEOUT_SECONDS", "30"))
ECOM_API_AUTH_TYPE = os.environ.get("ECOM_API_AUTH_TYPE", "none")
ECOM_API_BEARER_TOKEN = os.environ.get("ECOM_API_BEARER_TOKEN", "")
ECOM_API_CLIENT_ID = os.environ.get("ECOM_API_CLIENT_ID", "")
ECOM_API_CLIENT_SECRET = os.environ.get("ECOM_API_CLIENT_SECRET", "")
ECOM_API_TOKEN_URL = os.environ.get("ECOM_API_TOKEN_URL", "")
ECOM_API_SCOPE = os.environ.get("ECOM_API_SCOPE", "")
ECOM_API_STORE_POST_PATH = os.environ.get("ECOM_API_STORE_POST_PATH", "/catalog/items")
ECOM_API_ARCHIVE_POST_PATH = os.environ.get("ECOM_API_ARCHIVE_POST_PATH", "/catalog/archive")
ECOM_API_EXTRA_HEADERS = os.environ.get("ECOM_API_EXTRA_HEADERS", "{}")

SMTP_HOST = os.environ.get("SMTP_HOST", "localhost")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "25"))
SMTP_USERNAME = os.environ.get("SMTP_USERNAME", "")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
SMTP_USE_TLS = os.environ.get("SMTP_USE_TLS", "false").lower() == "true"
SMTP_USE_SSL = os.environ.get("SMTP_USE_SSL", "false").lower() == "true"
SMTP_FROM = os.environ.get("SMTP_FROM", "noreply@acmecorp.com")
SMTP_TO = os.environ.get("SMTP_TO", "merchandising-ops@acmecorp.com")
SMTP_SUBJECT = os.environ.get("SMTP_SUBJECT", "Partner Catalog Sync Summary")

_oauth_token_cache: Dict[str, Any] = {}


def _parse_json_env(value: str, default: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    try:
        parsed = json.loads(value) if value else {}
        return parsed if isinstance(parsed, dict) else (default or {})
    except Exception as exc:
        logger.error("Failed to parse JSON env value: %s", exc, exc_info=True)
        return default or {}


def _load_private_key() -> Optional[paramiko.PKey]:
    if not SFTP_PRIVATE_KEY_PATH:
        return None

    key_loaders = (
        paramiko.RSAKey.from_private_key_file,
        paramiko.Ed25519Key.from_private_key_file,
        paramiko.ECDSAKey.from_private_key_file,
        paramiko.DSSKey.from_private_key_file,
    )
    last_error: Optional[Exception] = None
    for loader in key_loaders:
        try:
            return loader(SFTP_PRIVATE_KEY_PATH, password=SFTP_PRIVATE_KEY_PASSPHRASE or None)
        except Exception as exc:
            last_error = exc
    if last_error:
        logger.error("Unable to load SFTP private key: %s", last_error, exc_info=True)
        raise last_error
    return None


def _get_oauth_token() -> str:
    if ECOM_API_AUTH_TYPE.lower() != "oauth2":
        return ECOM_API_BEARER_TOKEN

    if _oauth_token_cache.get("access_token"):
        return _oauth_token_cache["access_token"]

    if not ECOM_API_TOKEN_URL or not ECOM_API_CLIENT_ID or not ECOM_API_CLIENT_SECRET:
        raise ValueError("OAuth2 is enabled but token URL/client credentials are not fully configured")

    data = {
        "grant_type": "client_credentials",
        "client_id": ECOM_API_CLIENT_ID,
        "client_secret": ECOM_API_CLIENT_SECRET,
    }
    if ECOM_API_SCOPE:
        data["scope"] = ECOM_API_SCOPE

    try:
        with httpx.Client(timeout=ECOM_API_TIMEOUT_SECONDS) as client:
            response = client.post(ECOM_API_TOKEN_URL, data=data)
            response.raise_for_status()
            token_payload = response.json()
            access_token = token_payload.get("access_token")
            if not access_token:
                raise ValueError("OAuth token response missing access_token")
            _oauth_token_cache["access_token"] = access_token
            _oauth_token_cache["token_payload"] = token_payload
            return access_token
    except Exception as exc:
        logger.error("OAuth token request failed: %s", exc, exc_info=True)
        raise


def _build_api_headers() -> Dict[str, str]:
    headers = {"Content-Type": "application/json"}
    headers.update(_parse_json_env(ECOM_API_EXTRA_HEADERS, {}))
    token = _get_oauth_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def fetch_catalog_xml_from_sftp() -> bytes:
    logger.info("Starting task: Get Catalog XML from Supplier SFTP")
    transport: Optional[paramiko.Transport] = None
    sftp_client: Optional[paramiko.SFTPClient] = None
    try:
        transport = paramiko.Transport((SFTP_HOST, SFTP_PORT))
        private_key = _load_private_key()
        if private_key is not None:
            transport.connect(username=SFTP_USERNAME, pkey=private_key)
        else:
            transport.connect(username=SFTP_USERNAME, password=SFTP_PASSWORD)
        sftp_client = paramiko.SFTPClient.from_transport(transport)
        with sftp_client.open(SFTP_REMOTE_PATH, "rb") as remote_file:
            content = remote_file.read()
        logger.info("Completed task: Get Catalog XML from Supplier SFTP")
        return content
    except Exception as exc:
        logger.error("Error in Get Catalog XML from Supplier SFTP: %s", exc, exc_info=True)
        raise
    finally:
        if sftp_client is not None:
            sftp_client.close()
        if transport is not None:
            transport.close()


def split_products_from_catalog_xml(xml_bytes: bytes) -> List[etree._Element]:
    logger.info("Starting task: Split per <Product> Element")
    try:
        parser = etree.XMLParser(remove_blank_text=True, recover=False)
        root = etree.parse(BytesIO(xml_bytes), parser).getroot()
        products = root.xpath("/Catalog/Product")
        logger.info("Completed task: Split per <Product> Element")
        return products
    except Exception as exc:
        logger.error("Error in Split per <Product> Element: %s", exc, exc_info=True)
        raise


def parse_product_xml_to_profile(product_element: etree._Element) -> Dict[str, Any]:
    logger.info("Starting task: Parse XML to Profile")
    try:
        def text_at(path: str) -> Optional[str]:
            result = product_element.xpath(path)
            if not result:
                return None
            value = result[0]
            if isinstance(value, etree._Element):
                return value.text.strip() if value.text is not None else None
            return str(value).strip()

        def int_at(path: str, default: int = 0) -> int:
            value = text_at(path)
            if value in (None, ""):
                return default
            return int(float(value))

        def float_at(path: str, default: float = 0.0) -> float:
            value = text_at(path)
            if value in (None, ""):
                return default
            return float(value)

        profile = {
            "product_id": text_at("./ProductID") or text_at("./Id") or text_at("./SKU") or "",
            "sku": text_at("./SKU") or text_at("./ProductID") or "",
            "name": text_at("./Name") or "",
            "description": text_at("./Description") or "",
            "category": text_at("./Category") or "",
            "brand": text_at("./Brand") or "",
            "price": float_at("./Price", 0.0),
            "currency": text_at("./Currency") or "USD",
            "onHand": int_at("./OnHand", 0),
            "supplier_status": text_at("./Status") or "",
            "source_xml": etree.tostring(product_element, encoding="unicode"),
        }
        logger.info("Completed task: Parse XML to Profile")
        return profile
    except Exception as exc:
        logger.error("Error in Parse XML to Profile: %s", exc, exc_info=True)
        raise


def map_xml_product_to_json_catalog_item(product_profile: Dict[str, Any]) -> Dict[str, Any]:
    logger.info("Starting task: Map XML Product -> JSON CatalogItem")
    try:
        # Map Boomi-style product fields into a storefront-ready JSON payload.
        catalog_item = {
            "id": product_profile["product_id"] or product_profile["sku"],
            "sku": product_profile["sku"],
            "title": product_profile["name"],
            "description": product_profile["description"],
            "category": product_profile["category"],
            "brand": product_profile["brand"],
            "price": {
                "amount": round(float(product_profile.get("price", 0.0)), 2),
                "currency": product_profile.get("currency", "USD"),
            },
            "inventory": {
                "on_hand": int(product_profile.get("onHand", 0)),
                "in_stock": int(product_profile.get("onHand", 0)) > 0,
            },
            "status": "ACTIVE" if int(product_profile.get("onHand", 0)) > 0 else "OUT_OF_STOCK",
            "source": "supplier_catalog",
        }
        logger.info("Completed task: Map XML Product -> JSON CatalogItem")
        return catalog_item
    except Exception as exc:
        logger.error("Error in Map XML Product -> JSON CatalogItem: %s", exc, exc_info=True)
        raise


def is_in_stock(product_profile: Dict[str, Any]) -> bool:
    logger.info("Starting task: In Stock?")
    try:
        result = int(product_profile.get("onHand", 0)) > 0
        logger.info("Completed task: In Stock?")
        return result
    except Exception as exc:
        logger.error("Error in In Stock?: %s", exc, exc_info=True)
        raise


def post_catalog_item_to_storefront_api(catalog_item: Dict[str, Any]) -> Dict[str, Any]:
    logger.info("Starting task: POST CatalogItem to Storefront API")
    try:
        url = f"{ECOM_API_BASE_URL.rstrip('/')}/{ECOM_API_STORE_POST_PATH.lstrip('/')}"
        headers = _build_api_headers()
        with httpx.Client(timeout=ECOM_API_TIMEOUT_SECONDS) as client:
            response = client.post(url, headers=headers, content=json.dumps(catalog_item))
            if response.status_code == 401 and ECOM_API_AUTH_TYPE.lower() == "oauth2":
                _oauth_token_cache.clear()
                headers = _build_api_headers()
                response = client.post(url, headers=headers, content=json.dumps(catalog_item))
            response.raise_for_status()
            result = {
                "status_code": response.status_code,
                "response_body": response.text,
                "target": "storefront",
            }
        logger.info("Completed task: POST CatalogItem to Storefront API")
        return result
    except Exception as exc:
        logger.error("Error in POST CatalogItem to Storefront API: %s", exc, exc_info=True)
        raise


def post_out_of_stock_to_archive_index(catalog_item: Dict[str, Any]) -> Dict[str, Any]:
    logger.info("Starting task: POST Out-of-Stock to Archive Index")
    try:
        url = f"{ECOM_API_BASE_URL.rstrip('/')}/{ECOM_API_ARCHIVE_POST_PATH.lstrip('/')}"
        headers = _build_api_headers()
        with httpx.Client(timeout=ECOM_API_TIMEOUT_SECONDS) as client:
            response = client.post(url, headers=headers, content=json.dumps(catalog_item))
            if response.status_code == 401 and ECOM_API_AUTH_TYPE.lower() == "oauth2":
                _oauth_token_cache.clear()
                headers = _build_api_headers()
                response = client.post(url, headers=headers, content=json.dumps(catalog_item))
            response.raise_for_status()
            result = {
                "status_code": response.status_code,
                "response_body": response.text,
                "target": "archive",
            }
        logger.info("Completed task: POST Out-of-Stock to Archive Index")
        return result
    except Exception as exc:
        logger.error("Error in POST Out-of-Stock to Archive Index: %s", exc, exc_info=True)
        raise


def send_summary_email(items_processed: int, posted_count: int, archived_count: int, failed_count: int) -> None:
    logger.info("Starting task: Email Run Summary")
    try:
        body = (
            f"Partner catalog sync complete. Items processed: {items_processed}\n"
            f"Posted to storefront: {posted_count}\n"
            f"Archived as out-of-stock: {archived_count}\n"
            f"Failed: {failed_count}\n"
        )

        message = EmailMessage()
        message["From"] = SMTP_FROM
        message["To"] = SMTP_TO
        message["Subject"] = SMTP_SUBJECT
        message.set_content(body)

        if SMTP_USE_SSL:
            with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT) as smtp:
                if SMTP_USERNAME:
                    smtp.login(SMTP_USERNAME, SMTP_PASSWORD)
                smtp.send_message(message)
        else:
            with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as smtp:
                if SMTP_USE_TLS:
                    smtp.starttls()
                if SMTP_USERNAME:
                    smtp.login(SMTP_USERNAME, SMTP_PASSWORD)
                smtp.send_message(message)

        logger.info("Completed task: Email Run Summary")
    except Exception as exc:
        logger.error("Error in Email Run Summary: %s", exc, exc_info=True)
        raise


def XmlToJson_PartnerCatalogSync() -> None:
    logger.info("Starting process: XmlToJson_PartnerCatalogSync")
    items_processed = 0
    posted_count = 0
    archived_count = 0
    failed_count = 0

    try:
        xml_bytes = fetch_catalog_xml_from_sftp()
        product_elements = split_products_from_catalog_xml(xml_bytes)

        for product_element in product_elements:
            items_processed += 1
            try:
                product_profile = parse_product_xml_to_profile(product_element)
                catalog_item = map_xml_product_to_json_catalog_item(product_profile)

                if is_in_stock(product_profile):
                    post_catalog_item_to_storefront_api(catalog_item)
                    posted_count += 1
                else:
                    post_out_of_stock_to_archive_index(catalog_item)
                    archived_count += 1
            except Exception as exc:
                failed_count += 1
                logger.error("Failed processing product #%s: %s", items_processed, exc, exc_info=True)
                raise

        send_summary_email(items_processed, posted_count, archived_count, failed_count)
        logger.info("Completed process: XmlToJson_PartnerCatalogSync")
    except Exception as exc:
        logger.error("Process failed: %s", exc, exc_info=True)
        raise


if __name__ == "__main__":
    XmlToJson_PartnerCatalogSync()