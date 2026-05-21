import importlib
import json
import sys
from unittest.mock import MagicMock, mock_open, patch

import pytest


MODULE_NAME = "sample_http_to_flatfile_integration"


def _load_module():
    if MODULE_NAME in sys.modules:
        return importlib.reload(sys.modules[MODULE_NAME])
    return importlib.import_module(MODULE_NAME)


@pytest.fixture
def module():
    """Load and return the target module with a clean OAuth cache for each test."""
    mod = _load_module()
    mod._oauth_token_cache.clear()
    return mod


def test_get_oauth_token_returns_cached_token_without_http_call(module):
    """_get_oauth_token should return the cached token and skip the HTTP request."""
    module._oauth_token_cache["access_token"] = "cached-token"
    with patch.object(module.httpx, "post") as mock_post:
        result = module._get_oauth_token()
    assert result == "cached-token"
    mock_post.assert_not_called()


def test_get_oauth_token_raises_when_configuration_incomplete(module):
    """_get_oauth_token should raise ValueError when OAuth settings are missing."""
    with patch.object(module, "HTTP_OAUTH_TOKEN_URL", ""), \
         patch.object(module, "HTTP_OAUTH_CLIENT_ID", ""), \
         patch.object(module, "HTTP_OAUTH_CLIENT_SECRET", ""):
        with pytest.raises(ValueError, match="OAuth configuration is incomplete"):
            module._get_oauth_token()


def test_get_oauth_token_fetches_and_caches_token_successfully(module):
    """_get_oauth_token should request, return, and cache access and refresh tokens."""
    response = MagicMock()
    response.raise_for_status.return_value = None
    response.json.return_value = {"access_token": "new-token", "refresh_token": "refresh-1"}

    with patch.object(module, "HTTP_OAUTH_TOKEN_URL", "https://token.example.com"), \
         patch.object(module, "HTTP_OAUTH_CLIENT_ID", "client-id"), \
         patch.object(module, "HTTP_OAUTH_CLIENT_SECRET", "client-secret"), \
         patch.object(module, "HTTP_OAUTH_SCOPE", "orders.read"), \
         patch.object(module.httpx, "post", return_value=response) as mock_post:
        result = module._get_oauth_token()

    assert result == "new-token"
    assert module._oauth_token_cache["access_token"] == "new-token"
    assert module._oauth_token_cache["refresh_token"] == "refresh-1"
    mock_post.assert_called_once()
    _, kwargs = mock_post.call_args
    assert kwargs["data"]["scope"] == "orders.read"


def test_get_oauth_token_raises_when_response_missing_access_token(module):
    """_get_oauth_token should raise ValueError when the token payload lacks access_token."""
    response = MagicMock()
    response.raise_for_status.return_value = None
    response.json.return_value = {"refresh_token": "refresh-only"}

    with patch.object(module, "HTTP_OAUTH_TOKEN_URL", "https://token.example.com"), \
         patch.object(module, "HTTP_OAUTH_CLIENT_ID", "client-id"), \
         patch.object(module, "HTTP_OAUTH_CLIENT_SECRET", "client-secret"), \
         patch.object(module.httpx, "post", return_value=response):
        with pytest.raises(ValueError, match="did not contain access_token"):
            module._get_oauth_token()


def test_refresh_oauth_token_without_refresh_token_falls_back_to_get_token(module):
    """_refresh_oauth_token should call _get_oauth_token when no refresh token is cached."""
    with patch.object(module, "_get_oauth_token", return_value="fallback-token") as mock_get:
        result = module._refresh_oauth_token()
    assert result == "fallback-token"
    mock_get.assert_called_once_with()


def test_refresh_oauth_token_uses_refresh_token_and_updates_cache(module):
    """_refresh_oauth_token should refresh the token and preserve/update cache values."""
    module._oauth_token_cache["refresh_token"] = "old-refresh"
    response = MagicMock()
    response.raise_for_status.return_value = None
    response.json.return_value = {"access_token": "refreshed-token", "refresh_token": "new-refresh"}

    with patch.object(module, "HTTP_OAUTH_TOKEN_URL", "https://token.example.com"), \
         patch.object(module, "HTTP_OAUTH_CLIENT_ID", "client-id"), \
         patch.object(module, "HTTP_OAUTH_CLIENT_SECRET", "client-secret"), \
         patch.object(module.httpx, "post", return_value=response) as mock_post:
        result = module._refresh_oauth_token()

    assert result == "refreshed-token"
    assert module._oauth_token_cache["access_token"] == "refreshed-token"
    assert module._oauth_token_cache["refresh_token"] == "new-refresh"
    _, kwargs = mock_post.call_args
    assert kwargs["data"]["grant_type"] == "refresh_token"
    assert kwargs["data"]["refresh_token"] == "old-refresh"


def test_build_http_headers_uses_oauth_authorization_when_auth_type_is_oauth(module):
    """_build_http_headers should include an OAuth bearer token when auth type is oauth."""
    with patch.object(module, "HTTP_AUTH_TYPE", "oauth"), \
         patch.object(module, "_get_oauth_token", return_value="oauth-token"):
        headers = module._build_http_headers()
    assert headers["Authorization"] == "Bearer oauth-token"
    assert headers["Accept"] == "application/json"


def test_build_http_headers_uses_static_bearer_token_when_present(module):
    """_build_http_headers should include a configured bearer token when OAuth is not used."""
    with patch.object(module, "HTTP_AUTH_TYPE", ""), \
         patch.object(module, "HTTP_BEARER_TOKEN", "static-token"):
        headers = module._build_http_headers()
    assert headers["Authorization"] == "Bearer static-token"


def test_build_http_headers_without_auth_returns_default_headers_only(module):
    """_build_http_headers should return only default headers when no auth is configured."""
    with patch.object(module, "HTTP_AUTH_TYPE", ""), \
         patch.object(module, "HTTP_BEARER_TOKEN", ""):
        headers = module._build_http_headers()
    assert headers == {"Accept": "application/json", "Content-Type": "application/json"}


def test_start_process_logs_start_and_completion(module):
    """start_process should log both start and completion messages."""
    with patch.object(module, "logger") as mock_logger:
        module.start_process()
    assert mock_logger.info.call_count == 2


def test_get_orders_http_returns_list_payload(module):
    """get_orders_http should return a list when the HTTP response body is a JSON array."""
    response = MagicMock()
    response.status_code = 200
    response.text = json.dumps([{"id": 1}, {"id": 2}])
    response.raise_for_status.return_value = None

    client = MagicMock()
    client.get.return_value = response
    client.__enter__.return_value = client
    client.__exit__.return_value = None

    with patch.object(module, "_build_http_headers", return_value={"Accept": "application/json"}), \
         patch.object(module.httpx, "Client", return_value=client):
        result = module.get_orders_http()

    assert result == [{"id": 1}, {"id": 2}]


def test_get_orders_http_extracts_orders_key_from_dict_payload(module):
    """get_orders_http should extract the orders list from a dictionary payload."""
    response = MagicMock(status_code=200)
    response.text = json.dumps({"orders": [{"id": 10}]})
    response.raise_for_status.return_value = None

    client = MagicMock()
    client.get.return_value = response
    client.__enter__.return_value = client
    client.__exit__.return_value = None

    with patch.object(module, "_build_http_headers", return_value={}), \
         patch.object(module.httpx, "Client", return_value=client):
        result = module.get_orders_http()

    assert result == [{"id": 10}]


def test_get_orders_http_extracts_data_key_from_dict_payload(module):
    """get_orders_http should extract the data list from a dictionary payload."""
    response = MagicMock(status_code=200)
    response.text = json.dumps({"data": [{"id": 20}]})
    response.raise_for_status.return_value = None

    client = MagicMock()
    client.get.return_value = response
    client.__enter__.return_value = client
    client.__exit__.return_value = None

    with patch.object(module, "_build_http_headers", return_value={}), \
         patch.object(module.httpx, "Client", return_value=client):
        result = module.get_orders_http()

    assert result == [{"id": 20}]


def test_get_orders_http_wraps_single_dict_payload_in_list(module):
    """get_orders_http should wrap a single JSON object payload in a list."""
    response = MagicMock(status_code=200)
    response.text = json.dumps({"id": 30, "status": "complete"})
    response.raise_for_status.return_value = None

    client = MagicMock()
    client.get.return_value = response
    client.__enter__.return_value = client
    client.__exit__.return_value = None

    with patch.object(module, "_build_http_headers", return_value={}), \
         patch.object(module.httpx, "Client", return_value=client):
        result = module.get_orders_http()

    assert result == [{"id": 30, "status": "complete"}]


def test_get_orders_http_refreshes_oauth_token_after_401_and_retries(module):
    """get_orders_http should refresh the OAuth token and retry after a 401 response."""
    first_response = MagicMock(status_code=401)
    first_response.raise_for_status.return_value = None
    first_response.text = ""
    second_response = MagicMock(status_code=200)
    second_response.raise_for_status.return_value = None
    second_response.text = json.dumps([{"id": 99}])

    client = MagicMock()
    client.get.side_effect = [first_response, second_response]
    client.__enter__.return_value = client
    client.__exit__.return_value = None

    headers = {"Authorization": "Bearer old-token"}
    with patch.object(module, "HTTP_AUTH_TYPE", "oauth"), \
         patch.object(module, "_build_http_headers", return_value=headers), \
         patch.object(module, "_refresh_oauth_token", return_value="new-token") as mock_refresh, \
         patch.object(module.httpx, "Client", return_value=client):
        result = module.get_orders_http()

    assert result == [{"id": 99}]
    assert client.get.call_count == 2
    assert headers["Authorization"] == "Bearer new-token"
    mock_refresh.assert_called_once_with()


def test_get_orders_http_raises_for_unsupported_json_structure(module):
    """get_orders_http should raise ValueError when the JSON payload is not a list or dict."""
    response = MagicMock(status_code=200)
    response.text = json.dumps("unexpected-string")
    response.raise_for_status.return_value = None

    client = MagicMock()
    client.get.return_value = response
    client.__enter__.return_value = client
    client.__exit__.return_value = None

    with patch.object(module, "_build_http_headers", return_value={}), \
         patch.object(module.httpx, "Client", return_value=client):
        with pytest.raises(ValueError, match="Unsupported JSON structure"):
            module.get_orders_http()


def test_get_orders_http_propagates_http_error(module):
    """get_orders_http should re-raise exceptions from the HTTP client."""
    response = MagicMock(status_code=500)
    response.raise_for_status.side_effect = Exception("http failure")
    response.text = "{}"

    client = MagicMock()
    client.get.return_value = response
    client.__enter__.return_value = client
    client.__exit__.return_value = None

    with patch.object(module, "_build_http_headers", return_value={}), \
         patch.object(module.httpx, "Client", return_value=client):
        with pytest.raises(Exception, match="http failure"):
            module.get_orders_http()


def test_map_orders_to_csv_maps_flat_and_nested_fields_correctly(module):
    """map_orders_to_csv should flatten order fields and derive customer_name from nested customer data."""
    orders = [
        {
            "id": "1001",
            "customer_id": "C1",
            "customer": {"first_name": "Jane", "last_name": "Doe"},
            "status": " complete ",
            "created_at": "2024-01-01",
            "amount": 25.5,
            "currency": "USD",
        },
        {
            "order_id": "1002",
            "customer_id": "C2",
            "customer_name": "John Smith",
            "status": "pending",
            "order_date": "2024-01-02",
            "total_amount": 50,
            "currency": "EUR",
        },
    ]

    result = module.map_orders_to_csv(orders)

    assert result == [
        {
            "order_id": "1001",
            "customer_id": "C1",
            "customer_name": "Jane Doe",
            "status": "complete",
            "order_date": "2024-01-01",
            "total_amount": 25.5,
            "currency": "USD",
        },
        {
            "order_id": "1002",
            "customer_id": "C2",
            "customer_name": "John Smith",
            "status": "pending",
            "order_date": "2024-01-02",
            "total_amount": 50,
            "currency": "EUR",
        },
    ]


def test_map_orders_to_csv_returns_empty_list_for_no_orders(module):
    """map_orders_to_csv should return an empty list when given no orders."""
    assert module.map_orders_to_csv([]) == []


def test_map_orders_to_csv_raises_when_order_object_is_invalid(module):
    """map_orders_to_csv should raise when an order item does not support dict access."""
    with pytest.raises(Exception):
        module.map_orders_to_csv([None])


def test_check_order_status_splits_complete_and_pending_orders(module):
    """check_order_status should separate completed statuses from all other statuses."""
    rows = [
        {"order_id": "1", "status": "complete"},
        {"order_id": "2", "status": "Completed"},
        {"order_id": "3", "status": "pending"},
        {"order_id": "4", "status": ""},
    ]

    complete, pending = module.check_order_status(rows)

    assert [row["order_id"] for row in complete] == ["1", "2"]
    assert [row["order_id"] for row in pending] == ["3", "4"]


def test_check_order_status_returns_empty_lists_for_empty_input(module):
    """check_order_status should return two empty lists when no rows are provided."""
    complete, pending = module.check_order_status([])
    assert complete == []
    assert pending == []


def test_check_order_status_raises_when_row_is_invalid(module):
    """check_order_status should raise when a row does not support dict-style access."""
    with pytest.raises(Exception):
        module.check_order_status([None])


def test_write_csv_file_creates_directory_and_writes_header_and_rows(module):
    """_write_csv_file should create the output directory and write CSV content."""
    rows = [{"order_id": "1", "customer_id": "C1", "customer_name": "Jane", "status": "complete", "order_date": "2024-01-01", "total_amount": 10, "currency": "USD"}]
    mocked_file = mock_open()

    with patch.object(module.os, "makedirs") as mock_makedirs, \
         patch("builtins.open", mocked_file):
        module._write_csv_file("out/orders.csv", rows)

    mock_makedirs.assert_called_once_with("out", exist_ok=True)
    mocked_file.assert_called_once_with("out/orders.csv", "w", newline="", encoding="utf-8")
    handle = mocked_file()
    written = "".join(call.args[0] for call in handle.write.call_args_list)
    assert "order_id,customer_id,customer_name,status,order_date,total_amount,currency" in written
    assert "1,C1,Jane,complete,2024-01-01,10,USD" in written


def test_write_csv_file_skips_directory_creation_for_filename_only_path(module):
    """_write_csv_file should not create directories when the path has no directory component."""
    mocked_file = mock_open()
    with patch.object(module.os, "makedirs") as mock_makedirs, \
         patch("builtins.open", mocked_file):
        module._write_csv_file("orders.csv", [])
    mock_makedirs.assert_not_called()


def test_write_complete_orders_calls_write_csv_with_complete_output_path(module):
    """write_complete_orders should delegate to _write_csv_file using COMPLETE_OUTPUT_PATH."""
    rows = [{"order_id": "1"}]
    with patch.object(module, "COMPLETE_OUTPUT_PATH", "complete.csv"), \
         patch.object(module, "_write_csv_file") as mock_write:
        module.write_complete_orders(rows)
    mock_write.assert_called_once_with("complete.csv", rows)


def test_write_complete_orders_propagates_write_errors(module):
    """write_complete_orders should re-raise exceptions from _write_csv_file."""
    with patch.object(module, "_write_csv_file", side_effect=OSError("disk full")):
        with pytest.raises(OSError, match="disk full"):
            module.write_complete_orders([{"order_id": "1"}])


def test_write_pending_orders_calls_write_csv_with_pending_output_path(module):
    """write_pending_orders should delegate to _write_csv_file using PENDING_OUTPUT_PATH."""
    rows = [{"order_id": "2"}]
    with patch.object(module, "PENDING_OUTPUT_PATH", "pending.csv"), \
         patch.object(module, "_write_csv_file") as mock_write:
        module.write_pending_orders(rows)
    mock_write.assert_called_once_with("pending.csv", rows)


def test_write_pending_orders_propagates_write_errors(module):
    """write_pending_orders should re-raise exceptions from _write_csv_file."""
    with patch.object(module, "_write_csv_file", side_effect=OSError("permission denied")):
        with pytest.raises(OSError, match="permission denied"):
            module.write_pending_orders([{"order_id": "2"}])


def test_notify_on_error_sends_email_with_tls_and_login_when_configured(module):
    """notify_on_error should build and send an email using TLS and SMTP login when configured."""
    smtp_instance = MagicMock()
    smtp_instance.__enter__.return_value = smtp_instance
    smtp_instance.__exit__.return_value = None

    with patch.object(module, "SMTP_HOST", "smtp.example.com"), \
         patch.object(module, "SMTP_PORT", 587), \
         patch.object(module, "SMTP_USERNAME", "user"), \
         patch.object(module, "SMTP_PASSWORD", "pass"), \
         patch.object(module, "SMTP_USE_TLS", True), \
         patch.object(module, "ERROR_EMAIL_FROM", "from@example.com"), \
         patch.object(module, "ERROR_EMAIL_TO", "to@example.com"), \
         patch.object(module, "ERROR_EMAIL_SUBJECT", "Failure Subject"), \
         patch.object(module.smtplib, "SMTP", return_value=smtp_instance) as mock_smtp:
        module.notify_on_error(RuntimeError("boom"))

    mock_smtp.assert_called_once_with("smtp.example.com", 587, timeout=30)
    smtp_instance.starttls.assert_called_once_with()
    smtp_instance.login.assert_called_once_with("user", "pass")
    smtp_instance.send_message.assert_called_once()
    message = smtp_instance.send_message.call_args.args[0]
    assert message["From"] == "from@example.com"
    assert message["To"] == "to@example.com"
    assert message["Subject"] == "Failure Subject"
    assert "RuntimeError('boom')" in message.get_content()


def test_notify_on_error_sends_without_tls_or_login_when_disabled(module):
    """notify_on_error should skip TLS and login when those settings are not enabled."""
    smtp_instance = MagicMock()
    smtp_instance.__enter__.return_value = smtp_instance
    smtp_instance.__exit__.return_value = None

    with patch.object(module, "SMTP_HOST", "smtp.example.com"), \
         patch.object(module, "SMTP_PORT", 25), \
         patch.object(module, "SMTP_USERNAME", ""), \
         patch.object(module, "SMTP_PASSWORD", ""), \
         patch.object(module, "SMTP_USE_TLS", False), \
         patch.object(module, "ERROR_EMAIL_FROM", "from@example.com"), \
         patch.object(module, "ERROR_EMAIL_TO", "to@example.com"), \
         patch.object(module.smtplib, "SMTP", return_value=smtp_instance):
        module.notify_on_error(ValueError("bad"))

    smtp_instance.starttls.assert_not_called()
    smtp_instance.login.assert_not_called()
    smtp_instance.send_message.assert_called_once()


def test_notify_on_error_raises_when_email_configuration_is_incomplete(module):
    """notify_on_error should raise ValueError when required SMTP/email settings are missing."""
    with patch.object(module, "SMTP_HOST", ""), \
         patch.object(module, "ERROR_EMAIL_FROM", ""), \
         patch.object(module, "ERROR_EMAIL_TO", ""):
        with pytest.raises(ValueError, match="configuration is incomplete"):
            module.notify_on_error(Exception("failure"))


def test_notify_on_error_propagates_smtp_failures(module):
    """notify_on_error should re-raise SMTP exceptions encountered while sending."""
    smtp_instance = MagicMock()
    smtp_instance.__enter__.return_value = smtp_instance
    smtp_instance.__exit__.return_value = None
    smtp_instance.send_message.side_effect = RuntimeError("smtp send failed")

    with patch.object(module, "SMTP_HOST", "smtp.example.com"), \
         patch.object(module, "ERROR_EMAIL_FROM", "from@example.com"), \
         patch.object(module, "ERROR_EMAIL_TO", "to@example.com"), \
         patch.object(module.smtplib, "SMTP", return_value=smtp_instance):
        with pytest.raises(RuntimeError, match="smtp send failed"):
            module.notify_on_error(Exception("failure"))


def test_stop_process_logs_start_and_completion(module):
    """stop_process should log both start and completion messages."""
    with patch.object(module, "logger") as mock_logger:
        module.stop_process()
    assert mock_logger.info.call_count == 2


def test_flow_executes_all_steps_in_order_on_success(module):
    """Sample_HTTP_To_FlatFile_Integration should execute all tasks in sequence on success."""
    orders = [{"id": 1}]
    mapped = [{"order_id": "1", "status": "complete"}]
    complete = [{"order_id": "1", "status": "complete"}]
    pending = []

    with patch.object(module, "start_process") as mock_start, \
         patch.object(module, "get_orders_http", return_value=orders) as mock_get, \
         patch.object(module, "map_orders_to_csv", return_value=mapped) as mock_map, \
         patch.object(module, "check_order_status", return_value=(complete, pending)) as mock_check, \
         patch.object(module, "write_complete_orders") as mock_write_complete, \
         patch.object(module, "write_pending_orders") as mock_write_pending, \
         patch.object(module, "stop_process") as mock_stop, \
         patch.object(module, "notify_on_error") as mock_notify:
        module.Sample_HTTP_To_FlatFile_Integration()

    mock_start.assert_called_once_with()
    mock_get.assert_called_once_with()
    mock_map.assert_called_once_with(orders)
    mock_check.assert_called_once_with(mapped)
    mock_write_complete.assert_called_once_with(complete)
    mock_write_pending.assert_called_once_with(pending)
    mock_stop.assert_called_once_with()
    mock_notify.assert_not_called()


def test_flow_notifies_and_reraises_when_main_processing_fails(module):
    """Sample_HTTP_To_FlatFile_Integration should notify on error and re-raise the original exception."""
    failure = RuntimeError("processing failed")

    with patch.object(module, "start_process"), \
         patch.object(module, "get_orders_http", side_effect=failure), \
         patch.object(module, "notify_on_error") as mock_notify:
        with pytest.raises(RuntimeError, match="processing failed"):
            module.Sample_HTTP_To_FlatFile_Integration()

    mock_notify.assert_called_once()
    assert mock_notify.call_args.args[0] is failure


def test_flow_reraises_original_error_when_notification_also_fails(module):
    """Sample_HTTP_To_FlatFile_Integration should still raise the original error if notification fails."""
    failure = RuntimeError("processing failed")

    with patch.object(module, "start_process"), \
         patch.object(module, "get_orders_http", side_effect=failure), \
         patch.object(module, "notify_on_error", side_effect=Exception("notify failed")):
        with pytest.raises(RuntimeError, match="processing failed"):
            module.Sample_HTTP_To_FlatFile_Integration()
