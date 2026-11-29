import base64

import pytest
from fastapi.testclient import TestClient

from conftest import AUTH

MESSAGE = "invoice-1234@example.com"
PDF = b"%PDF-1.4 fake invoice content"


def test_list_and_get_attachment(client: TestClient) -> None:
    response = client.get(f"/messages/{MESSAGE}/attachments", headers=AUTH)
    assert response.status_code == 200
    attachments = response.json()["attachments"]
    assert len(attachments) == 1
    item = attachments[0]
    assert item["filename"] == "invoice-1234.pdf"
    assert item["mime_type"] == "application/pdf"
    assert item["size_bytes"] == len(PDF)
    response = client.get(f"/messages/{MESSAGE}/attachments/{item['attachment_id']}", headers=AUTH)
    assert response.status_code == 200
    assert base64.b64decode(response.json()["content_base64"]) == PDF


def test_attachment_must_belong_to_message_and_be_attachment(client: TestClient) -> None:
    assert client.get(f"/messages/{MESSAGE}/attachments/1", headers=AUTH).status_code == 404
    assert client.get("/messages/missing@example.com/attachments", headers=AUTH).status_code == 404
    assert client.get(f"/messages/{MESSAGE}/attachments/999", headers=AUTH).status_code == 404
    assert client.get(f"/messages/{MESSAGE}/attachments").status_code == 401


def test_large_attachment_is_chunked(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    attachments = client.get(f"/messages/{MESSAGE}/attachments", headers=AUTH).json()["attachments"]
    monkeypatch.setattr("notmuchproxy.notmuch.ATTACHMENT_CHUNK_BYTES", 10)
    url = f"/messages/{MESSAGE}/attachments/{attachments[0]['attachment_id']}"
    data = b""
    offset = 0
    while offset is not None:
        result = client.get(url, headers=AUTH, params={"offset": offset}).json()
        data += base64.b64decode(result["content_base64"])
        offset = result["next_offset"]
    assert data == PDF
    assert client.get(url, headers=AUTH, params={"offset": len(PDF)}).status_code == 416


def test_message_id_cannot_expand_query(client: TestClient) -> None:
    from urllib.parse import quote

    crafted = quote('missing@example.com" or *', safe="")
    assert client.get(f"/messages/{crafted}/attachments", headers=AUTH).status_code in (400, 404)


def test_html_with_links(client: TestClient) -> None:
    response = client.get("/messages/newsletter-7@example.com/html", headers=AUTH)
    assert response.status_code == 200
    assert 'href="https://example.com/news"' in response.json()["html_parts"][0]
    assert client.get("/messages/lunch-1@example.com/html", headers=AUTH).json()["html_parts"] == []


def test_excluded_message_cannot_be_accessed(exclude_client: TestClient) -> None:
    for path in ("attachments", "attachments/1", "html"):
        assert (
            exclude_client.get(f"/messages/spam-1@example.com/{path}", headers=AUTH).status_code
            == 404
        )


def test_mcp_attachment_roundtrip(client: TestClient) -> None:
    headers = {**AUTH, "Accept": "application/json, text/event-stream"}
    response = client.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "list_attachments", "arguments": {"message_id": MESSAGE}},
        },
    )
    result = response.json()["result"]
    assert not result.get("isError")
    attachment_id = result["structuredContent"]["attachments"][0]["attachment_id"]
    response = client.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "get_attachment",
                "arguments": {"message_id": MESSAGE, "attachment_id": attachment_id},
            },
        },
    )
    assert base64.b64decode(response.json()["result"]["structuredContent"]["content_base64"]) == PDF
