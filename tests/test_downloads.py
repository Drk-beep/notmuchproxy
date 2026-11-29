import logging
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from conftest import AUTH
from notmuchproxy.config import get_settings
from notmuchproxy.downloads import RedactDownloadAccess

MESSAGE = "invoice-1234@example.com"
PDF = b"%PDF-1.4 fake invoice content"


def _url(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("NOTMUCHPROXY_PUBLIC_URL", "https://mail.example.com")
    get_settings.cache_clear()
    items = client.get(f"/messages/{MESSAGE}/attachments", headers=AUTH).json()["attachments"]
    part = items[0]["attachment_id"]
    response = client.get(f"/messages/{MESSAGE}/attachments/{part}/url", headers=AUTH)
    assert response.status_code == 200
    assert response.json()["expires_at"]
    return response.json()["url"]


def test_signed_download_roundtrip(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    url = _url(client, monkeypatch)
    assert url.startswith("https://mail.example.com/download/")
    response = client.get(urlsplit(url).path)
    assert response.status_code == 200
    assert response.content == PDF
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["content-length"] == str(len(PDF))
    assert (
        response.headers["content-disposition"] == "attachment; filename*=UTF-8''invoice-1234.pdf"
    )
    assert "no-store" in response.headers["cache-control"]
    assert response.headers["referrer-policy"] == "no-referrer"
    assert client.get("/download/invalid").status_code == 404


def test_url_creation_requires_auth_and_attachment(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NOTMUCHPROXY_PUBLIC_URL", "https://mail.example.com")
    get_settings.cache_clear()
    assert client.get(f"/messages/{MESSAGE}/attachments/2/url").status_code == 401
    assert client.get(f"/messages/{MESSAGE}/attachments/999/url", headers=AUTH).status_code == 404
    assert (
        client.get("/messages/missing@example.com/attachments/2/url", headers=AUTH).status_code
        == 404
    )


def test_token_expires(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from notmuchproxy import downloads

    now = [100.0]
    monkeypatch.setattr(downloads.time, "monotonic", lambda: now[0])
    url = _url(client, monkeypatch)
    now[0] += downloads.TTL_SECONDS
    assert client.get(urlsplit(url).path).status_code == 404


def test_token_not_logged() -> None:
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        "",
        0,
        '%s - "%s %s"',
        ("ip", "GET", "/download/secret"),
        None,
    )
    assert not RedactDownloadAccess().filter(record)


def test_excluded_attachment_cannot_get_url(
    exclude_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NOTMUCHPROXY_PUBLIC_URL", "https://mail.example.com")
    get_settings.cache_clear()
    assert (
        exclude_client.get(
            "/messages/spam-1@example.com/attachments/1/url", headers=AUTH
        ).status_code
        == 404
    )


def test_new_exclusion_revokes_existing_link(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = _url(client, monkeypatch)
    monkeypatch.setenv("NOTMUCHPROXY_EXCLUDE_TAGS", "billing")
    get_settings.cache_clear()
    assert client.get(urlsplit(url).path).status_code == 404


def test_url_requires_https(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NOTMUCHPROXY_PUBLIC_URL", "http://mail.example.com")
    get_settings.cache_clear()
    assert client.get(f"/messages/{MESSAGE}/attachments/2/url", headers=AUTH).status_code == 503


def test_token_not_in_tool_schema(client: TestClient) -> None:
    paths = client.get("/openapi.json").json()["paths"]
    assert "/download/{token}" not in paths
