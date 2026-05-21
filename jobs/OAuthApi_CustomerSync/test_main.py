import importlib
import io
import json
import os
import sys
from contextlib import ExitStack
from unittest.mock import MagicMock, mock_open, patch

import pandas as pd
import pytest


MODULE_NAME = "oauthapi_customer_sync"


@pytest.fixture
def module_under_test():
    """Import the target module with safe defaults for environment-backed globals."""
    if MODULE_NAME in sys.modules:
        del sys.modules[MODULE_NAME]
    with patch.dict(
        os.environ,
        {
            "OAUTH_TOKEN_URL": "https://auth.example.com/token",
            "OAUTH_CLIENT_ID": "client-id",
            "OAUTH_CLIENT_SECRET": "client-secret",
            "OAUTH_SCOPE": "customers.read",
            "CRM_API_BASE_URL": "https://crm.example.com",
            "CRM_CUSTOMERS_ENDPOINT": "/v1/customers",
            "HTTP_TIMEOUT_SECONDS": "30",
            "WATERMARK_FILE_PATH": "/tmp/test_watermark.txt",
            "DEFAULT_LAST_RUN": "1970-01-01T00:00:00Z",
            "DB_URL": "postgresql+psycopg2://user:pass@localhost:5432/db",
            "DB_TARGET_TABLE": "dw.dim_customer",
            "SMTP_HOST": "smtp.example.com",
            "SMTP_PORT": "2525",
            "SMTP_USERNAME": "smtp-user",
            "SMTP_PASSWORD": "smtp-pass",
            "SMTP_USE_TLS": "true",
            "MAIL_FROM": "noreply@example.com",
            "MAIL_TO": "ops@example.com",
            "PAGE_SIZE": "500",
        },
        clear=False,
    ):
        module = importlib.import_module(MODULE_NAME)
        module._oauth_token_cache = {
            "access_token": None,
            "expires_at": None,
            "token_type": "Bearer",
        }
        return module


class DummyResponse:
    """Simple HTTP response test double."""

    def __init__(self, payload, raise_exc=None):
        self.text = json.dumps(payload)
        self._raise_exc = raise_exc

    def raise_for_status(self):
        if self._raise_exc:
            raise self._raise_exc


class DummyHttpClient:
    """Context-manager compatible HTTP client test double."""

    def __init__(self, post_responses=None, get_responses=None):
        self.post_responses = list(post_responses or [])
        self.get_responses = list(get_responses or [])
        self.post_calls = []
        self.get_calls = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def post(self, url, data=None, headers=None):
        self.post_calls.append({"url": url, "data": data, "headers": headers})
        return self.post_responses.pop(0)

    def get(self, url, headers=None, params=None):
        self.get_calls.append({"url": url, "headers": headers, "params": params})
        return self.get_responses.pop(0)


class DummySMTP:
    """SMTP context manager test double."""

    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        self.started_tls = False
        self.logged_in = None
        self.sent_message = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def starttls(self):
        self.started_tls = True

    def login(self, username, password):
        self.logged_in = (username, password)

    def send_message(self, message):
        self.sent_message = message


class FailingSMTP(DummySMTP):
    """SMTP double that fails on send."""

    def send_message(self, message):
        raise RuntimeError("smtp send failed")


class DummyConnection:
    """Database connection test double."""

    def __init__(self):
        self.executed = []

    def execute(self, sql, rows):
        self.executed.append((sql, rows))


class DummyEngine:
    """Engine context manager test double."""

    def __init__(self, connection=None):
        self.connection = connection or DummyConnection()

    class _BeginCtx:
        def __init__(self, connection):
            self.connection = connection

        def __enter__(self):
            return self.connection

        def __exit__(self, exc_type, exc, tb):
            return False

    def begin(self):
        return self._BeginCtx(self.connection)


def test_send_email_notification_sends_message_with_tls_and_login(module_under_test):
    """It sends an email using TLS and SMTP authentication when configured."""
    smtp_instance = DummySMTP()

    def smtp_factory(*args, **kwargs):
        smtp_instance.args = args
        smtp_instance.kwargs = kwargs
        return smtp_instance

    with patch("smtplib.SMTP", side_effect=smtp_factory):
        module_under_test._send_email_notification("Subject", "Body", "to@example.com")

    assert smtp_instance.started_tls is True
    assert smtp_instance.logged_in == (module_under_test.SMTP_USERNAME, module_under_test.SMTP_PASSWORD)
    assert smtp_instance.sent_message["Subject"] == "Subject"
    assert smtp_instance.sent_message["From"] == module_under_test.MAIL_FROM
    assert smtp_instance.sent_message["To"] == "to@example.com"
    assert smtp_instance.kwargs["timeout"] == module_under_test.HTTP_TIMEOUT_SECONDS


def test_send_email_notification_without_login_when_username_blank(module_under_test):
    """It skips SMTP login when no username is configured."""
    smtp_instance = DummySMTP()

    def smtp_factory(*args, **kwargs):
        return smtp_instance

    with ExitStack() as stack:
        stack.enter_context(patch.object(module_under_test, "SMTP_USERNAME", ""))
        stack.enter_context(patch("smtplib.SMTP", side_effect=smtp_factory))
        module_under_test._send_email_notification("Subject", "Body", "to@example.com")

    assert smtp_instance.logged_in is None
    assert smtp_instance.sent_message is not None


def test_send_email_notification_raises_when_smtp_fails(module_under_test):
    """It propagates SMTP errors during notification sending."""
    with patch("smtplib.SMTP", return_value=FailingSMTP()):
        with pytest.raises(RuntimeError, match="smtp send failed"):
            module_under_test._send_email_notification("Subject", "Body", "to@example.com")


def test_read_last_run_watermark_returns_file_value_when_present(module_under_test):
    """It returns the persisted watermark when the file exists and contains a value."""
    mocked_open = mock_open(read_data="2024-01-02T03:04:05Z\n")
    with patch.object(module_under_test.os.path, "exists", return_value=True), patch("builtins.open", mocked_open):
        result = module_under_test._read_last_run_watermark()

    assert result == "2024-01-02T03:04:05Z"


def test_read_last_run_watermark_returns_default_when_file_missing(module_under_test):
    """It falls back to the default watermark when the file does not exist."""
    with patch.object(module_under_test.os.path, "exists", return_value=False):
        result = module_under_test._read_last_run_watermark()

    assert result == module_under_test.DEFAULT_LAST_RUN


def test_read_last_run_watermark_returns_default_when_file_empty(module_under_test):
    """It falls back to the default watermark when the file is empty."""
    mocked_open = mock_open(read_data="   ")
    with patch.object(module_under_test.os.path, "exists", return_value=True), patch("builtins.open", mocked_open):
        result = module_under_test._read_last_run_watermark()

    assert result == module_under_test.DEFAULT_LAST_RUN


def test_read_last_run_watermark_raises_on_open_error(module_under_test):
    """It propagates file read errors while loading the watermark."""
    with patch.object(module_under_test.os.path, "exists", return_value=True), patch(
        "builtins.open", side_effect=OSError("cannot read")
    ):
        with pytest.raises(OSError, match="cannot read"):
            module_under_test._read_last_run_watermark()


def test_write_last_run_watermark_creates_directory_and_writes_value(module_under_test):
    """It creates the parent directory and writes the new watermark value."""
    mocked_open = mock_open()
    with patch.object(module_under_test.os.path, "abspath", return_value="/tmp/test_watermark.txt"), patch.object(
        module_under_test.os, "makedirs"
    ) as makedirs_mock, patch("builtins.open", mocked_open):
        module_under_test._write_last_run_watermark("2024-02-03T04:05:06Z")

    makedirs_mock.assert_called_once_with("/tmp", exist_ok=True)
    mocked_open.assert_called_once_with(module_under_test.WATERMARK_FILE_PATH, "w", encoding="utf-8")
    mocked_open().write.assert_called_once_with("2024-02-03T04:05:06Z")


def test_write_last_run_watermark_raises_on_write_error(module_under_test):
    """It propagates file write errors while persisting the watermark."""
    with patch.object(module_under_test.os.path, "abspath", return_value="/tmp/test_watermark.txt"), patch.object(
        module_under_test.os, "makedirs"
    ), patch("builtins.open", side_effect=OSError("cannot write")):
        with pytest.raises(OSError, match="cannot write"):
            module_under_test._write_last_run_watermark("2024-02-03T04:05:06Z")


def test_build_token_request_body_includes_scope_when_configured(module_under_test):
    """It includes OAuth scope in the token request body when configured."""
    body = module_under_test._build_token_request_body()

    assert body == {
        "grant_type": "client_credentials",
        "client_id": module_under_test.OAUTH_CLIENT_ID,
        "client_secret": module_under_test.OAUTH_CLIENT_SECRET,
        "scope": module_under_test.OAUTH_SCOPE,
    }


def test_build_token_request_body_omits_scope_when_blank(module_under_test):
    """It omits the scope field when OAuth scope is blank."""
    with patch.object(module_under_test, "OAUTH_SCOPE", ""):
        body = module_under_test._build_token_request_body()

    assert "scope" not in body
    assert body["grant_type"] == "client_credentials"


def test_token_is_valid_returns_false_when_cache_empty(module_under_test):
    """It reports the token as invalid when cache values are missing."""
    module_under_test._oauth_token_cache = {"access_token": None, "expires_at": None, "token_type": "Bearer"}

    assert module_under_test._token_is_valid() is False


def test_token_is_valid_returns_true_when_not_expiring_soon(module_under_test):
    """It reports the token as valid when expiry is more than 60 seconds away."""
    future_ts = module_under_test.datetime.now(module_under_test.timezone.utc).timestamp() + 300
    module_under_test._oauth_token_cache = {
        "access_token": "cached-token",
        "expires_at": future_ts,
        "token_type": "Bearer",
    }

    assert module_under_test._token_is_valid() is True


def test_token_is_valid_returns_false_when_expiring_within_buffer(module_under_test):
    """It reports the token as invalid when expiry is within the 60-second safety buffer."""
    future_ts = module_under_test.datetime.now(module_under_test.timezone.utc).timestamp() + 30
    module_under_test._oauth_token_cache = {
        "access_token": "cached-token",
        "expires_at": future_ts,
        "token_type": "Bearer",
    }

    assert module_under_test._token_is_valid() is False


def test_request_oauth_token_returns_cached_token_when_valid(module_under_test):
    """It returns the cached access token without making an HTTP request when still valid."""
    module_under_test._oauth_token_cache = {
        "access_token": "cached-token",
        "expires_at": module_under_test.datetime.now(module_under_test.timezone.utc).timestamp() + 500,
        "token_type": "Bearer",
    }

    with patch.object(module_under_test, "_build_token_request_body") as body_mock, patch.object(
        module_under_test.httpx, "Client"
    ) as client_mock:
        result = module_under_test._request_oauth_token()

    assert result == "cached-token"
    body_mock.assert_not_called()
    client_mock.assert_not_called()


def test_request_oauth_token_fetches_and_caches_new_token(module_under_test):
    """It requests a new token, returns it, and updates the token cache."""
    client = DummyHttpClient(
        post_responses=[DummyResponse({"access_token": "new-token", "token_type": "Bearer", "expires_in": 1200})]
    )

    with patch.object(module_under_test.httpx, "Client", return_value=client):
        result = module_under_test._request_oauth_token()

    assert result == "new-token"
    assert client.post_calls[0]["url"] == module_under_test.OAUTH_TOKEN_URL
    assert client.post_calls[0]["data"]["client_id"] == module_under_test.OAUTH_CLIENT_ID
    assert module_under_test._oauth_token_cache["access_token"] == "new-token"
    assert module_under_test._oauth_token_cache["token_type"] == "Bearer"
    assert module_under_test._oauth_token_cache["expires_at"] is not None


def test_request_oauth_token_returns_empty_string_when_access_token_missing(module_under_test):
    """It returns an empty string when the token payload lacks an access token."""
    client = DummyHttpClient(post_responses=[DummyResponse({"token_type": "Bearer", "expires_in": 100})])

    with patch.object(module_under_test.httpx, "Client", return_value=client):
        result = module_under_test._request_oauth_token()

    assert result == ""
    assert module_under_test._oauth_token_cache["access_token"] is None


def test_request_oauth_token_raises_on_http_error(module_under_test):
    """It propagates HTTP errors from the OAuth token endpoint."""
    client = DummyHttpClient(post_responses=[DummyResponse({}, raise_exc=RuntimeError("token http error"))])

    with patch.object(module_under_test.httpx, "Client", return_value=client):
        with pytest.raises(RuntimeError, match="token http error"):
            module_under_test._request_oauth_token()


def test_fetch_customers_returns_single_page_list_payload(module_under_test):
    """It returns customers from a single-page list response."""
    module_under_test._oauth_token_cache["token_type"] = "Bearer"
    client = DummyHttpClient(get_responses=[DummyResponse([{"id": "1"}, {"id": "2"}])])

    with patch.object(module_under_test.httpx, "Client", return_value=client):
        result = module_under_test._fetch_customers("abc123", "2024-01-01T00:00:00Z")

    assert result == [{"id": "1"}, {"id": "2"}]
    assert client.get_calls[0]["url"] == "https://crm.example.com/v1/customers"
    assert client.get_calls[0]["params"] == {"updatedSince": "2024-01-01T00:00:00Z", "pageSize": module_under_test.PAGE_SIZE}
    assert client.get_calls[0]["headers"]["Authorization"] == "Bearer abc123"


def test_fetch_customers_follows_next_page_links_and_accumulates_results(module_under_test):
    """It follows pagination links and combines customers across pages."""
    module_under_test._oauth_token_cache["token_type"] = "Bearer"
    client = DummyHttpClient(
        get_responses=[
            DummyResponse({"customers": [{"id": "1"}], "next": "https://crm.example.com/v1/customers?page=2"}),
            DummyResponse({"items": [{"id": "2"}], "nextPageUrl": None}),
        ]
    )

    with patch.object(module_under_test.httpx, "Client", return_value=client):
        result = module_under_test._fetch_customers("abc123", "2024-01-01T00:00:00Z")

    assert result == [{"id": "1"}, {"id": "2"}]
    assert client.get_calls[1]["url"] == "https://crm.example.com/v1/customers?page=2"
    assert client.get_calls[1]["params"] is None


def test_fetch_customers_supports_links_next_shape(module_under_test):
    """It supports pagination when the next link is nested under links.next."""
    client = DummyHttpClient(
        get_responses=[
            DummyResponse({"data": [{"id": "1"}], "links": {"next": "https://crm.example.com/v1/customers?page=2"}}),
            DummyResponse({"data": [{"id": "2"}], "links": {}}),
        ]
    )

    with patch.object(module_under_test.httpx, "Client", return_value=client):
        result = module_under_test._fetch_customers("abc123", "2024-01-01T00:00:00Z")

    assert result == [{"id": "1"}, {"id": "2"}]


def test_fetch_customers_handles_non_list_page_customers_as_empty(module_under_test):
    """It treats malformed page customer payloads as empty lists."""
    client = DummyHttpClient(get_responses=[DummyResponse({"customers": {"id": "1"}, "next": None})])

    with patch.object(module_under_test.httpx, "Client", return_value=client):
        result = module_under_test._fetch_customers("abc123", "2024-01-01T00:00:00Z")

    assert result == []


def test_fetch_customers_handles_unexpected_payload_type(module_under_test):
    """It returns an empty list for unexpected non-dict, non-list payloads."""
    response = MagicMock()
    response.text = json.dumps("unexpected")
    response.raise_for_status = MagicMock()
    client = DummyHttpClient(get_responses=[response])

    with patch.object(module_under_test.httpx, "Client", return_value=client):
        result = module_under_test._fetch_customers("abc123", "2024-01-01T00:00:00Z")

    assert result == []


def test_fetch_customers_raises_on_http_error(module_under_test):
    """It propagates HTTP errors from the customer API."""
    client = DummyHttpClient(get_responses=[DummyResponse({}, raise_exc=RuntimeError("customer http error"))])

    with patch.object(module_under_test.httpx, "Client", return_value=client):
        with pytest.raises(RuntimeError, match="customer http error"):
            module_under_test._fetch_customers("abc123", "2024-01-01T00:00:00Z")


def test_parse_customers_to_dataframe_returns_dataframe(module_under_test):
    """It converts a list of customer dictionaries into a DataFrame."""
    result = module_under_test._parse_customers_to_dataframe([{"id": "1", "name": "Alice"}])

    assert isinstance(result, pd.DataFrame)
    assert result.loc[0, "id"] == "1"
    assert result.loc[0, "name"] == "Alice"


def test_parse_customers_to_dataframe_returns_empty_dataframe_for_empty_input(module_under_test):
    """It returns an empty DataFrame when no customers are provided."""
    result = module_under_test._parse_customers_to_dataframe([])

    assert isinstance(result, pd.DataFrame)
    assert result.empty is True


def test_parse_customers_to_dataframe_raises_on_invalid_input(module_under_test):
    """It propagates parsing errors for invalid customer payload structures."""
    with pytest.raises(Exception):
        module_under_test._parse_customers_to_dataframe("not-a-list")


def test_map_customer_to_warehouse_returns_empty_schema_for_empty_dataframe(module_under_test):
    """It returns an empty warehouse-shaped DataFrame when source data is empty."""
    source_df = pd.DataFrame()

    result = module_under_test._map_customer_to_warehouse(source_df)

    assert list(result.columns) == [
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
    assert result.empty is True


def test_map_customer_to_warehouse_maps_variants_deduplicates_and_sets_is_active(module_under_test):
    """It maps alternate CRM field names, drops null ids, and keeps the last duplicate."""
    source_df = pd.DataFrame(
        [
            {
                "id": "1",
                "name": "Alice",
                "email": "alice@example.com",
                "phone": "111",
                "status": "inactive",
                "createdAt": "2024-01-01T00:00:00Z",
                "updatedAt": "2024-01-02T00:00:00Z",
            },
            {
                "customerId": "1",
                "fullName": "Alice Updated",
                "primaryEmail": "alice2@example.com",
                "primaryPhone": "222",
                "status": "active",
                "created_at": "2024-01-01T00:00:00Z",
                "lastModified": "2024-01-03T00:00:00Z",
            },
            {
                "customer_id": "2",
                "customerName": "Bob",
                "status": "enabled",
                "updated_at": "2024-01-04T00:00:00Z",
            },
            {
                "name": "Missing Id",
                "status": "active",
            },
        ]
    )

    result = module_under_test._map_customer_to_warehouse(source_df)

    assert list(result["customer_id"]) == ["1", "2"]
    first = result[result["customer_id"] == "1"].iloc[0]
    second = result[result["customer_id"] == "2"].iloc[0]
    assert first["customer_name"] == "Alice Updated"
    assert first["email"] == "alice2@example.com"
    assert first["phone"] == "222"
    assert first["source_system"] == "CRM"
    assert bool(first["is_active"]) is True
    assert bool(second["is_active"]) is True
    assert "Alice Updated" in first["raw_payload"]


def test_map_customer_to_warehouse_sets_is_active_false_for_non_active_status(module_under_test):
    """It marks rows inactive when status is not one of the active values."""
    source_df = pd.DataFrame([{"id": "1", "name": "Alice", "status": "disabled"}])

    result = module_under_test._map_customer_to_warehouse(source_df)

    assert bool(result.iloc[0]["is_active"]) is False


def test_map_customer_to_warehouse_handles_missing_optional_columns(module_under_test):
    """It fills optional warehouse columns with nulls when source columns are absent."""
    source_df = pd.DataFrame([{"id": "1"}])

    result = module_under_test._map_customer_to_warehouse(source_df)

    assert result.iloc[0]["customer_id"] == "1"
    assert pd.isna(result.iloc[0]["customer_name"])
    assert pd.isna(result.iloc[0]["email"])
    assert pd.isna(result.iloc[0]["phone"])
    assert pd.isna(result.iloc[0]["status"])


def test_upsert_customers_to_postgres_returns_zero_for_empty_dataframe(module_under_test):
    """It skips database work and returns zero when there are no rows to upsert."""
    with patch.object(module_under_test, "create_engine") as create_engine_mock:
        result = module_under_test._upsert_customers_to_postgres(pd.DataFrame())

    assert result == 0
    create_engine_mock.assert_not_called()


def test_upsert_customers_to_postgres_executes_upsert_and_returns_row_count(module_under_test):
    """It creates an engine, executes the upsert SQL, and returns the number of rows."""
    df = pd.DataFrame(
        [
            {
                "customer_id": "1",
                "customer_name": "Alice",
                "email": "alice@example.com",
                "phone": "111",
                "status": "active",
                "created_at": "2024-01-01T00:00:00Z",
                "updated_at": "2024-01-02T00:00:00Z",
                "source_system": "CRM",
                "is_active": True,
                "raw_payload": "{}",
            },
            {
                "customer_id": "2",
                "customer_name": "Bob",
                "email": "bob@example.com",
                "phone": "222",
                "status": "inactive",
                "created_at": "2024-01-01T00:00:00Z",
                "updated_at": "2024-01-03T00:00:00Z",
                "source_system": "CRM",
                "is_active": False,
                "raw_payload": "{}",
            },
        ]
    )
    connection = DummyConnection()
    engine = DummyEngine(connection)

    with patch.object(module_under_test, "create_engine", return_value=engine) as create_engine_mock:
        result = module_under_test._upsert_customers_to_postgres(df)

    assert result == 2
    create_engine_mock.assert_called_once_with(module_under_test.DB_URL)
    assert len(connection.executed) == 1
    sql, rows = connection.executed[0]
    assert "INSERT INTO" in str(sql)
    assert module_under_test.DB_TARGET_TABLE in str(sql)
    assert rows[0]["customer_id"] == "1"
    assert rows[1]["customer_id"] == "2"


def test_upsert_customers_to_postgres_raises_when_database_fails(module_under_test):
    """It propagates database errors during upsert execution."""
    df = pd.DataFrame(
        [
            {
                "customer_id": "1",
                "customer_name": "Alice",
                "email": "alice@example.com",
                "phone": "111",
                "status": "active",
                "created_at": "2024-01-01T00:00:00Z",
                "updated_at": "2024-01-02T00:00:00Z",
                "source_system": "CRM",
                "is_active": True,
                "raw_payload": "{}",
            }
        ]
    )
    failing_connection = MagicMock()
    failing_connection.execute.side_effect = RuntimeError("db failure")
    engine = DummyEngine(failing_connection)

    with patch.object(module_under_test, "create_engine", return_value=engine):
        with pytest.raises(RuntimeError, match="db failure"):
            module_under_test._upsert_customers_to_postgres(df)


def test_compute_new_watermark_returns_prior_when_dataframe_empty(module_under_test):
    """It returns the prior watermark when the warehouse DataFrame is empty."""
    result = module_under_test._compute_new_watermark(pd.DataFrame(), "2024-01-01T00:00:00Z")

    assert result == "2024-01-01T00:00:00Z"


def test_compute_new_watermark_returns_prior_when_updated_at_missing(module_under_test):
    """It returns the prior watermark when updated_at column is absent."""
    result = module_under_test._compute_new_watermark(pd.DataFrame([{"customer_id": "1"}]), "2024-01-01T00:00:00Z")

    assert result == "2024-01-01T00:00:00Z"


def test_compute_new_watermark_returns_prior_when_all_updated_at_invalid(module_under_test):
    """It returns the prior watermark when updated_at values cannot be parsed."""
    df = pd.DataFrame([{"updated_at": "not-a-date"}, {"updated_at": None}])

    result = module_under_test._compute_new_watermark(df, "2024-01-01T00:00:00Z")

    assert result == "2024-01-01T00:00:00Z"


def test_compute_new_watermark_returns_max_updated_at_in_utc_z_format(module_under_test):
    """It computes the latest valid updated_at timestamp and formats it as UTC Zulu time."""
    df = pd.DataFrame(
        [
            {"updated_at": "2024-01-01T00:00:00Z"},
            {"updated_at": "2024-01-03T05:06:07+00:00"},
            {"updated_at": "2024-01-02T00:00:00Z"},
        ]
    )

    result = module_under_test._compute_new_watermark(df, "2024-01-01T00:00:00Z")

    assert result == "2024-01-03T05:06:07Z"


def test_oauthapi_customersync_runs_full_happy_path(module_under_test):
    """It executes the full flow in order and writes the computed watermark."""
    customers = [{"id": "1", "name": "Alice"}]
    customer_df = pd.DataFrame(customers)
    warehouse_df = pd.DataFrame([{"customer_id": "1", "updated_at": "2024-01-02T00:00:00Z"}])

    with patch.object(module_under_test, "_read_last_run_watermark", return_value="2024-01-01T00:00:00Z") as read_mock, patch.object(
        module_under_test, "_request_oauth_token", return_value="token-123"
    ) as token_mock, patch.object(module_under_test, "_fetch_customers", return_value=customers) as fetch_mock, patch.object(
        module_under_test, "_parse_customers_to_dataframe", return_value=customer_df
    ) as parse_mock, patch.object(module_under_test, "_map_customer_to_warehouse", return_value=warehouse_df) as map_mock, patch.object(
        module_under_test, "_upsert_customers_to_postgres", return_value=1
    ) as upsert_mock, patch.object(
        module_under_test, "_compute_new_watermark", return_value="2024-01-02T00:00:00Z"
    ) as watermark_mock, patch.object(module_under_test, "_write_last_run_watermark") as write_mock:
        module_under_test.OAuthApi_CustomerSync()

    read_mock.assert_called_once_with()
    token_mock.assert_called_once_with()
    fetch_mock.assert_called_once_with("token-123", "2024-01-01T00:00:00Z")
    parse_mock.assert_called_once_with(customers)
    map_mock.assert_called_once_with(customer_df)
    upsert_mock.assert_called_once_with(warehouse_df)
    watermark_mock.assert_called_once_with(warehouse_df, "2024-01-01T00:00:00Z")
    write_mock.assert_called_once_with("2024-01-02T00:00:00Z")


def test_oauthapi_customersync_sends_email_and_raises_when_token_blank(module_under_test):
    """It sends an alert and aborts the flow when token acquisition returns a blank value."""
    with patch.object(module_under_test, "_read_last_run_watermark", return_value="2024-01-01T00:00:00Z"), patch.object(
        module_under_test, "_request_oauth_token", return_value="   "
    ), patch.object(module_under_test, "_send_email_notification") as email_mock, patch.object(
        module_under_test, "_fetch_customers"
    ) as fetch_mock:
        with pytest.raises(RuntimeError, match="Failed to acquire CRM OAuth token"):
            module_under_test.OAuthApi_CustomerSync()

    email_mock.assert_called_once()
    subject, body, recipients = email_mock.call_args[0]
    assert subject == "Alert: OAuth Token Failed"
    assert "Failed to acquire CRM OAuth token" in body
    assert recipients == module_under_test.MAIL_TO
    fetch_mock.assert_not_called()


def test_oauthapi_customersync_propagates_exception_from_fetch(module_under_test):
    """It propagates downstream task failures during flow execution."""
    with patch.object(module_under_test, "_read_last_run_watermark", return_value="2024-01-01T00:00:00Z"), patch.object(
        module_under_test, "_request_oauth_token", return_value="token-123"
    ), patch.object(module_under_test, "_fetch_customers", side_effect=RuntimeError("fetch failed")), patch.object(
        module_under_test, "_write_last_run_watermark"
    ) as write_mock:
        with pytest.raises(RuntimeError, match="fetch failed"):
            module_under_test.OAuthApi_CustomerSync()

    write_mock.assert_not_called()
