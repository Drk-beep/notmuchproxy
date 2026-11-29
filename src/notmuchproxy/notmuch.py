"""Thin wrapper around the notmuch CLI, using its JSON output format."""

import base64
import html
import json
import os
import re
import subprocess
import tempfile
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any, BinaryIO, cast

from .config import Settings
from .models import Attachment, AttachmentContent, HtmlMessage, Message, ThreadSummary

ATTACHMENT_CHUNK_BYTES = 256 * 1024


class InvalidAttachmentOffset(Exception):
    pass


class NotmuchError(Exception):
    """The notmuch CLI exited non-zero."""

    def __init__(self, args_: list[str], returncode: int, stderr: str) -> None:
        self.returncode = returncode
        self.stderr = stderr.strip()
        super().__init__(f"notmuch {' '.join(args_)} failed ({returncode}): {self.stderr}")


class InvalidQueryError(NotmuchError):
    """xapian could not parse the query string; the caller should fix the query."""

    def __init__(self, args_: list[str], returncode: int, stderr: str) -> None:
        super().__init__(args_, returncode, stderr)
        # xapian reports 'A Xapian exception occurred parsing query: <reason>'
        self.reason = "could not parse query"
        for line in stderr.splitlines():
            if "parsing query:" in line:
                self.reason = line.split("parsing query:", 1)[1].strip()
                break


@lru_cache
def _empty_config() -> str:
    """notmuch refuses to run without *some* config file, even when
    NOTMUCH_DATABASE supplies the database path; an empty file satisfies it."""
    fd, path = tempfile.mkstemp(prefix="notmuchproxy-", suffix=".config")
    os.close(fd)
    return path


class Notmuch:
    def __init__(self, settings: Settings) -> None:
        self._bin = settings.notmuch_bin
        self._exclude_tags = settings.exclude_tag_list
        self._env = dict(os.environ)
        if settings.notmuch_database:
            self._env["NOTMUCH_DATABASE"] = settings.notmuch_database
            self._env.setdefault("NOTMUCH_CONFIG", _empty_config())

    def _with_excludes(self, query: str) -> str:
        """Rewrite a query so messages carrying an excluded tag never match,
        even when the query asks for them explicitly."""
        if not self._exclude_tags:
            return query
        excluded = " or ".join(f'tag:"{tag}"' for tag in self._exclude_tags)
        if query.strip() in ("", "*"):
            # '*' is only match-all as the entire query; it can't be wrapped
            return f"not ( {excluded} )"
        return f"( {query} ) and not ( {excluded} )"

    def _is_excluded(self, message: Message) -> bool:
        return any(tag in message.tags for tag in self._exclude_tags)

    def _run(self, *args: str) -> str:
        argv = [self._bin, *args]
        try:
            result = subprocess.run(argv, capture_output=True, text=True, env=self._env, timeout=30)
        except subprocess.TimeoutExpired as exc:
            raise NotmuchError(list(args), -1, "timed out after 30s") from exc
        if result.returncode != 0:
            if "parsing query" in result.stderr:
                raise InvalidQueryError(list(args), result.returncode, result.stderr)
            raise NotmuchError(list(args), result.returncode, result.stderr)
        return result.stdout

    def _run_json(self, *args: str) -> Any:
        return json.loads(self._run(*args))

    def version(self) -> str:
        return self._run("--version").strip()

    def count(self, query: str, output: str = "messages") -> int:
        return int(
            self._run("count", f"--output={output}", "--", self._with_excludes(query)).strip()
        )

    def search(self, query: str, limit: int, offset: int, sort: str) -> list[ThreadSummary]:
        results = self._run_json(
            "search",
            "--format=json",
            "--output=summary",
            f"--limit={limit}",
            f"--offset={offset}",
            f"--sort={sort}",
            "--",
            self._with_excludes(query),
        )
        return [
            ThreadSummary(
                thread_id=r["thread"],
                subject=r["subject"] or "(no subject)",
                authors=r["authors"],
                date=datetime.fromtimestamp(r["timestamp"], tz=UTC).isoformat(),
                date_relative=r["date_relative"],
                matched=r["matched"],
                total=r["total"],
                tags=r["tags"],
            )
            for r in results
        ]

    def list_tags(self) -> list[str]:
        tags = self._run_json("search", "--format=json", "--output=tags", "--", "*")
        # don't advertise tags whose messages can never be returned
        return sorted(tag for tag in tags if tag not in self._exclude_tags)

    def _message_parts(self, message_id: str) -> list[dict[str, Any]] | None:
        # Quote the complete ID so caller input cannot expand the notmuch query.
        escaped = message_id.replace("\\", "\\\\").replace('"', '\\"')
        query = self._with_excludes(f'id:"{escaped}"')
        threads = self._run_json(
            "show", "--format=json", "--include-html", "--entire-thread=false", "--", query
        )
        messages: list[dict[str, Any]] = []

        def walk(pairs: list[Any]) -> None:
            for msg, replies in pairs:
                if msg and msg.get("id") == message_id:
                    messages.append(msg)
                walk(replies)

        for thread in threads:
            walk(thread)
        if not messages or any(t in messages[0].get("tags", []) for t in self._exclude_tags):
            return None
        result: list[dict[str, Any]] = []

        def parts(nodes: list[Any]) -> None:
            for node in nodes:
                result.append(node)
                content = node.get("content")
                if isinstance(content, list):
                    if node.get("content-type", "").lower().startswith("multipart/"):
                        parts(cast(list[Any], content))
                    elif node.get("content-type", "").lower() == "message/rfc822":
                        for sub in cast(list[dict[str, Any]], content):
                            parts(sub.get("body", []))

        parts(messages[0].get("body", []))
        return result

    @staticmethod
    def _is_attachment(part: dict[str, Any]) -> bool:
        return part.get("content-disposition", "").lower() == "attachment" or bool(
            part.get("filename")
        )

    def _open_part(self, message_id: str, part_id: int) -> BinaryIO:
        escaped = message_id.replace("\\", "\\\\").replace('"', '\\"')
        args = [
            self._bin,
            "show",
            "--format=raw",
            f"--part={part_id}",
            "--",
            self._with_excludes(f'id:"{escaped}"'),
        ]
        output = tempfile.TemporaryFile()  # noqa: SIM115 -- ownership passes to the streaming caller
        try:
            result = subprocess.run(
                args, stdout=output, stderr=subprocess.PIPE, env=self._env, timeout=30
            )
            if result.returncode:
                raise NotmuchError(args, result.returncode, result.stderr.decode(errors="replace"))
            return output
        except subprocess.TimeoutExpired as exc:
            output.close()
            raise NotmuchError(args, -1, "timed out after 30s") from exc
        except BaseException:
            output.close()
            raise

    def _part_bytes(
        self, message_id: str, part_id: int, *, content: bool, offset: int = 0
    ) -> tuple[int, bytes]:
        with self._open_part(message_id, part_id) as output:
            size = output.tell()
            if content and (offset < 0 or (offset >= size and offset != 0)):
                raise InvalidAttachmentOffset
            output.seek(offset if content else 0)
            return size, output.read(ATTACHMENT_CHUNK_BYTES) if content else b""

    def attachment_part(self, message_id: str, attachment_id: int) -> dict[str, Any] | None:
        parts = self._message_parts(message_id)
        if parts is None:
            return None
        return next(
            (p for p in parts if p.get("id") == attachment_id and self._is_attachment(p)), None
        )

    def attachment_file(
        self, message_id: str, attachment_id: int
    ) -> tuple[dict[str, Any], BinaryIO] | None:
        part = self.attachment_part(message_id, attachment_id)
        if part is None:
            return None
        output = self._open_part(message_id, attachment_id)
        output.seek(0)
        return part, output

    def attachments(self, message_id: str) -> list[Attachment] | None:
        parts = self._message_parts(message_id)
        if parts is None:
            return None
        attachments: list[Attachment] = []
        for part in parts:
            if self._is_attachment(part):
                size, _ = self._part_bytes(message_id, int(part["id"]), content=False)
                attachments.append(
                    Attachment(
                        attachment_id=part["id"],
                        filename=part.get("filename"),
                        mime_type=part.get("content-type", "application/octet-stream"),
                        size_bytes=size,
                    )
                )
        return attachments

    def attachment(
        self, message_id: str, attachment_id: int, offset: int = 0
    ) -> AttachmentContent | None:
        part = self.attachment_part(message_id, attachment_id)
        if part is None:
            return None
        size, data = self._part_bytes(message_id, attachment_id, content=True, offset=offset)
        next_offset = offset + len(data) if offset + len(data) < size else None
        return AttachmentContent(
            attachment_id=attachment_id,
            filename=part.get("filename"),
            mime_type=part.get("content-type", "application/octet-stream"),
            size_bytes=size,
            content_base64=base64.b64encode(data).decode("ascii"),
            offset=offset,
            next_offset=next_offset,
        )

    def message_html(self, message_id: str) -> HtmlMessage | None:
        parts = self._message_parts(message_id)
        if parts is None:
            return None
        html_parts = [
            p["content"]
            for p in parts
            if p.get("content-type", "").lower() == "text/html"
            and isinstance(p.get("content"), str)
            and not self._is_attachment(p)
        ]
        return HtmlMessage(message_id=message_id, html_parts=html_parts)

    def thread_messages(self, thread_id: str) -> list[Message]:
        """All messages in a thread, oldest first."""
        messages = self._show(f"thread:{thread_id}", entire_thread=True)
        for message in messages:
            message.thread_id = thread_id
        return messages

    def message(self, message_id: str) -> Message | None:
        messages = self._show(f"id:{message_id}", entire_thread=False)
        if not messages:
            return None
        message = messages[0]
        # notmuch show doesn't include the thread id; look it up separately
        threads = self._run_json(
            "search", "--output=threads", "--format=json", "--", f"id:{message_id}"
        )
        if threads:
            message.thread_id = threads[0].removeprefix("thread:")
        return message

    def _show(self, query: str, entire_thread: bool) -> list[Message]:
        threads = self._run_json(
            "show",
            "--format=json",
            "--include-html",
            f"--entire-thread={'true' if entire_thread else 'false'}",
            "--",
            self._with_excludes(query),
        )
        messages: list[Message] = []
        for thread in threads:
            _walk_message_forest(thread, depth=0, out=messages)
        # entire-thread output includes thread context beyond the query match,
        # so excluded-tag messages must also be filtered here
        messages = [m for m in messages if not self._is_excluded(m)]
        messages.sort(key=lambda m: m.date)
        return messages


def _walk_message_forest(pairs: list[Any], depth: int, out: list[Message]) -> None:
    """notmuch show emits each thread as a forest of [message, replies] pairs."""
    for msg, replies in pairs:
        if msg:  # null for messages excluded from the output
            out.append(_parse_message(msg, depth))
        _walk_message_forest(replies, depth + 1, out)


def _parse_message(msg: dict[str, Any], depth: int) -> Message:
    headers = msg.get("headers", {})
    plain: list[str] = []
    html_parts: list[str] = []
    attachments: list[str] = []
    _walk_body_parts(msg.get("body", []), plain, html_parts, attachments)
    plain_body = "\n".join(plain).strip()
    body = plain_body if plain_body else _strip_html("\n".join(html_parts)).strip()
    return Message(
        message_id=msg["id"],
        thread_id=msg.get("thread", ""),
        subject=headers.get("Subject", "") or "(no subject)",
        sender=headers.get("From", ""),
        to=headers.get("To"),
        cc=headers.get("Cc"),
        date=headers.get("Date", ""),
        tags=msg.get("tags", []),
        depth=depth,
        body=body,
        attachments=attachments,
    )


def _walk_body_parts(
    parts: list[Any],
    plain: list[str],
    html_parts: list[str],
    attachments: list[str],
) -> None:
    for part in parts:
        ctype = part.get("content-type", "").lower()
        content: Any = part.get("content")
        if part.get("content-disposition") == "attachment" or (
            part.get("filename") and not ctype.startswith("text/")
        ):
            attachments.append(part.get("filename") or f"({ctype})")
        elif ctype.startswith("multipart/") and isinstance(content, list):
            _walk_body_parts(cast(list[Any], content), plain, html_parts, attachments)
        elif ctype == "message/rfc822" and isinstance(content, list):
            for sub in cast(list[dict[str, Any]], content):
                _walk_body_parts(sub.get("body", []), plain, html_parts, attachments)
        elif ctype == "text/plain" and isinstance(content, str):
            plain.append(content)
        elif ctype == "text/html" and isinstance(content, str):
            html_parts.append(content)


_HTML_DROP = re.compile(r"<(script|style)\b.*?</\1\s*>", re.IGNORECASE | re.DOTALL)
_HTML_TAG = re.compile(r"<[^>]+>")
_BLANK_LINES = re.compile(r"\n\s*\n+")


def _strip_html(markup: str) -> str:
    text = _HTML_DROP.sub("", markup)
    text = _HTML_TAG.sub(" ", text)
    text = html.unescape(text)
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    return _BLANK_LINES.sub("\n\n", "\n".join(lines)).strip()
