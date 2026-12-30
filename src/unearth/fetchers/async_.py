from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx2
from httpx2._config import DEFAULT_LIMITS

from unearth.fetchers._httpx2 import prepare_trusted_hosts
from unearth.fetchers.base import (
    await_uninterruptible,
    build_local_file_response,
    iter_secure_origins,
)

if TYPE_CHECKING:
    import ssl

    from httpx2._types import CertTypes, TimeoutTypes

    VerifyTypes = ssl.SSLContext | bool | str


class AsyncFileByteStream(httpx2.AsyncByteStream):
    """Async byte stream reading a local file without blocking the event loop.

    All file open, read, and close operations execute on worker threads under a
    shared lock so task cancellation mid-open or mid-read cannot leak file
    descriptors or race with ``aclose()``.
    """

    def __init__(self, path: Path, chunk_size: int = 8192) -> None:
        self._path = path
        self._chunk_size = chunk_size
        self._file: Any = None
        self._lock = threading.Lock()
        self._closed = threading.Event()
        self._in_flight: asyncio.Task[Any] | None = None
        self._close_task: asyncio.Task[None] | None = None

    def _open_sync(self) -> bool:
        with self._lock:
            if self._closed.is_set():
                return False
            f = self._path.open("rb")
            if self._closed.is_set():
                f.close()
                return False
            self._file = f
            return True

    def _read_sync(self) -> bytes:
        with self._lock:
            if self._closed.is_set() or self._file is None:
                return b""
            return self._file.read(self._chunk_size)

    def _close_sync(self) -> None:
        with self._lock:
            self._closed.set()
            file, self._file = self._file, None
            if file is not None:
                file.close()

    async def _run_worker(self, func: Any) -> Any:
        task: asyncio.Task[Any] = asyncio.ensure_future(asyncio.to_thread(func))
        self._in_flight = task
        done = asyncio.Event()
        task.add_done_callback(lambda _t: done.set())
        retrieved = False
        try:
            if not task.done():
                await done.wait()
            retrieved = True
            return task.result()
        finally:
            if task.done():
                if not retrieved and not task.cancelled():
                    task.exception()
                if self._in_flight is task:
                    self._in_flight = None

    async def __aiter__(self) -> AsyncIterator[bytes]:
        try:
            opened = await self._run_worker(self._open_sync)
            if not opened:
                return
            while not self._closed.is_set():
                chunk = await self._run_worker(self._read_sync)
                if not chunk:
                    break
                yield chunk
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        self._closed.set()
        if self._close_task is None:
            in_flight, self._in_flight = self._in_flight, None

            async def _finish() -> None:
                if in_flight is not None:
                    with contextlib.suppress(BaseException):
                        await in_flight
                await asyncio.to_thread(self._close_sync)

            self._close_task = asyncio.ensure_future(_finish())
        await await_uninterruptible(self._close_task)


class AsyncLocalFSTransport(httpx2.AsyncBaseTransport):
    """Async httpx2 transport serving ``file://`` URLs."""

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        spec = await asyncio.to_thread(
            build_local_file_response, request.method, str(request.url)
        )
        if spec.path is not None:
            return httpx2.Response(
                status_code=spec.status_code,
                headers=spec.headers,
                stream=AsyncFileByteStream(spec.path),
            )
        return httpx2.Response(
            status_code=spec.status_code,
            headers=spec.headers,
            stream=httpx2.ByteStream(spec.body),
        )


class AsyncPyPIClient(httpx2.AsyncClient):
    """
    An :class:`httpx2.AsyncClient` subclass that supports ``file://`` URLs and
    trusted hosts configuration.

    Args:
        trusted_hosts: A list of trusted hosts. If a host is trusted, the client
            will not verify the SSL certificate.
        \\**kwargs: Additional keyword arguments passed to
            :class:`httpx2.AsyncClient`.
    """

    def __init__(
        self,
        *,
        trusted_hosts: Iterable[str] = (),
        verify: VerifyTypes = True,
        cert: CertTypes | None = None,
        http1: bool = True,
        http2: bool = False,
        limits: httpx2.Limits = DEFAULT_LIMITS,
        trust_env: bool = True,
        timeout: TimeoutTypes = 10.0,
        **kwargs: Any,
    ) -> None:
        hosts, self._trusted_host_ports = prepare_trusted_hosts(trusted_hosts)
        insecure_transport = httpx2.AsyncHTTPTransport(
            verify=False,
            cert=cert,
            http1=http1,
            http2=http2,
            limits=limits,
            trust_env=trust_env,
        )

        mounts: dict[str, httpx2.AsyncBaseTransport] = {
            "file://": AsyncLocalFSTransport()
        }
        for host in hosts:
            mounts[f"all://{host}"] = insecure_transport

        mounts.update(kwargs.pop("mounts", {}))

        super().__init__(
            verify=verify,
            cert=cert,
            http1=http1,
            http2=http2,
            limits=limits,
            trust_env=trust_env,
            timeout=timeout,
            mounts=mounts,
            **kwargs,
        )

    def get_stream(
        self, url: str, *, headers: Mapping[str, str] | None = None
    ) -> AbstractAsyncContextManager[httpx2.Response]:
        return self.stream("GET", url, headers=headers)

    def iter_secure_origins(self) -> Iterable[tuple[str, str, str]]:
        return iter_secure_origins(self._trusted_host_ports)
