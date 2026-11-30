import json
from io import BytesIO
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

import pytest

from caduceus import __version__
from caduceus.health import oura


def client_for(*responses):
    calls, tokens, waits = [], [], []
    pending = iter(responses)

    def open_page(request, *, timeout):
        assert timeout == 30
        calls.append(request)
        result = next(pending)
        if isinstance(result, Exception):
            raise result
        return BytesIO(json.dumps(result).encode())

    def access(**kwargs):
        tokens.append(kwargs)
        return "at-2" if kwargs else "at-1"

    return oura.OuraClient(access, opener=open_page, sleep=waits.append), calls, tokens, waits


def error(code, headers=None):
    return HTTPError(oura.BASE_URL, code, "secret-detail", headers, BytesIO(b"untrusted reply"))


def test_pagination_sends_headers_and_skips_oversized_document():
    client, calls, tokens, waits = client_for(
        {"data": [{"id": "doc-1"}, {"id": "big", "synthetic": "x" * oura.MAX_DOCUMENT}], "next_token": "n & 1"},
        {"data": [{"id": "doc-2"}], "next_token": None},
    )
    assert client.list("daily_sleep", "2024-03-01", "2024-04-01") == [{"id": "doc-1"}, {"id": "doc-2"}]
    assert client.skipped_documents == 1 and tokens == [{}] and not waits
    for request in calls:
        assert request.full_url.startswith(oura.BASE_URL + "daily_sleep?")
        assert request.get_header("User-agent") == f"Caduceus/{__version__} (+https://github.com/electricsheephq/caduceus)"
        assert request.get_header("Authorization") == "Bearer at-1"
        assert request.get_header("Accept") == "application/json"
    query = [parse_qs(urlsplit(request.full_url).query) for request in calls]
    assert query == [{"start_date": ["2024-03-01"], "end_date": ["2024-04-01"]},
                     {"start_date": ["2024-03-01"], "end_date": ["2024-04-01"], "next_token": ["n & 1"]}]


def test_unauthorized_refreshes_once_and_retry_uses_new_token():
    client, calls, tokens, _ = client_for(error(401), {"data": []})
    assert client.list("sleep", "2024-03-01", "2024-04-01") == []
    assert tokens == [{}, {"rejected": "at-1"}]
    assert [request.get_header("Authorization") for request in calls] == ["Bearer at-1", "Bearer at-2"]

    client, calls, tokens, _ = client_for(error(401), error(401))
    with pytest.raises(oura.OuraReconnect, match="refreshed connection"):
        client.list("sleep", "2024-03-01", "2024-04-01")
    assert len(calls) == len(tokens) == 2


def test_forbidden_and_transport_errors_are_sanitized():
    client, calls, _, waits = client_for(error(403))
    with pytest.raises(oura.OuraForbidden, match="active Oura membership") as exc:
        client.list("sleep", "2024-03-01", "2024-04-01")
    assert "secret-detail" not in str(exc.value) and len(calls) == 1 and not waits
    client, _, _, _ = client_for(URLError("secret-detail"))
    with pytest.raises(oura.OuraError, match="could not be read") as exc:
        client.list("sleep", "2024-03-01", "2024-04-01")
    assert "secret-detail" not in str(exc.value)


@pytest.mark.parametrize("status,header,delays", [(429, {"Retry-After": "90"}, [60, 60]), (503, {}, [2, 6]), (503, {"Retry-After": "3"}, [3, 3])])
def test_retry_limits(status, header, delays):
    client, calls, _, waits = client_for(error(status, header), error(status, header), error(status, header))
    with pytest.raises(oura.OuraError, match=f"HTTP {status}"):
        client.list("sleep", "2024-03-01", "2024-04-01")
    assert len(calls) == 3 and waits == delays


def test_page_limit_fails_without_returning_an_incomplete_collection():
    client, calls, _, _ = client_for(*[{"data": [], "next_token": "repeat"}] * 50)
    with pytest.raises(oura.OuraError, match="50 pages"):
        client.list("sleep", "2024-03-01", "2024-04-01")
    assert len(calls) == 50
