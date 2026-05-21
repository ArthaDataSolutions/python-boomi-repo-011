import importlib
import json
import sys
from unittest.mock import MagicMock, patch

import pytest


MODULE_NAME = "JsonToXml_OrderIntake"


@pytest.fixture
def module():
    """Import and return the target module under test."""
    if MODULE_NAME in sys.modules:
        return importlib.reload(sys.modules[MODULE_NAME])
    return importlib.import_module(MODULE_NAME)


@pytest.fixture(autouse=True)
def clear_oauth_cache(module):
    """Clear OAuth token cache before and after each test for isolation."""
    module._oauth_token_cache.clear()
    yield
    module._oauth_token_cache.clear()


def test_get_oauth_token_returns_cached_token_without_http_call(module):
    """Should return cached OAuth token and avoid making an HTTP request."""
    module._oauth_token_cache["access_token"] = "cached-token"

    with patch.object(module.httpx, "Client") as mock_client:
        token = module._get_oauth_token()

    assert token == "cached-token"
    mock_client.assert_not_called()


def test_get_oauth_token_raises_when_configuration_incomplete(module):
    """Should raise ValueError when OAuth configuration is missing required fields."""
    with patch.object(module, "ERP_OAUTH_TOKEN_URL", ""), \
         patch.object(module, "ERP_OAUTH_CLIENT_ID", "client"), \
         patch.object(module, "ERP_OAUTH_CLIENT_SECRET", "secret"):
        with pytest.raises(ValueError, match="OAuth configuration is incomplete"):
            module._get_oauth_token()


def test_get_oauth_token_requests_and_caches_token(module):
    """Should request a new OAuth token, return it, and cache it."""
    response = MagicMock()
    response.json.return_value = {"access_token": "fresh-token"}
    response.raise_for_status.return_value = None

    client = MagicMock()
    client.post.return_value = response
    client_cm = MagicMock()
    client_cm.__enter__.return_value = client
    client_cm.__exit__.return_value = None

    with patch.object(module, "ERP_OAUTH_TOKEN_URL", "https://auth.example/token"), \
         patch.object(module, "ERP_OAUTH_CLIENT_ID", "client-id"), \
         patch.object(module, "ERP_OAUTH_CLIENT_SECRET", "client-secret"), \
         patch.object(module, "ERP_OAUTH_SCOPE", "scope-a"), \
         patch.object(module.httpx, "Client", return_value=client_cm):
        token = module._get_oauth_token()

    assert token == "fresh-token"
    assert module._oauth_token_cache["access_token"] == "fresh-token"
    client.post.assert_called_once_with(
        "https://auth.example/token",
        data={
            "grant_type": "client_credentials",
            "client_id": "client-id",
            "client_secret": "client-secret",
            "scope": "scope-a",
        },
    )


def test_get_oauth_token_logs_and_reraises_http_error(module):
    """Should log and re-raise exceptions encountered during OAuth token retrieval."""
    client = MagicMock()
    client.post.side_effect = RuntimeError("token endpoint down")
    client_cm = MagicMock()
    client_cm.__enter__.return_value = client
    client_cm.__exit__.return_value = None

    with patch.object(module, "ERP_OAUTH_TOKEN_URL", "https://auth.example/token"), \
         patch.object(module, "ERP_OAUTH_CLIENT_ID", "client-id"), \
         patch.object(module, "ERP_OAUTH_CLIENT_SECRET", "client-secret"), \
         patch.object(module.httpx, "Client", return_value=client_cm), \
         patch.object(module.logger, "error") as mock_log_error:
        with pytest.raises(RuntimeError, match="token endpoint down"):
            module._get_oauth_token()

    mock_log_error.assert_called()


def test_build_auth_headers_returns_bearer_header_for_oauth(module):
    """Should build Authorization header when auth type is OAuth."""
    with patch.object(module, "ERP_AUTH_TYPE", "oauth"), \
         patch.object(module, "_get_oauth_token", return_value="abc123"):
        headers = module._build_auth_headers()

    assert headers == {"Authorization": "Bearer abc123"}


def test_build_auth_headers_returns_empty_for_basic_auth(module):
    """Should return empty headers when auth type is not OAuth."""
    with patch.object(module, "ERP_AUTH_TYPE", "basic"):
        headers = module._build_auth_headers()

    assert headers == {}


def test_send_failure_email_returns_without_smtp_when_no_recipients(module):
    """Should do nothing when alert recipients configuration is empty."""
    with patch.object(module, "ALERT_RECIPIENTS", " ,  "), \
         patch.object(module.smtplib, "SMTP") as mock_smtp:
        module._send_failure_email("corr-1", 500, "failure")

    mock_smtp.assert_not_called()


def test_send_failure_email_sends_message_with_tls_and_login(module):
    """Should send an email using TLS and SMTP login when configured."""
    smtp = MagicMock()
    smtp_cm = MagicMock()
    smtp_cm.__enter__.return_value = smtp
    smtp_cm.__exit__.return_value = None

    with patch.object(module, "ALERT_RECIPIENTS", "ops@example.com, admin@example.com"), \
         patch.object(module, "ALERT_SENDER", "sender@example.com"), \
         patch.object(module, "SMTP_HOST", "smtp.example.com"), \
         patch.object(module, "SMTP_PORT", 587), \
         patch.object(module, "SMTP_USE_TLS", True), \
         patch.object(module, "SMTP_USERNAME", "smtp-user"), \
         patch.object(module, "SMTP_PASSWORD", "smtp-pass"), \
         patch.object(module.smtplib, "SMTP", return_value=smtp_cm):
        module._send_failure_email("corr-123", 400, "bad request")

    smtp.starttls.assert_called_once()
    smtp.login.assert_called_once_with("smtp-user", "smtp-pass")
    smtp.send_message.assert_called_once()
    sent_message = smtp.send_message.call_args[0][0]
    assert sent_message["Subject"] == "ERP rejected order corr-123"
    assert sent_message["From"] == "sender@example.com"
    assert sent_message["To"] == "ops@example.com, admin@example.com"
    assert "status=400" in sent_message.get_content()
    assert "bad request" in sent_message.get_content()


def test_send_failure_email_logs_and_reraises_smtp_error(module):
    """Should log and re-raise when SMTP send fails."""
    smtp_cm = MagicMock()
    smtp_cm.__enter__.side_effect = RuntimeError("smtp unavailable")

    with patch.object(module, "ALERT_RECIPIENTS", "ops@example.com"), \
         patch.object(module.smtplib, "SMTP", return_value=smtp_cm), \
         patch.object(module.logger, "error") as mock_log_error:
        with pytest.raises(RuntimeError, match="smtp unavailable"):
            module._send_failure_email("corr-1", 500, "error")

    mock_log_error.assert_called()


def test_parse_inbound_json_returns_dict_for_valid_json(module):
    """Should parse valid inbound JSON into a Python dictionary."""
    payload = '{"orderId": "123", "items": []}'

    result = module._parse_inbound_json(payload)

    assert result == {"orderId": "123", "items": []}


def test_parse_inbound_json_logs_and_reraises_invalid_json(module):
    """Should log and re-raise when inbound JSON is invalid."""
    with patch.object(module.logger, "error") as mock_log_error:
        with pytest.raises(Exception):
            module._parse_inbound_json("{invalid json")

    mock_log_error.assert_called()


def test_safe_text_returns_empty_string_for_none(module):
    """Should convert None values to an empty string."""
    assert module._safe_text(None) == ""


def test_safe_text_converts_non_string_values_to_string(module):
    """Should convert arbitrary values to their string representation."""
    assert module._safe_text(123.45) == "123.45"


def test_map_json_order_to_cxml_builds_expected_xml_for_full_order(module):
    """Should map a complete JSON order into cXML with expected fields and items."""
    order = {
        "orderId": "ORD-100",
        "orderDate": "2026-01-01T00:00:00Z",
        "timestamp": "2026-01-01T00:00:00Z",
        "currency": "USD",
        "total": 150.5,
        "items": [
            {
                "sku": "SKU-1",
                "description": "Item One",
                "quantity": 2,
                "unitPrice": 50.25,
                "uom": "EA",
            },
            {
                "itemId": "ITEM-2",
                "description": "Item Two",
                "quantity": 1,
                "price": 50.0,
                "currency": "EUR",
                "uom": "BX",
            },
        ],
    }

    xml_output = module._map_json_order_to_cxml(order, "corr-xml-1")

    assert "<?xml version='1.0' encoding='utf-8'?>" in xml_output
    assert 'payloadID="corr-xml-1"' in xml_output
    assert 'timestamp="2026-01-01T00:00:00Z"' in xml_output
    assert 'orderID="ORD-100"' in xml_output
    assert 'orderDate="2026-01-01T00:00:00Z"' in xml_output
    assert '<Money currency="USD">150.5</Money>' in xml_output
    assert 'quantity="2"' in xml_output
    assert 'lineNumber="1"' in xml_output
    assert '<SupplierPartID>SKU-1</SupplierPartID>' in xml_output
    assert '<Description xml:lang="en">Item One</Description>' in xml_output
    assert '<Money currency="EUR">50.0</Money>' in xml_output
    assert '<UnitOfMeasure>BX</UnitOfMeasure>' in xml_output


def test_map_json_order_to_cxml_handles_missing_optional_fields_and_defaults(module):
    """Should apply defaults when optional order and item fields are missing."""
    order = {
        "id": "ALT-1",
        "items": [{}],
    }

    xml_output = module._map_json_order_to_cxml(order, "corr-defaults")

    assert 'orderID="ALT-1"' in xml_output
    assert 'orderDate=""' in xml_output
    assert 'quantity="1"' in xml_output
    assert '<SupplierPartID></SupplierPartID>' in xml_output or '<SupplierPartID/>' in xml_output
    assert '<Money currency="USD"></Money>' in xml_output or '<Money currency="USD"/>' in xml_output
    assert '<UnitOfMeasure>EA</UnitOfMeasure>' in xml_output


def test_map_json_order_to_cxml_logs_and_reraises_on_invalid_items_type(module):
    """Should log and re-raise when items is not iterable as expected."""
    order = {"orderId": "ORD-1", "items": None}

    with patch.object(module.logger, "error") as mock_log_error:
        with pytest.raises(Exception):
            module._map_json_order_to_cxml(order, "corr-bad")

    mock_log_error.assert_called()


def test_post_cxml_to_erp_uses_basic_auth_when_configured(module):
    """Should POST cXML to ERP using basic auth credentials when configured."""
    response = MagicMock()
    response.status_code = 200
    response.text = "OK"

    client = MagicMock()
    client.post.return_value = response
    client_cm = MagicMock()
    client_cm.__enter__.return_value = client
    client_cm.__exit__.return_value = None

    with patch.object(module, "ERP_BASE_URL", "http://erp.example.com"), \
         patch.object(module, "ERP_ORDER_PATH", "/orders"), \
         patch.object(module, "ERP_AUTH_TYPE", "basic"), \
         patch.object(module, "ERP_USERNAME", "user1"), \
         patch.object(module, "ERP_PASSWORD", "pass1"), \
         patch.object(module, "_build_auth_headers", return_value={}), \
         patch.object(module.httpx, "Client", return_value=client_cm):
        result = module._post_cxml_to_erp("<xml/>")

    assert result is response
    client.post.assert_called_once_with(
        "http://erp.example.com/orders",
        content=b"<xml/>",
        headers={
            "Content-Type": "application/xml",
            "Accept": "application/xml, application/json, text/plain",
        },
        auth=("user1", "pass1"),
    )


def test_post_cxml_to_erp_uses_oauth_headers_without_basic_auth(module):
    """Should POST cXML with OAuth headers and no basic auth tuple."""
    response = MagicMock()
    response.status_code = 201
    response.text = "created"

    client = MagicMock()
    client.post.return_value = response
    client_cm = MagicMock()
    client_cm.__enter__.return_value = client
    client_cm.__exit__.return_value = None

    with patch.object(module, "ERP_BASE_URL", "http://erp.example.com/"), \
         patch.object(module, "ERP_ORDER_PATH", "orders"), \
         patch.object(module, "ERP_AUTH_TYPE", "oauth"), \
         patch.object(module, "_build_auth_headers", return_value={"Authorization": "Bearer token"}), \
         patch.object(module.httpx, "Client", return_value=client_cm):
        result = module._post_cxml_to_erp("<xml/>")

    assert result is response
    client.post.assert_called_once_with(
        "http://erp.example.com/orders",
        content=b"<xml/>",
        headers={
            "Content-Type": "application/xml",
            "Accept": "application/xml, application/json, text/plain",
            "Authorization": "Bearer token",
        },
    )


def test_post_cxml_to_erp_retries_once_on_oauth_401_and_clears_cache(module):
    """Should clear cached token and retry once when ERP returns 401 for OAuth auth."""
    first_response = MagicMock()
    first_response.status_code = 401
    first_response.text = "unauthorized"
    second_response = MagicMock()
    second_response.status_code = 200
    second_response.text = "ok"

    client = MagicMock()
    client.post.side_effect = [first_response, second_response]
    client_cm = MagicMock()
    client_cm.__enter__.return_value = client
    client_cm.__exit__.return_value = None

    module._oauth_token_cache["access_token"] = "stale-token"

    with patch.object(module, "ERP_BASE_URL", "http://erp.example.com"), \
         patch.object(module, "ERP_ORDER_PATH", "/orders"), \
         patch.object(module, "ERP_AUTH_TYPE", "oauth"), \
         patch.object(module, "_build_auth_headers", side_effect=[{"Authorization": "Bearer stale"}, {"Authorization": "Bearer fresh"}]), \
         patch.object(module.httpx, "Client", return_value=client_cm):
        result = module._post_cxml_to_erp("<xml/>")

    assert result is second_response
    assert module._oauth_token_cache == {}
    assert client.post.call_count == 2
    first_call = client.post.call_args_list[0]
    second_call = client.post.call_args_list[1]
    assert first_call.kwargs["headers"]["Authorization"] == "Bearer stale"
    assert second_call.kwargs["headers"]["Authorization"] == "Bearer fresh"


def test_post_cxml_to_erp_logs_and_reraises_client_exception(module):
    """Should log and re-raise exceptions raised by the HTTP client."""
    client = MagicMock()
    client.post.side_effect = RuntimeError("network failure")
    client_cm = MagicMock()
    client_cm.__enter__.return_value = client
    client_cm.__exit__.return_value = None

    with patch.object(module, "_build_auth_headers", return_value={}), \
         patch.object(module.httpx, "Client", return_value=client_cm), \
         patch.object(module.logger, "error") as mock_log_error:
        with pytest.raises(RuntimeError, match="network failure"):
            module._post_cxml_to_erp("<xml/>")

    mock_log_error.assert_called()


def test_build_ack_returns_expected_acceptance_payload(module):
    """Should build an accepted ACK payload with the correct message."""
    ack = module._build_ack("corr-1", 200, True, "ERP OK")

    assert ack == {
        "correlationId": "corr-1",
        "statusCode": 200,
        "accepted": True,
        "message": "Order accepted by ERP",
        "erpResponse": "ERP OK",
    }


def test_build_ack_returns_expected_rejection_payload(module):
    """Should build a rejected ACK payload with the correct message."""
    ack = module._build_ack("corr-2", 500, False, "ERP ERROR")

    assert ack == {
        "correlationId": "corr-2",
        "statusCode": 500,
        "accepted": False,
        "message": "Order rejected by ERP",
        "erpResponse": "ERP ERROR",
    }


def test_json_to_xml_order_intake_happy_path_with_explicit_input(module):
    """Should process a valid inbound order and return an accepted ACK on ERP success."""
    inbound_json = json.dumps({"orderId": "ORD-1", "items": []})
    response = MagicMock()
    response.status_code = 200
    response.text = "accepted"

    with patch.object(module.uuid, "uuid4", return_value="uuid-123"), \
         patch.object(module, "_parse_inbound_json", return_value={"orderId": "ORD-1", "items": []}) as mock_parse, \
         patch.object(module, "_map_json_order_to_cxml", return_value="<cxml/>") as mock_map, \
         patch.object(module, "_post_cxml_to_erp", return_value=response) as mock_post, \
         patch.object(module, "_build_ack", return_value={"accepted": True}) as mock_ack, \
         patch.object(module, "_send_failure_email") as mock_email:
        result = module.JsonToXml_OrderIntake(inbound_json)

    assert result == {"accepted": True}
    mock_parse.assert_called_once_with(inbound_json)
    mock_map.assert_called_once_with({"orderId": "ORD-1", "items": []}, "uuid-123")
    mock_post.assert_called_once_with("<cxml/>")
    mock_ack.assert_called_once_with("uuid-123", 200, True, "accepted")
    mock_email.assert_not_called()


def test_json_to_xml_order_intake_uses_default_env_payload_when_input_none(module):
    """Should read default inbound JSON from environment when no input is provided."""
    response = MagicMock()
    response.status_code = 202
    response.text = "queued"
    env_payload = '{"orderId": "ENV-1", "items": []}'

    with patch.object(module.os, "environ", {"INBOUND_JSON": env_payload}), \
         patch.object(module.uuid, "uuid4", return_value="uuid-env"), \
         patch.object(module, "_parse_inbound_json", return_value={"orderId": "ENV-1", "items": []}) as mock_parse, \
         patch.object(module, "_map_json_order_to_cxml", return_value="<cxml/>") as mock_map, \
         patch.object(module, "_post_cxml_to_erp", return_value=response), \
         patch.object(module, "_build_ack", return_value={"accepted": True}):
        result = module.JsonToXml_OrderIntake(None)

    assert result == {"accepted": True}
    mock_parse.assert_called_once_with(env_payload)
    mock_map.assert_called_once_with({"orderId": "ENV-1", "items": []}, "uuid-env")


def test_json_to_xml_order_intake_sends_failure_email_and_returns_rejected_ack(module):
    """Should send failure email and return rejected ACK when ERP responds with non-2xx status."""
    response = MagicMock()
    response.status_code = 500
    response.text = "erp failure"

    with patch.object(module.uuid, "uuid4", return_value="uuid-fail"), \
         patch.object(module, "_parse_inbound_json", return_value={"orderId": "ORD-2", "items": []}), \
         patch.object(module, "_map_json_order_to_cxml", return_value="<cxml/>") as mock_map, \
         patch.object(module, "_post_cxml_to_erp", return_value=response), \
         patch.object(module, "_send_failure_email") as mock_email, \
         patch.object(module, "_build_ack", return_value={"accepted": False}) as mock_ack:
        result = module.JsonToXml_OrderIntake('{"orderId": "ORD-2", "items": []}')

    assert result == {"accepted": False}
    mock_map.assert_called_once()
    mock_email.assert_called_once_with("uuid-fail", 500, "erp failure")
    mock_ack.assert_called_once_with("uuid-fail", 500, False, "erp failure")


def test_json_to_xml_order_intake_logs_and_reraises_when_parse_fails(module):
    """Should log and re-raise when parsing inbound JSON fails during flow execution."""
    with patch.object(module, "_parse_inbound_json", side_effect=ValueError("bad json")), \
         patch.object(module.logger, "error") as mock_log_error:
        with pytest.raises(ValueError, match="bad json"):
            module.JsonToXml_OrderIntake("not-json")

    mock_log_error.assert_called()


def test_json_to_xml_order_intake_reraises_when_failure_email_sending_fails(module):
    """Should propagate exception when ERP rejection email sending fails."""
    response = MagicMock()
    response.status_code = 400
    response.text = "bad request"

    with patch.object(module.uuid, "uuid4", return_value="uuid-email-error"), \
         patch.object(module, "_parse_inbound_json", return_value={"orderId": "ORD-3", "items": []}), \
         patch.object(module, "_map_json_order_to_cxml", return_value="<cxml/>") as mock_map, \
         patch.object(module, "_post_cxml_to_erp", return_value=response), \
         patch.object(module, "_send_failure_email", side_effect=RuntimeError("smtp failed")), \
         patch.object(module.logger, "error") as mock_log_error:
        with pytest.raises(RuntimeError, match="smtp failed"):
            module.JsonToXml_OrderIntake('{"orderId": "ORD-3", "items": []}')

    mock_map.assert_called_once()
    mock_log_error.assert_called()
