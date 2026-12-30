"""Sans-I/O HTTP types, transport protocols, and shared helpers."""

from __future__ import annotations

import asyncio
import email.utils
import http
import mimetypes
import os
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Collection,
    Iterable,
    Iterator,
    Mapping,
)
from contextlib import AbstractAsyncContextManager, AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, TypeVar

from unearth.link import Link
from unearth.utils import parse_netloc

DEFAULT_MAX_RETRIES = 5
DEFAULT_SECURE_ORIGINS: list[tuple[str, str, str]] = [
    ("https", "*", "*"),
    ("wss", "*", "*"),
    ("*", "localhost", "*"),
    ("*", "127.0.0.0/8", "*"),
    ("*", "::1/128", "*"),
    ("file", "*", "*"),
]


_T = TypeVar("_T")


async def await_uninterruptible(awaitable: Awaitable[_T]) -> _T:
    """Await ``awaitable`` to completion even if the current task is cancelled.

    Used for bounded cleanup operations and draining worker-thread filesystem
    or subprocess calls so resources are not released or mutated after
    ``CancelledError`` propagates out.
    """
    task: asyncio.Task[_T] = asyncio.ensure_future(awaitable)
    done = asyncio.Event()
    task.add_done_callback(lambda _t: done.set())
    cancelled: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await done.wait()
        except asyncio.CancelledError as exc:
            cancelled = exc
    if cancelled is not None:
        if not task.cancelled():
            task.exception()
        raise cancelled
    return task.result()


def iter_secure_origins(
    trusted_host_ports: Iterable[tuple[str, int | None]],
) -> Iterable[tuple[str, str, str]]:
    """Yield default secure origins followed by trusted (host, port) entries."""
    yield from DEFAULT_SECURE_ORIGINS
    for host, port in trusted_host_ports:
        yield ("*", host, "*" if port is None else str(port))


def parse_trusted_hosts(trusted_hosts: Iterable[str]) -> set[tuple[str, int | None]]:
    """Parse trusted host strings into ``(hostname, port)`` tuples."""
    return {parse_netloc(host) for host in trusted_hosts}


def get_header(
    headers: Mapping[str, str], name: str, default: str | None = None
) -> str | None:
    """Case-insensitive HTTP header lookup compatible with plain ``dict`` mappings."""
    if name in headers:
        return headers[name]
    target = name.lower()
    if target in headers:
        return headers[target]
    for key, value in headers.items():
        if key.lower() == target:
            return value
    return default


@dataclass(frozen=True)
class HTTPRequest:
    """Transport-agnostic HTTP request descriptor."""

    method: str
    url: str
    headers: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class LocalFileResponse:
    """Transport-agnostic representation of a ``file://`` response."""

    status_code: int
    headers: dict[str, str] = field(default_factory=dict)
    path: Path | None = None
    body: bytes = b""
    reason: str = ""


def make_local_file_headers(path: Path, size: int, mtime: float) -> dict[str, str]:
    """Pure sans-I/O builder for HTTP headers describing a local file."""
    modified = email.utils.formatdate(mtime, usegmt=True)
    content_type = mimetypes.guess_type(path)[0] or "text/plain"
    return {
        "Content-Type": content_type,
        "Content-Length": str(size),
        "Last-Modified": modified,
    }


def build_local_file_response(
    method: str,
    url: str,
    *,
    allowed_methods: Collection[str] | None = ("GET", "HEAD"),
) -> LocalFileResponse:
    """Inspect a ``file://`` URL on disk and return a response descriptor.

    Note: This helper performs synchronous ``os.stat`` filesystem I/O. Async
    transports must offload it to a worker thread (e.g. ``asyncio.to_thread``).

    ``HEAD`` requests return file metadata headers with ``path=None`` and an
    empty body so transports do not open or stream the file body.

    Args:
        method: HTTP method (e.g. ``"GET"`` or ``"HEAD"``).
        url: The ``file://`` URL to inspect.
        allowed_methods: Allowed uppercase HTTP methods (defaults to
            ``("GET", "HEAD")``), or ``None`` to allow any method (used by the
            legacy ``requests`` adapter).
    """
    upper_method = method.upper()
    if allowed_methods is not None and upper_method not in allowed_methods:
        return LocalFileResponse(status_code=405, reason="Method Not Allowed")

    path = Link(url).file_path
    try:
        stats = os.stat(path)
    except OSError as exc:
        reason = type(exc).__name__
        return LocalFileResponse(
            status_code=404,
            body=b"" if upper_method == "HEAD" else f"{reason}: {exc}".encode(),
            reason=reason,
        )

    return LocalFileResponse(
        status_code=200,
        headers=make_local_file_headers(path, stats.st_size, stats.st_mtime),
        path=None if upper_method == "HEAD" else path,
        reason="OK",
    )


class ResponseStatusLike(Protocol):
    """Minimal read-only response metadata needed by shared sans-I/O helpers."""

    @property
    def status_code(self) -> int: ...

    @property
    def headers(self) -> Mapping[str, str]: ...


def get_response_reason(resp: ResponseStatusLike) -> str:
    """Extract a decoded reason phrase from any sync or async response.

    Supports ``reason`` (requests/aiohttp), ``reason_phrase`` (httpx/httpx2),
    and falls back to the standard HTTP reason phrase for ``resp.status_code``.
    """
    reason: object = None
    if hasattr(resp, "reason"):
        reason = resp.reason
    elif hasattr(resp, "reason_phrase"):
        reason = resp.reason_phrase

    if isinstance(reason, bytes):
        try:
            decoded = reason.decode("utf-8")
        except UnicodeDecodeError:
            decoded = reason.decode("iso-8859-1")
        if decoded:
            return decoded
    elif reason is not None:
        text = str(reason)
        if text:
            return text

    try:
        return http.HTTPStatus(resp.status_code).phrase
    except ValueError:
        return ""


class Response(Protocol):
    @property
    def status_code(self) -> int: ...

    @property
    def headers(self) -> Mapping[str, str]: ...

    @property
    def encoding(self) -> str | None: ...

    @property
    def url(self) -> object: ...

    @property
    def content(self) -> bytes: ...

    def json(self) -> Any: ...

    def iter_bytes(self, chunk_size: int | None = None) -> Iterator[bytes]: ...

    @property
    def reason_phrase(self) -> str: ...

    def raise_for_status(self) -> Any: ...


class Fetcher(Protocol):
    def get(
        self, url: str, *, headers: Mapping[str, str] | None = None
    ) -> Response: ...

    def head(
        self, url: str, *, headers: Mapping[str, str] | None = None
    ) -> Response: ...

    def get_stream(
        self, url: str, *, headers: Mapping[str, str] | None = None
    ) -> AbstractContextManager[Response]: ...

    def __hash__(self) -> int: ...

    def iter_secure_origins(self) -> Iterable[tuple[str, str, str]]: ...


class AsyncResponse(Protocol):
    """Protocol for a fully buffered, already-released async HTTP response.

    Returned by :meth:`AsyncFetcher.get` and :meth:`AsyncFetcher.head`.

    Ownership contract:
        Implementations MUST read any response body needed for ``content`` and
        release the underlying network connection before returning an
        ``AsyncResponse``. Callers do not close ``AsyncResponse`` instances
        when rejecting status codes or unsupported ``Content-Type`` headers.

    Header & metadata notes:
        * ``headers`` may be any ``Mapping[str, str]`` (including a plain
          ``dict``); ``unearth`` looks up header names case-insensitively.
        * ``url`` should be the final (post-redirect) URL as a ``str`` or any
          object whose ``str(url)`` yields the URL string.
        * Optional ``reason_phrase`` or ``reason`` attributes are used for
          diagnostic messages if present; otherwise the standard HTTP status
          phrase is used.
    """

    @property
    def status_code(self) -> int: ...

    @property
    def headers(self) -> Mapping[str, str]: ...

    @property
    def encoding(self) -> str | None: ...

    @property
    def url(self) -> object: ...

    @property
    def content(self) -> bytes: ...


class AsyncStreamResponse(Protocol):
    """Protocol for a streaming async HTTP response.

    Yielded by :meth:`AsyncFetcher.get_stream`.

    Ownership contract:
        The async context manager returned by :meth:`AsyncFetcher.get_stream`
        owns the underlying response/connection and MUST close or release it on
        normal exit, exceptions, and task cancellation.
    """

    @property
    def status_code(self) -> int: ...

    @property
    def headers(self) -> Mapping[str, str]: ...

    def aiter_bytes(self, chunk_size: int | None = None) -> AsyncIterator[bytes]: ...


class AsyncFetcher(Protocol):
    """Protocol for an async HTTP fetcher.

    Implement ``get``, ``head``, ``get_stream``, and ``iter_secure_origins`` to
    plug any async HTTP library (such as ``httpx2``, ``httpx``, ``aiohttp``, or
    a custom client) into :class:`~unearth.AsyncPackageFinder`.

    Contract summary:
        * ``get()`` and ``head()`` return fully buffered, already-released
          :class:`AsyncResponse` objects (with redirects followed as configured
          by the client).
        * ``get_stream()`` returns an async context manager yielding an
          :class:`AsyncStreamResponse` and guarantees connection cleanup on
          exit.
        * ``iter_secure_origins()`` yields ``(scheme, host, port)`` tuples
          describing trusted origins (use :func:`iter_secure_origins` and
          :func:`parse_trusted_hosts` to follow ``unearth`` defaults).
    """

    async def get(
        self, url: str, *, headers: Mapping[str, str] | None = None
    ) -> AsyncResponse: ...

    async def head(
        self, url: str, *, headers: Mapping[str, str] | None = None
    ) -> AsyncResponse: ...

    def get_stream(
        self, url: str, *, headers: Mapping[str, str] | None = None
    ) -> AbstractAsyncContextManager[AsyncStreamResponse]: ...

    def iter_secure_origins(self) -> Iterable[tuple[str, str, str]]: ...
