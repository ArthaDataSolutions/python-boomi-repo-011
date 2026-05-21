import importlib
import json
from unittest.mock import MagicMock, patch

import pytest
from lxml import etree

MODULE_NAME = "XmlToJson_PartnerCatalogSync"
mod = importlib.import_module(MODULE_NAME)


@pytest.fixture(autouse=True)
def clear_oauth_cache():
    """Clear OAuth cache before and after each test for isolation."""
    mod._oauth_token_cache.clear()
    yield
    mod._oauth_token_cache.clear()


@pytest.fixture
def sample_xml_bytes():
    """Provide a valid catalog XML payload with two products."""
    return b"""
    <Catalog>
        <Product>
            <ProductID>P1</ProductID>
            <SKU>SKU1</SKU>
            <Name>Widget</Name>
            <Description>Primary widget</Description>
            <Category>Tools</Category>
            <Brand>Acme</Brand>
            <Price>12.345</Price>
            <Currency>USD</Currency>
            <OnHand>5</OnHand>
            <Status>Available</Status>
        </Product>
        <Product>
            <ProductID>P2</ProductID>
            <SKU>SKU2</SKU>
            <Name>Gadget</Name>
            <OnHand>0</OnHand>
        </Product>
    </Catalog>
    """


@pytest.fixture
def sample_product_element(sample_xml_bytes):
    """Provide the first product element parsed from sample XML."""
    root = etree.fromstring(sample_xml_bytes)
    return root.xpath("/Catalog/Product")[0]


@pytest.fixture
def sample_profile():
    """Provide a representative parsed product profile."""
    return {
        "product_id": "P1",
        "sku": "SKU1",
        "name": "Widget",
        "description": "Primary widget",
        "category": "Tools",
        "brand": "Acme",
        "price": 12.345,
        "currency": "USD",
        "onHand": 5,
        "supplier_status": "Available",
        "source_xml": "<Product/>",
    }


class DummyResponse:
    """Simple HTTP response test double for httpx interactions."""

    def __init__(self, status_code=200, text="ok", json_data=None, raise_exc=None):
        self.status_code = status_code
        self.text = text
        self._json_data = json_data or {}
        self._raise_exc = raise_exc

    def raise_for_status(self):
        if self._raise_exc:
            raise self._raise_exc

    def json(self):
        return self._json_data


class DummyHttpxClient:
    """Context-manager HTTP client double that returns queued responses."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.posts = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def post(self, url, **kwargs):
        self.posts.append((url, kwargs))
        if not self.responses:
            raise AssertionError("No queued response available")
        return self.responses.pop(0)


class DummyRemoteFile:
    """Context-manager remote file double for SFTP reads."""

    def __init__(self, content):
        self.content = content

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self):
        return self.content


def test_parse_json_env_returns_dict_for_valid_json_object():
    """It returns the parsed dictionary when valid JSON object text is provided."""
    result = mod._parse_json_env('{"X-Test": "1", "X-Trace": "abc"}')
    assert result == {"X-Test": "1", "X-Trace": "abc"}


def test_parse_json_env_returns_default_for_non_dict_json():
    """It falls back to the default when JSON parses to a non-dict type."""
    result = mod._parse_json_env('[1, 2, 3]', {"fallback": "yes"})
    assert result == {"fallback": "yes"}


def test_parse_json_env_returns_empty_dict_for_invalid_json_without_default():
    """It returns an empty dict when invalid JSON is provided and no default exists."""
    result = mod._parse_json_env('{invalid json')
    assert result == {}


def test_load_private_key_returns_none_when_path_not_configured():
    """It returns None immediately when no private key path is configured."""
    with patch.object(mod, "SFTP_PRIVATE_KEY_PATH", ""):
        assert mod._load_private_key() is None


def test_load_private_key_returns_first_successful_loader_result():
    """It returns the first successfully loaded private key from available loaders."""
    key_obj = object()
    with patch.object(mod, "SFTP_PRIVATE_KEY_PATH", "/tmp/key.pem"), \
         patch.object(mod, "SFTP_PRIVATE_KEY_PASSPHRASE", "secret"), \
         patch.object(mod.paramiko.RSAKey, "from_private_key_file", side_effect=Exception("rsa fail")), \
         patch.object(mod.paramiko.Ed25519Key, "from_private_key_file", return_value=key_obj) as ed_loader:
        result = mod._load_private_key()
    assert result is key_obj
    ed_loader.assert_called_once_with("/tmp/key.pem", password="secret")


def test_load_private_key_raises_last_error_when_all_loaders_fail():
    """It raises the last loader exception when every private key loader fails."""
    last_exc = ValueError("dss fail")
    with patch.object(mod, "SFTP_PRIVATE_KEY_PATH", "/tmp/key.pem"), \
         patch.object(mod.paramiko.RSAKey, "from_private_key_file", side_effect=Exception("rsa fail")), \
         patch.object(mod.paramiko.Ed25519Key, "from_private_key_file", side_effect=Exception("ed fail")), \
         patch.object(mod.paramiko.ECDSAKey, "from_private_key_file", side_effect=Exception("ecdsa fail")), \
         patch.object(mod.paramiko.DSSKey, "from_private_key_file", side_effect=last_exc):
        with pytest.raises(ValueError, match="dss fail"):
            mod._load_private_key()


def test_get_oauth_token_returns_bearer_token_when_auth_type_is_not_oauth2():
    """It returns the configured bearer token directly for non-OAuth auth types."""
    with patch.object(mod, "ECOM_API_AUTH_TYPE", "none"), patch.object(mod, "ECOM_API_BEARER_TOKEN", "static-token"):
        assert mod._get_oauth_token() == "static-token"


def test_get_oauth_token_returns_cached_token_without_http_call():
    """It uses the cached OAuth token when one is already stored."""
    mod._oauth_token_cache["access_token"] = "cached-token"
    with patch.object(mod, "ECOM_API_AUTH_TYPE", "oauth2"), patch.object(mod.httpx, "Client") as client_cls:
        assert mod._get_oauth_token() == "cached-token"
        client_cls.assert_not_called()


def test_get_oauth_token_raises_when_oauth_config_missing():
    """It raises a ValueError when OAuth2 is enabled but required config is incomplete."""
    with patch.object(mod, "ECOM_API_AUTH_TYPE", "oauth2"), \
         patch.object(mod, "ECOM_API_TOKEN_URL", ""), \
         patch.object(mod, "ECOM_API_CLIENT_ID", "client"), \
         patch.object(mod, "ECOM_API_CLIENT_SECRET", "secret"):
        with pytest.raises(ValueError, match="not fully configured"):
            mod._get_oauth_token()


def test_get_oauth_token_requests_and_caches_token_successfully():
    """It requests an OAuth token, returns it, and stores it in cache."""
    client = DummyHttpxClient([
        DummyResponse(json_data={"access_token": "oauth-token", "expires_in": 3600})
    ])
    with patch.object(mod, "ECOM_API_AUTH_TYPE", "oauth2"), \
         patch.object(mod, "ECOM_API_TOKEN_URL", "https://auth.example/token"), \
         patch.object(mod, "ECOM_API_CLIENT_ID", "client"), \
         patch.object(mod, "ECOM_API_CLIENT_SECRET", "secret"), \
         patch.object(mod, "ECOM_API_SCOPE", "catalog.write"), \
         patch.object(mod.httpx, "Client", return_value=client):
        token = mod._get_oauth_token()
    assert token == "oauth-token"
    assert mod._oauth_token_cache["access_token"] == "oauth-token"
    post_url, kwargs = client.posts[0]
    assert post_url == "https://auth.example/token"
    assert kwargs["data"]["scope"] == "catalog.write"


def test_get_oauth_token_raises_when_response_missing_access_token():
    """It raises ValueError when the token endpoint response lacks access_token."""
    client = DummyHttpxClient([DummyResponse(json_data={"token_type": "Bearer"})])
    with patch.object(mod, "ECOM_API_AUTH_TYPE", "oauth2"), \
         patch.object(mod, "ECOM_API_TOKEN_URL", "https://auth.example/token"), \
         patch.object(mod, "ECOM_API_CLIENT_ID", "client"), \
         patch.object(mod, "ECOM_API_CLIENT_SECRET", "secret"), \
         patch.object(mod.httpx, "Client", return_value=client):
        with pytest.raises(ValueError, match="missing access_token"):
            mod._get_oauth_token()


def test_build_api_headers_includes_content_type_extra_headers_and_authorization():
    """It merges default, extra, and authorization headers into the API request headers."""
    with patch.object(mod, "ECOM_API_EXTRA_HEADERS", '{"X-Env": "test"}'), \
         patch.object(mod, "_get_oauth_token", return_value="abc123"):
        headers = mod._build_api_headers()
    assert headers["Content-Type"] == "application/json"
    assert headers["X-Env"] == "test"
    assert headers["Authorization"] == "Bearer abc123"


def test_fetch_catalog_xml_from_sftp_uses_password_auth_and_returns_bytes():
    """It connects with username/password, reads the remote file, and closes resources."""
    transport = MagicMock()
    sftp_client = MagicMock()
    sftp_client.open.return_value = DummyRemoteFile(b"<Catalog/>")
    with patch.object(mod.paramiko, "Transport", return_value=transport) as transport_cls, \
         patch.object(mod, "_load_private_key", return_value=None), \
         patch.object(mod.paramiko.SFTPClient, "from_transport", return_value=sftp_client), \
         patch.object(mod, "SFTP_HOST", "host"), \
         patch.object(mod, "SFTP_PORT", 22), \
         patch.object(mod, "SFTP_USERNAME", "user"), \
         patch.object(mod, "SFTP_PASSWORD", "pass"), \
         patch.object(mod, "SFTP_REMOTE_PATH", "/inbound/catalog.xml"):
        result = mod.fetch_catalog_xml_from_sftp()
    assert result == b"<Catalog/>"
    transport_cls.assert_called_once_with(("host", 22))
    transport.connect.assert_called_once_with(username="user", password="pass")
    sftp_client.open.assert_called_once_with("/inbound/catalog.xml", "rb")
    sftp_client.close.assert_called_once()
    transport.close.assert_called_once()


def test_fetch_catalog_xml_from_sftp_uses_private_key_when_available():
    """It connects with a private key when one is successfully loaded."""
    transport = MagicMock()
    sftp_client = MagicMock()
    sftp_client.open.return_value = DummyRemoteFile(b"data")
    key_obj = object()
    with patch.object(mod.paramiko, "Transport", return_value=transport), \
         patch.object(mod, "_load_private_key", return_value=key_obj), \
         patch.object(mod.paramiko.SFTPClient, "from_transport", return_value=sftp_client), \
         patch.object(mod, "SFTP_USERNAME", "user"):
        result = mod.fetch_catalog_xml_from_sftp()
    assert result == b"data"
    transport.connect.assert_called_once_with(username="user", pkey=key_obj)


def test_fetch_catalog_xml_from_sftp_closes_transport_when_open_fails():
    """It closes opened transport resources even when reading the remote file fails."""
    transport = MagicMock()
    sftp_client = MagicMock()
    sftp_client.open.side_effect = OSError("cannot open")
    with patch.object(mod.paramiko, "Transport", return_value=transport), \
         patch.object(mod, "_load_private_key", return_value=None), \
         patch.object(mod.paramiko.SFTPClient, "from_transport", return_value=sftp_client):
        with pytest.raises(OSError, match="cannot open"):
            mod.fetch_catalog_xml_from_sftp()
    sftp_client.close.assert_called_once()
    transport.close.assert_called_once()


def test_split_products_from_catalog_xml_returns_product_elements(sample_xml_bytes):
    """It parses XML and returns each Product element under the Catalog root."""
    products = mod.split_products_from_catalog_xml(sample_xml_bytes)
    assert len(products) == 2
    assert all(isinstance(p, etree._Element) for p in products)
    assert products[0].xpath("./ProductID/text()")[0] == "P1"


def test_split_products_from_catalog_xml_raises_for_invalid_xml():
    """It raises an XML parsing error when malformed XML is provided."""
    with pytest.raises(Exception):
        mod.split_products_from_catalog_xml(b"<Catalog><Product></Catalog>")


def test_parse_product_xml_to_profile_maps_all_expected_fields(sample_product_element):
    """It extracts text, numeric values, defaults, and source XML into a profile dict."""
    profile = mod.parse_product_xml_to_profile(sample_product_element)
    assert profile["product_id"] == "P1"
    assert profile["sku"] == "SKU1"
    assert profile["name"] == "Widget"
    assert profile["description"] == "Primary widget"
    assert profile["category"] == "Tools"
    assert profile["brand"] == "Acme"
    assert profile["price"] == 12.345
    assert profile["currency"] == "USD"
    assert profile["onHand"] == 5
    assert profile["supplier_status"] == "Available"
    assert "<Product>" in profile["source_xml"]


def test_parse_product_xml_to_profile_uses_fallbacks_and_defaults_for_missing_fields():
    """It falls back across ID fields and applies default values for missing optional fields."""
    element = etree.fromstring(
        b"<Product><SKU>SKU_ONLY</SKU><Name>Only SKU</Name><Price></Price><OnHand></OnHand></Product>"
    )
    profile = mod.parse_product_xml_to_profile(element)
    assert profile["product_id"] == "SKU_ONLY"
    assert profile["sku"] == "SKU_ONLY"
    assert profile["description"] == ""
    assert profile["currency"] == "USD"
    assert profile["price"] == 0.0
    assert profile["onHand"] == 0


def test_parse_product_xml_to_profile_raises_for_invalid_numeric_value():
    """It raises when numeric fields contain values that cannot be converted."""
    element = etree.fromstring(b"<Product><ProductID>P1</ProductID><Price>abc</Price></Product>")
    with pytest.raises(ValueError):
        mod.parse_product_xml_to_profile(element)


def test_map_xml_product_to_json_catalog_item_builds_active_in_stock_payload(sample_profile):
    """It maps a product profile into the storefront JSON payload for in-stock items."""
    item = mod.map_xml_product_to_json_catalog_item(sample_profile)
    assert item["id"] == "P1"
    assert item["sku"] == "SKU1"
    assert item["title"] == "Widget"
    assert item["price"] == {"amount": 12.35, "currency": "USD"}
    assert item["inventory"] == {"on_hand": 5, "in_stock": True}
    assert item["status"] == "ACTIVE"
    assert item["source"] == "supplier_catalog"


def test_map_xml_product_to_json_catalog_item_uses_sku_when_product_id_missing():
    """It uses SKU as the item id when product_id is blank and marks out-of-stock correctly."""
    item = mod.map_xml_product_to_json_catalog_item({
        "product_id": "",
        "sku": "SKU9",
        "name": "No ID",
        "description": "",
        "category": "",
        "brand": "",
        "price": 1,
        "currency": "USD",
        "onHand": 0,
    })
    assert item["id"] == "SKU9"
    assert item["inventory"]["in_stock"] is False
    assert item["status"] == "OUT_OF_STOCK"


def test_map_xml_product_to_json_catalog_item_raises_when_required_key_missing():
    """It raises KeyError when required profile keys are absent."""
    with pytest.raises(KeyError):
        mod.map_xml_product_to_json_catalog_item({"sku": "SKU1"})


def test_is_in_stock_returns_true_for_positive_onhand():
    """It returns True when onHand is greater than zero."""
    assert mod.is_in_stock({"onHand": 3}) is True


def test_is_in_stock_returns_false_for_zero_or_missing_onhand():
    """It returns False when onHand is zero or not present."""
    assert mod.is_in_stock({"onHand": 0}) is False
    assert mod.is_in_stock({}) is False


def test_is_in_stock_raises_for_non_numeric_onhand():
    """It raises when onHand cannot be converted to an integer."""
    with pytest.raises(ValueError):
        mod.is_in_stock({"onHand": "abc"})


def test_post_catalog_item_to_storefront_api_posts_successfully(sample_profile):
    """It posts a catalog item to the storefront endpoint and returns response metadata."""
    client = DummyHttpxClient([DummyResponse(status_code=201, text='{"ok":true}')])
    item = mod.map_xml_product_to_json_catalog_item(sample_profile)
    with patch.object(mod, "_build_api_headers", return_value={"Authorization": "Bearer t"}), \
         patch.object(mod, "ECOM_API_BASE_URL", "https://api.example.com/"), \
         patch.object(mod, "ECOM_API_STORE_POST_PATH", "/catalog/items"), \
         patch.object(mod.httpx, "Client", return_value=client):
        result = mod.post_catalog_item_to_storefront_api(item)
    assert result == {"status_code": 201, "response_body": '{"ok":true}', "target": "storefront"}
    url, kwargs = client.posts[0]
    assert url == "https://api.example.com/catalog/items"
    assert json.loads(kwargs["content"]) == item


def test_post_catalog_item_to_storefront_api_retries_after_401_for_oauth2(sample_profile):
    """It clears token cache and retries once after a 401 response in OAuth2 mode."""
    client = DummyHttpxClient([
        DummyResponse(status_code=401, text="unauthorized"),
        DummyResponse(status_code=200, text="ok"),
    ])
    item = mod.map_xml_product_to_json_catalog_item(sample_profile)
    mod._oauth_token_cache["access_token"] = "stale"
    with patch.object(mod, "ECOM_API_AUTH_TYPE", "oauth2"), \
         patch.object(mod, "_build_api_headers", side_effect=[{"Authorization": "Bearer old"}, {"Authorization": "Bearer new"}]), \
         patch.object(mod.httpx, "Client", return_value=client):
        result = mod.post_catalog_item_to_storefront_api(item)
    assert result["status_code"] == 200
    assert result["target"] == "storefront"
    assert len(client.posts) == 2
    assert mod._oauth_token_cache == {}


def test_post_catalog_item_to_storefront_api_raises_on_http_error(sample_profile):
    """It propagates HTTP errors when the storefront API response fails."""
    client = DummyHttpxClient([DummyResponse(status_code=500, raise_exc=RuntimeError("server error"))])
    item = mod.map_xml_product_to_json_catalog_item(sample_profile)
    with patch.object(mod, "_build_api_headers", return_value={}), \
         patch.object(mod.httpx, "Client", return_value=client):
        with pytest.raises(RuntimeError, match="server error"):
            mod.post_catalog_item_to_storefront_api(item)


def test_post_out_of_stock_to_archive_index_posts_successfully(sample_profile):
    """It posts an out-of-stock item to the archive endpoint and returns response metadata."""
    client = DummyHttpxClient([DummyResponse(status_code=202, text="archived")])
    item = mod.map_xml_product_to_json_catalog_item({**sample_profile, "onHand": 0})
    with patch.object(mod, "_build_api_headers", return_value={"Authorization": "Bearer t"}), \
         patch.object(mod, "ECOM_API_BASE_URL", "https://api.example.com"), \
         patch.object(mod, "ECOM_API_ARCHIVE_POST_PATH", "catalog/archive"), \
         patch.object(mod.httpx, "Client", return_value=client):
        result = mod.post_out_of_stock_to_archive_index(item)
    assert result == {"status_code": 202, "response_body": "archived", "target": "archive"}
    assert client.posts[0][0] == "https://api.example.com/catalog/archive"


def test_post_out_of_stock_to_archive_index_retries_after_401_for_oauth2(sample_profile):
    """It retries archive posting after clearing OAuth cache on a 401 response."""
    client = DummyHttpxClient([
        DummyResponse(status_code=401, text="unauthorized"),
        DummyResponse(status_code=200, text="ok"),
    ])
    item = mod.map_xml_product_to_json_catalog_item({**sample_profile, "onHand": 0})
    mod._oauth_token_cache["access_token"] = "stale"
    with patch.object(mod, "ECOM_API_AUTH_TYPE", "oauth2"), \
         patch.object(mod, "_build_api_headers", side_effect=[{"Authorization": "Bearer old"}, {"Authorization": "Bearer new"}]), \
         patch.object(mod.httpx, "Client", return_value=client):
        result = mod.post_out_of_stock_to_archive_index(item)
    assert result["status_code"] == 200
    assert result["target"] == "archive"
    assert len(client.posts) == 2
    assert mod._oauth_token_cache == {}


def test_post_out_of_stock_to_archive_index_raises_on_http_error(sample_profile):
    """It propagates HTTP errors when the archive API response fails."""
    client = DummyHttpxClient([DummyResponse(status_code=500, raise_exc=RuntimeError("archive error"))])
    item = mod.map_xml_product_to_json_catalog_item({**sample_profile, "onHand": 0})
    with patch.object(mod, "_build_api_headers", return_value={}), \
         patch.object(mod.httpx, "Client", return_value=client):
        with pytest.raises(RuntimeError, match="archive error"):
            mod.post_out_of_stock_to_archive_index(item)


def test_send_summary_email_uses_plain_smtp_without_auth_or_tls():
    """It sends the summary email over plain SMTP when TLS, SSL, and auth are disabled."""
    smtp = MagicMock()
    with patch.object(mod, "SMTP_USE_SSL", False), \
         patch.object(mod, "SMTP_USE_TLS", False), \
         patch.object(mod, "SMTP_USERNAME", ""), \
         patch.object(mod.smtplib, "SMTP") as smtp_cls:
        smtp_cls.return_value.__enter__.return_value = smtp
        mod.send_summary_email(10, 7, 2, 1)
    smtp.starttls.assert_not_called()
    smtp.login.assert_not_called()
    smtp.send_message.assert_called_once()
    message = smtp.send_message.call_args[0][0]
    assert message["Subject"] == mod.SMTP_SUBJECT
    assert "Items processed: 10" in message.get_content()


def test_send_summary_email_uses_tls_and_login_when_configured():
    """It starts TLS and logs in before sending when SMTP TLS auth is configured."""
    smtp = MagicMock()
    with patch.object(mod, "SMTP_USE_SSL", False), \
         patch.object(mod, "SMTP_USE_TLS", True), \
         patch.object(mod, "SMTP_USERNAME", "user"), \
         patch.object(mod, "SMTP_PASSWORD", "pass"), \
         patch.object(mod.smtplib, "SMTP") as smtp_cls:
        smtp_cls.return_value.__enter__.return_value = smtp
        mod.send_summary_email(1, 1, 0, 0)
    smtp.starttls.assert_called_once()
    smtp.login.assert_called_once_with("user", "pass")
    smtp.send_message.assert_called_once()


def test_send_summary_email_uses_ssl_client_when_configured():
    """It uses SMTP_SSL and logs in when SSL mode is enabled."""
    smtp = MagicMock()
    with patch.object(mod, "SMTP_USE_SSL", True), \
         patch.object(mod, "SMTP_USERNAME", "user"), \
         patch.object(mod, "SMTP_PASSWORD", "pass"), \
         patch.object(mod.smtplib, "SMTP_SSL") as smtp_ssl_cls:
        smtp_ssl_cls.return_value.__enter__.return_value = smtp
        mod.send_summary_email(2, 1, 1, 0)
    smtp.login.assert_called_once_with("user", "pass")
    smtp.send_message.assert_called_once()


def test_send_summary_email_raises_when_smtp_send_fails():
    """It propagates SMTP exceptions encountered while sending the summary email."""
    smtp = MagicMock()
    smtp.send_message.side_effect = RuntimeError("smtp failure")
    with patch.object(mod, "SMTP_USE_SSL", False), patch.object(mod.smtplib, "SMTP") as smtp_cls:
        smtp_cls.return_value.__enter__.return_value = smtp
        with pytest.raises(RuntimeError, match="smtp failure"):
            mod.send_summary_email(1, 0, 0, 1)


def test_flow_processes_in_stock_and_out_of_stock_items_and_sends_summary():
    """It processes mixed inventory products, routes them correctly, and emails a final summary."""
    product_elements = [object(), object()]
    profiles = [
        {"product_id": "P1", "sku": "SKU1", "onHand": 3},
        {"product_id": "P2", "sku": "SKU2", "onHand": 0},
    ]
    items = [{"id": "P1"}, {"id": "P2"}]
    with patch.object(mod, "fetch_catalog_xml_from_sftp", return_value=b"<Catalog/>") as fetch_mock, \
         patch.object(mod, "split_products_from_catalog_xml", return_value=product_elements) as split_mock, \
         patch.object(mod, "parse_product_xml_to_profile", side_effect=profiles) as parse_mock, \
         patch.object(mod, "map_xml_product_to_json_catalog_item", side_effect=items) as map_mock, \
         patch.object(mod, "is_in_stock", side_effect=[True, False]) as stock_mock, \
         patch.object(mod, "post_catalog_item_to_storefront_api") as post_store_mock, \
         patch.object(mod, "post_out_of_stock_to_archive_index") as post_archive_mock, \
         patch.object(mod, "send_summary_email") as email_mock:
        mod.XmlToJson_PartnerCatalogSync()
    fetch_mock.assert_called_once()
    split_mock.assert_called_once_with(b"<Catalog/>")
    assert parse_mock.call_count == 2
    assert map_mock.call_count == 2
    assert stock_mock.call_count == 2
    post_store_mock.assert_called_once_with({"id": "P1"})
    post_archive_mock.assert_called_once_with({"id": "P2"})
    email_mock.assert_called_once_with(2, 1, 1, 0)


def test_flow_raises_and_does_not_send_summary_when_product_processing_fails():
    """It increments failure count internally, raises the error, and skips summary email on product failure."""
    product_element = object()
    with patch.object(mod, "fetch_catalog_xml_from_sftp", return_value=b"<Catalog/>") as fetch_mock, \
         patch.object(mod, "split_products_from_catalog_xml", return_value=[product_element]), \
         patch.object(mod, "parse_product_xml_to_profile", side_effect=RuntimeError("bad product")), \
         patch.object(mod, "send_summary_email") as email_mock:
        with pytest.raises(RuntimeError, match="bad product"):
            mod.XmlToJson_PartnerCatalogSync()
    fetch_mock.assert_called_once()
    email_mock.assert_not_called()


def test_flow_raises_when_initial_fetch_fails_and_skips_summary():
    """It propagates initial fetch failures and does not attempt to send a summary email."""
    with patch.object(mod, "fetch_catalog_xml_from_sftp", side_effect=ConnectionError("sftp down")), \
         patch.object(mod, "send_summary_email") as email_mock:
        with pytest.raises(ConnectionError, match="sftp down"):
            mod.XmlToJson_PartnerCatalogSync()
    email_mock.assert_not_called()
