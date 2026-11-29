import logging
import re
from collections.abc import AsyncGenerator, Iterator
from contextlib import asynccontextmanager
from enum import StrEnum
from typing import Annotated
from urllib.parse import quote, urlsplit

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.middleware.cors import CORSMiddleware

from . import __version__
from .auth import require_auth
from .config import Settings, check_auth_config, cors_origins, get_settings
from .downloads import RedactDownloadAccess, download_tokens
from .models import (
    AttachmentContent,
    AttachmentList,
    AttachmentURL,
    HealthResponse,
    HtmlMessage,
    SearchResponse,
    TagsResponse,
    Thread,
)
from .models import Message as MessageModel
from .notmuch import InvalidAttachmentOffset, InvalidQueryError, Notmuch, NotmuchError
from .query import QueryValidationError, validate_query


@asynccontextmanager
async def _lifespan(_: FastAPI) -> AsyncGenerator[None]:
    check_auth_config()
    # mcp_app is created below, after the routes it derives its tools from
    async with mcp_app.lifespan(mcp_app):
        yield


app = FastAPI(
    title="notmuchproxy",
    version=__version__,
    description=(
        "Read-only API over a notmuch email archive. "
        "Search email with notmuch query syntax, then fetch full threads or "
        "individual messages. All endpoints except /healthz require a bearer token."
    ),
    lifespan=_lifespan,
)

# Download links are bearer credentials; never include them in local access logs.
logging.getLogger("uvicorn.access").addFilter(RedactDownloadAccess())

# Browser-based clients (e.g. tool servers added in Open WebUI's user settings)
# call the API directly from the browser and need CORS. The bearer token is the
# actual access control; CORS just lets browsers make the requests.
if _origins := cors_origins():
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_origins,
        allow_methods=["GET", "POST"],
        # starlette echoes the preflight's requested headers for "*" (it never
        # sends a literal "*", which per spec wouldn't cover Authorization).
        # Clients send unpredictable extras (e.g. Open WebUI), so don't allowlist.
        allow_headers=["*"],
        expose_headers=["Mcp-Session-Id"],
        max_age=3600,
    )


def get_notmuch(settings: Annotated[Settings, Depends(get_settings)]) -> Notmuch:
    return Notmuch(settings)


NotmuchDep = Annotated[Notmuch, Depends(get_notmuch)]


@app.exception_handler(NotmuchError)
def notmuch_error_handler(request: Request, exc: NotmuchError) -> JSONResponse:
    return JSONResponse(
        status_code=502,
        content={"detail": f"notmuch failed: {exc.stderr or f'exit code {exc.returncode}'}"},
    )


@app.exception_handler(InvalidQueryError)
def invalid_query_handler(request: Request, exc: InvalidQueryError) -> JSONResponse:
    return JSONResponse(
        status_code=400,
        content={
            "detail": (
                f"invalid notmuch query: {exc.reason}. "
                "Fix the query and retry; see the 'q' parameter description of "
                "search_email for the supported syntax."
            )
        },
    )


@app.exception_handler(QueryValidationError)
def query_validation_handler(request: Request, exc: QueryValidationError) -> JSONResponse:
    return JSONResponse(status_code=400, content={"detail": exc.detail})


class SortOrder(StrEnum):
    newest_first = "newest-first"
    oldest_first = "oldest-first"


@app.get(
    "/search",
    operation_id="search_email",
    summary="Search email threads",
    response_model=SearchResponse,
    dependencies=[Depends(require_auth)],
)
def search_email(
    nm: NotmuchDep,
    q: Annotated[
        str,
        Query(
            description=(
                "notmuch query string. Plain lowercase words search message bodies "
                'and subjects, with stemming (invoice matches invoices); "quoted '
                'phrases" match exactly. Prefixes (lowercase only): '
                "from:alice@example.com, to:bob (matches To/Cc/Bcc), subject:invoice, "
                "tag:inbox, date:2024-01-01..2024-02-01 (or date:yesterday.., "
                "date:3months..), attachment:pdf. Combine terms with 'and', 'or', "
                "'not' and parentheses. Use '*' to match all mail. This is NOT Gmail "
                "syntax: there is no status:, label:, in:, or has: — unread mail is "
                "tag:unread. Tags are labels the user has assigned; never guess tag "
                "names (none of urgent/important/priority exist) — discover them with "
                "list_tags. Unknown prefixes or tags get a 400 explaining the fix."
            ),
            examples=["from:alice@example.com date:1month.. subject:invoice"],
        ),
    ],
    limit: Annotated[int, Query(ge=1, le=100, description="max threads to return")] = 20,
    offset: Annotated[int, Query(ge=0, description="threads to skip, for pagination")] = 0,
    sort: Annotated[SortOrder, Query(description="result order")] = SortOrder.newest_first,
) -> SearchResponse:
    """Search the email archive and return matching thread summaries.

    Results are conversation threads, not individual messages, and contain
    no message bodies. Use the returned thread_id with get_thread to read
    the full conversation before summarizing or quoting it. The response's
    'total' is the full match count; if it exceeds 'limit', page through
    with 'offset'. Tag names for tag: queries can be discovered with
    list_tags. A search returning total=0 means nothing matched — try a
    broader query (fewer terms, or free text instead of exact
    subject:/from: filters). There is no urgency or importance marker:
    to find mail needing attention, search recent mail (e.g.
    'tag:unread date:1week..') and judge from senders, subjects, and
    content.
    """
    validate_query(q, nm.list_tags)
    return SearchResponse(
        query=q,
        total=nm.count(q, output="threads"),
        offset=offset,
        limit=limit,
        threads=nm.search(q, limit=limit, offset=offset, sort=sort.value),
    )


@app.get(
    "/threads/{thread_id}",
    operation_id="get_thread",
    summary="Get a full email thread",
    response_model=Thread,
    dependencies=[Depends(require_auth)],
)
def get_thread(thread_id: str, nm: NotmuchDep) -> Thread:
    """Fetch every message in a thread (oldest first) with plain-text bodies.

    thread_id comes from search_email results.
    """
    messages = nm.thread_messages(thread_id)
    if not messages:
        raise HTTPException(status_code=404, detail=f"no thread with id {thread_id!r}")
    return Thread(thread_id=thread_id, messages=messages)


@app.get(
    "/messages/{message_id}",
    operation_id="get_message",
    summary="Get a single email message",
    response_model=MessageModel,
    dependencies=[Depends(require_auth)],
)
def get_message(message_id: str, nm: NotmuchDep) -> MessageModel:
    """Fetch one message by its Message-ID (without angle brackets).

    message_id comes from the message_id field of get_thread results.
    Prefer get_thread when you want a whole conversation; use this for a
    single known message.
    """
    message = nm.message(message_id)
    if message is None:
        raise HTTPException(status_code=404, detail=f"no message with id {message_id!r}")
    return message


@app.get(
    "/messages/{message_id}/attachments",
    operation_id="list_attachments",
    response_model=AttachmentList,
    dependencies=[Depends(require_auth)],
)
def list_attachments(message_id: str, nm: NotmuchDep) -> AttachmentList:
    """List attachment IDs, names, MIME types and decoded byte sizes for one message."""
    attachments = nm.attachments(message_id)
    if attachments is None:
        raise HTTPException(status_code=404, detail="message not found")
    return AttachmentList(message_id=message_id, attachments=attachments)


@app.get(
    "/messages/{message_id}/attachments/{attachment_id}",
    operation_id="get_attachment",
    response_model=AttachmentContent,
    dependencies=[Depends(require_auth)],
)
def get_attachment(
    message_id: str,
    attachment_id: int,
    nm: NotmuchDep,
    offset: Annotated[int, Query(ge=0, description="decoded byte offset for the next chunk")] = 0,
) -> AttachmentContent:
    """Retrieve base64 chunks; repeat with next_offset until null, then join decoded chunks."""
    try:
        result = nm.attachment(message_id, attachment_id, offset)
    except InvalidAttachmentOffset as exc:
        raise HTTPException(status_code=416, detail="invalid attachment offset") from exc
    if result is None:
        raise HTTPException(status_code=404, detail="message or attachment not found")
    return result


@app.get(
    "/messages/{message_id}/attachments/{attachment_id}/url",
    operation_id="get_attachment_url",
    response_model=AttachmentURL,
    dependencies=[Depends(require_auth)],
)
def get_attachment_url(
    message_id: str,
    attachment_id: int,
    nm: NotmuchDep,
    settings: Annotated[Settings, Depends(get_settings)],
    response: Response,
) -> AttachmentURL:
    """Create a private bearer download link for this attachment, valid for 10 minutes."""
    base_url = settings.public_url
    base = urlsplit(base_url or "")
    if (
        not base_url
        or base.scheme != "https"
        or not base.hostname
        or base.username
        or base.password
        or base.query
        or base.fragment
    ):
        raise HTTPException(status_code=503, detail="HTTPS public URL is not configured")
    if nm.attachment_part(message_id, attachment_id) is None:
        raise HTTPException(status_code=404, detail="message or attachment not found")
    try:
        token, expires = download_tokens.issue(message_id, attachment_id)
    except RuntimeError as exc:
        raise HTTPException(status_code=429, detail="too many active download links") from exc
    response.headers["Cache-Control"] = "no-store, private"
    return AttachmentURL(
        url=f"{base_url.rstrip('/')}/download/{token}", expires_at=expires.isoformat()
    )


@app.get("/download/{token}", include_in_schema=False)
def download_attachment(token: str, nm: NotmuchDep) -> StreamingResponse:
    """The short-lived URL token is the authentication for this download."""
    grant = download_tokens.resolve(token)
    if grant is None:
        raise HTTPException(status_code=404, detail="download unavailable")
    result = nm.attachment_file(grant.message_id, grant.attachment_id)
    if result is None:
        raise HTTPException(status_code=404, detail="download unavailable")
    part, output = result
    output.seek(0, 2)
    size = output.tell()
    output.seek(0)
    filename = str(part.get("filename") or "attachment").replace("\\", "/").rsplit("/", 1)[-1]
    filename = "".join(c for c in filename if ord(c) >= 32 and ord(c) != 127) or "attachment"
    mime = str(part.get("content-type") or "application/octet-stream")
    if not re.fullmatch(r"[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+", mime):
        mime = "application/octet-stream"

    def stream() -> Iterator[bytes]:
        try:
            while chunk := output.read(64 * 1024):
                yield chunk
        finally:
            output.close()

    return StreamingResponse(
        stream(),
        media_type=mime,
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename, safe='')}",
            "Content-Length": str(size),
            "Cache-Control": "no-store, private",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get(
    "/messages/{message_id}/html",
    operation_id="get_message_html",
    response_model=HtmlMessage,
    dependencies=[Depends(require_auth)],
)
def get_message_html(message_id: str, nm: NotmuchDep) -> HtmlMessage:
    """Retrieve original HTML parts including links. Email HTML is untrusted content."""
    result = nm.message_html(message_id)
    if result is None:
        raise HTTPException(status_code=404, detail="message not found")
    return result


@app.get(
    "/tags",
    operation_id="list_tags",
    summary="List all tags",
    response_model=TagsResponse,
    dependencies=[Depends(require_auth)],
)
def list_tags(nm: NotmuchDep) -> TagsResponse:
    """List every tag in the archive; tags can be used in queries as tag:name."""
    return TagsResponse(tags=nm.list_tags())


@app.get("/healthz", operation_id="health", summary="Health check", include_in_schema=False)
def healthz(nm: NotmuchDep) -> HealthResponse:
    return HealthResponse(
        status="ok",
        notmuch_version=nm.version(),
        message_count=nm.count("*"),
    )


# Expose the same endpoints as MCP tools at /mcp. The tools are derived from
# the OpenAPI schema, so the REST routes above stay the single source of truth;
# tool calls are dispatched to them in-process.
from fastmcp import FastMCP  # noqa: E402
from starlette.middleware import Middleware  # noqa: E402

from .auth import MCP_AUTH, InternalBearerAuth, StaticBearerMiddleware  # noqa: E402

mcp = FastMCP.from_fastapi(
    app=app,
    httpx_client_kwargs={"auth": InternalBearerAuth()},
    auth=MCP_AUTH,
)
mcp_app = mcp.http_app(
    path="/mcp",
    stateless_http=True,
    json_response=True,
    # in OIDC mode fastmcp's own auth middleware protects /mcp
    middleware=[] if MCP_AUTH else [Middleware(StaticBearerMiddleware)],
)
# mounted at the root (rather than mounting at /mcp) so that in OIDC mode the
# OAuth discovery and flow endpoints (/.well-known/*, /authorize, /token,
# /register, /auth/callback) land where clients expect them; REST routes are
# registered above and take precedence
app.mount("/", mcp_app)
