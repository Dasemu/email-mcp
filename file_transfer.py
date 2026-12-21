"""MCP file transfers (experimental extension ``io.modelcontextprotocol/files``).

Uploads: a tool with a file argument is called twice. The first call carries the file's
metadata only; the tool answers with an upload target (``input_required`` result), the
client PUTs the bytes there, and the second call (same arguments + ``requestState``) runs
the tool on the staged file. Downloads: a tool lists a target in its result ``_meta`` and
the client GETs the bytes.

Targets are capability URLs ``$MCP_PUBLIC_URL/files/<random id>`` with ``credentials: "omit"``;
remote-mcp-manager forwards exactly that path to this process. Stdlib + the mcp 2.x SDK only.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mcp.server.extension import Extension
from mcp_types import CallToolResult, InputRequiredResult, TextContent
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response

FILES = "io.modelcontextprotocol/files"
MAX_DOWNLOADS = 10
UPLOAD_TTL_SECONDS = 3600
DOWNLOAD_TTL_SECONDS = 3600


class FileTransferError(Exception):
    """A user-facing refusal (becomes an ``isError`` tool result)."""


class FilesExtension(Extension):
    identifier = FILES

    def __init__(self, uploads: bool = True) -> None:
        self._uploads = uploads

    def settings(self) -> dict[str, Any]:
        return {"upload": {}} if self._uploads else {}


def public_base_url() -> str:
    return (os.environ.get("MCP_PUBLIC_URL") or os.environ.get("PUBLIC_BASE_URL") or "").rstrip("/")


def file_schema(accept: list[str] | None = None, max_size: int | None = None, description: str = "") -> dict[str, Any]:
    """The JSON schema of one file argument, as the extension requires it."""
    marker: dict[str, Any] = {}
    if accept:
        marker["accept"] = accept
    if max_size:
        marker["maxSize"] = max_size
    schema: dict[str, Any] = {
        "type": "object",
        "x-mcp-file": marker,
        "properties": {
            "id": {"type": "string", "minLength": 1, "maxLength": 128},
            "name": {"type": "string"},
            "mimeType": {"type": "string"},
            "size": {"type": "integer", "minimum": 0},
            "digest": {
                "type": "object",
                "properties": {"algorithm": {"const": "sha-256"}, "value": {"type": "string"}},
                "required": ["algorithm", "value"],
            },
        },
        "required": ["id", "mimeType", "size"],
    }
    if description:
        schema["description"] = description
    return schema


def mark_file_argument(mcp: Any, tool_name: str, argument: str, **schema_args: Any) -> None:
    """Replace the generated schema of ``argument`` (declare it as ``dict``) by the file schema."""
    tool = mcp._tool_manager.get_tool(tool_name)
    tool.parameters["properties"][argument] = file_schema(**schema_args)
    tool.parameters.pop("$defs", None) if not tool.parameters.get("$defs") else None


def declared(ctx: Any, direction: str) -> bool:
    """True when this very call declares ``upload`` or ``download`` support."""
    try:
        extensions = ctx.client_capabilities.extensions or {}
    except Exception:
        return False
    settings = extensions.get(FILES)
    if not isinstance(settings, dict) or "revision" in settings:
        return False
    return isinstance(settings.get(direction), dict)


def _b64url_sha256(data: bytes) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()


@dataclass
class _Upload:
    path: Path
    size: int | None  # None: link-based upload, any size up to max_size
    tool: str
    arguments: str
    digest: str | None
    expires: float
    received: bool = False
    used: bool = False
    max_size: int | None = None


@dataclass
class _Download:
    path: Path
    mime_type: str
    expires: float
    delete_after: bool = False


@dataclass
class FileStore:
    directory: Path = field(default_factory=lambda: Path(os.environ.get("FILE_STAGING_DIR") or Path(tempfile.gettempdir()) / "mcp-files"))
    uploads: dict[str, _Upload] = field(default_factory=dict)
    downloads: dict[str, _Download] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def __post_init__(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)

    # -- housekeeping -------------------------------------------------------------------
    def purge(self) -> None:
        now = time.time()
        with self.lock:
            for table in (self.uploads, self.downloads):
                for key in [k for k, v in table.items() if v.expires < now]:
                    item = table.pop(key)
                    if getattr(item, "delete_after", True):
                        item.path.unlink(missing_ok=True)

    # -- uploads ------------------------------------------------------------------------
    def request_upload(self, ctx: Any, tool: str, arguments: dict[str, Any], argument: str = "file",
                       accept: list[str] | None = None, max_size: int | None = None) -> InputRequiredResult | None:
        """First call of an upload. Returns the ``input_required`` result, or ``None`` when no
        bytes are needed (empty file). Raises ``FileTransferError`` when the file is refused."""
        self.purge()
        file = arguments.get(argument)
        if not isinstance(file, dict) or "size" not in file:
            raise FileTransferError(f"'{argument}' must be a file argument")
        if file.get("data") is not None:
            raise FileTransferError("This tool does not take file data in the call itself.")
        size = file["size"]
        if not isinstance(size, int) or size < 0:
            raise FileTransferError("Invalid file size.")
        if max_size and size > max_size:
            raise FileTransferError(f"The file is larger than the {max_size} byte limit.")
        if accept and file.get("mimeType") not in accept and file.get("mimeType") != "application/octet-stream":
            raise FileTransferError(f"Accepted file types: {', '.join(accept)}.")
        if size == 0:
            return None
        if not declared(ctx, "upload"):
            raise FileTransferError("This app can't send files to this connector, so the tool didn't run.")
        base = public_base_url()
        if not base:
            raise FileTransferError("MCP_PUBLIC_URL is not configured, so file uploads are unavailable.")
        upload_id = secrets.token_urlsafe(32)
        digest = (file.get("digest") or {}).get("value")
        with self.lock:
            self.uploads[upload_id] = _Upload(
                path=self.directory / f"up-{upload_id}", size=size, tool=tool,
                arguments=json.dumps(arguments, sort_keys=True), digest=digest,
                expires=time.time() + UPLOAD_TTL_SECONDS,
            )
        target = {
            "fileId": file["id"],
            "url": f"{base}/files/{upload_id}",
            "method": "PUT",
            "headers": {"Content-Type": "application/octet-stream"},
            "credentials": "omit",
        }
        return InputRequiredResult(request_state=upload_id, _meta={FILES: {"uploads": [target]}})

    def finish_upload(self, ctx: Any, tool: str, arguments: dict[str, Any]) -> Path:
        """Second call: check the staged bytes and hand over the staged file (use once)."""
        upload_id = ctx.request_state
        with self.lock:
            upload = self.uploads.get(upload_id or "")
            if upload is None or upload.used or upload.expires < time.time():
                raise ValueError("Invalid or expired requestState")
            if upload.tool != tool or upload.arguments != json.dumps(arguments, sort_keys=True):
                raise ValueError("requestState does not match this call")
            upload.used = True
        if not upload.received or not upload.path.exists() or upload.path.stat().st_size != upload.size:
            upload.path.unlink(missing_ok=True)
            raise FileTransferError("The file did not arrive. Try the upload again.")
        if upload.digest and _b64url_sha256(upload.path.read_bytes()) != upload.digest:
            upload.path.unlink(missing_ok=True)
            raise FileTransferError("The file's SHA-256 does not match its digest.")
        return upload.path

    def discard(self, path: Path) -> None:
        path.unlink(missing_ok=True)

    # -- link-based transfers (no extension: the client PUTs/GETs the URL itself, e.g. with curl) ------
    def reserve_upload(self, max_size: int) -> dict[str, Any]:
        """A one-shot upload URL for clients without file transfer support. Returns what to show the caller."""
        self.purge()
        base = public_base_url()
        if not base:
            raise FileTransferError("MCP_PUBLIC_URL is not configured, so upload links are unavailable.")
        upload_id = secrets.token_urlsafe(32)
        with self.lock:
            self.uploads[upload_id] = _Upload(
                path=self.directory / f"up-{upload_id}", size=None, tool="", arguments="", digest=None,
                expires=time.time() + UPLOAD_TTL_SECONDS, max_size=max_size,
            )
        url = f"{base}/files/{upload_id}"
        return {
            "upload_id": upload_id, "upload_url": url, "method": "PUT", "max_bytes": max_size,
            "expires_in_seconds": UPLOAD_TTL_SECONDS,
            "example": f"curl -sf -X PUT --data-binary @FILE '{url}'",
        }

    def take_upload(self, upload_id: str) -> Path:
        """The staged file of a link-based upload (usable once; delete it when done)."""
        with self.lock:
            upload = self.uploads.get(upload_id or "")
            if upload is None or upload.size is not None or upload.used or upload.expires < time.time():
                raise FileTransferError("Unknown, used or expired upload_id. Call create_upload_url again.")
            if not upload.received:
                raise FileTransferError("Nothing was uploaded to that URL yet. PUT the file first.")
            upload.used = True
        return upload.path

    async def handle_put(self, request: Request) -> Response:
        upload_id = request.path_params["file_id"]
        with self.lock:
            upload = self.uploads.get(upload_id)
            if upload is None or upload.received or upload.expires < time.time():
                return JSONResponse({"error": "not_found"}, status_code=404)
            upload.received = False
        declared_length = request.headers.get("content-length")
        limit = upload.size if upload.size is not None else upload.max_size
        if upload.size is not None and declared_length is not None and declared_length != str(upload.size):
            return JSONResponse({"error": "size_mismatch"}, status_code=400)
        if upload.size is None and declared_length is not None and limit is not None and int(declared_length) > limit:
            return JSONResponse({"error": "too_large"}, status_code=413)
        written = 0
        tmp = upload.path.with_suffix(".part")
        try:
            with tmp.open("wb") as handle:
                async for chunk in request.stream():
                    written += len(chunk)
                    if limit is not None and written > limit:
                        raise ValueError("too large")
                    handle.write(chunk)
            if (upload.size is not None and written != upload.size) or written == 0:
                raise ValueError("short")
            os.replace(tmp, upload.path)
        except ValueError:
            tmp.unlink(missing_ok=True)
            return JSONResponse({"error": "size_mismatch"}, status_code=400)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
        with self.lock:
            upload.received = True
        return Response(status_code=200)

    # -- downloads ----------------------------------------------------------------------
    def offer_download(self, ctx: Any, path: Path, name: str, mime_type: str = "application/octet-stream",
                       delete_after: bool = True) -> CallToolResult:
        """Result of a tool that hands one file to the client (copy ``path`` yourself first if it must stay)."""
        if not declared(ctx, "download"):
            return CallToolResult(content=[TextContent(
                type="text", text="No file was delivered: this client did not declare file download support.")])
        base = public_base_url()
        if not base:
            raise FileTransferError("MCP_PUBLIC_URL is not configured, so file downloads are unavailable.")
        self.purge()
        data = path.read_bytes()
        download_id = secrets.token_urlsafe(32)
        with self.lock:
            self.downloads[download_id] = _Download(path=path, mime_type=mime_type,
                                                     expires=time.time() + DOWNLOAD_TTL_SECONDS, delete_after=delete_after)
        target = {
            "name": Path(name).name or "file", "mimeType": mime_type, "size": len(data),
            "digest": {"algorithm": "sha-256", "value": _b64url_sha256(data)},
            "url": f"{base}/files/{download_id}", "credentials": "omit",
        }
        return CallToolResult(
            content=[TextContent(type="text", text=f"Offering {target['name']} for download.")],
            _meta={FILES: {"downloads": [target]}},
        )

    def stage_download_link(self, path: Path, name: str, mime_type: str = "application/octet-stream",
                            delete_after: bool = True) -> dict[str, Any]:
        """A one-hour GET URL for clients without file transfer support (open it or curl it)."""
        base = public_base_url()
        if not base:
            raise FileTransferError("MCP_PUBLIC_URL is not configured, so download links are unavailable.")
        self.purge()
        download_id = secrets.token_urlsafe(32)
        with self.lock:
            self.downloads[download_id] = _Download(path=path, mime_type=mime_type,
                                                     expires=time.time() + DOWNLOAD_TTL_SECONDS, delete_after=delete_after)
        return {"name": Path(name).name or "file", "mime_type": mime_type, "size": path.stat().st_size,
                "download_url": f"{base}/files/{download_id}", "expires_in_seconds": DOWNLOAD_TTL_SECONDS}

    async def handle_get(self, request: Request) -> Response:
        with self.lock:
            item = self.downloads.get(request.path_params["file_id"])
        if item is None or item.expires < time.time() or not item.path.exists():
            return JSONResponse({"error": "not_found"}, status_code=404)
        return FileResponse(item.path, media_type=item.mime_type, headers={"Cache-Control": "private, no-store"})

    # -- wiring -------------------------------------------------------------------------
    def register_routes(self, mcp: Any) -> None:
        @mcp.custom_route("/files/{file_id}", methods=["PUT"])
        async def _put(request: Request) -> Response:
            return await self.handle_put(request)

        @mcp.custom_route("/files/{file_id}", methods=["GET", "HEAD"])
        async def _get(request: Request) -> Response:
            return await self.handle_get(request)


def refusal(message: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=message)], is_error=True)
