from notmuchproxy.notmuch import _parse_message  # pyright: ignore[reportPrivateUsage]


def _message(plain: str, html: str) -> str:
    return _parse_message(
        {
            "id": "example",
            "headers": {},
            "body": [
                {
                    "content-type": "multipart/alternative",
                    "content": [
                        {"content-type": "text/plain", "content": plain},
                        {"content-type": "text/html", "content": html},
                    ],
                }
            ],
        },
        0,
    ).body


def test_uses_html_when_plain_text_is_whitespace() -> None:
    assert _message(" \n ", "<p>HTML content</p>") == "HTML content"


def test_prefers_nonempty_plain_text() -> None:
    assert _message("Plain content", "<p>HTML content</p>") == "Plain content"


def test_both_empty() -> None:
    assert _message("", "") == ""
