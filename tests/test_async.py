"""Tests for async HTTP clients, sans-I/O protocol reuse, and AsyncPackageFinder."""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import hashlib
import logging
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx2
import pytest

from unearth import AsyncPackageFinder, Link, Package, PackageFinder, TargetPython
from unearth.auth import MultiDomainBasicAuth
from unearth.collector import (
    IndexPage,
    LinkCollectError,
    _fetch_page_flow,
    async_collect_links_from_location,
    async_fetch_page,
    collect_links_from_location,
    is_secure_origin,
)
from unearth.errors import HashMismatchError, UnpackError
from unearth.evaluator import async_validate_hashes, validate_hashes
from unearth.fetchers import (
    AsyncFetcher,
    AsyncPyPIClient,
    AsyncResponse,
    AsyncStreamResponse,
    HTTPRequest,
    PyPIClient,
    build_local_file_response,
    iter_secure_origins,
    parse_trusted_hosts,
)
from unearth.fetchers.async_ import AsyncFileByteStream
from unearth.fetchers.legacy import PyPISession
from unearth.preparer import (
    async_download_link,
    async_unpack_link,
    download_link,
)

DEFAULT_INDEX_URL = "https://pypi.org/simple/"


# ---------------------------------------------------------------------------
# Helpers to test multiple async backends against the existing Flask WSGI app
# and an independent pure-asyncio fake transport (no httpx2 dependency).
# ---------------------------------------------------------------------------


class _WSGIAsyncTransport(httpx2.AsyncBaseTransport):
    """Bridge a synchronous WSGI app into an async httpx2 transport for tests."""

    def __init__(self, app: Any) -> None:
        self._sync = httpx2.WSGITransport(app=app)

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        sync_resp = self._sync.handle_request(request)
        sync_resp.read()
        return httpx2.Response(
            status_code=sync_resp.status_code,
            headers=sync_resp.headers,
            stream=httpx2.ByteStream(sync_resp.content),
            request=request,
        )


@dataclass
class _PlainBufferedResponse:
    """Minimal AsyncResponse using a plain dict for headers (no httpx2)."""

    status_code: int
    headers: dict[str, str]
    encoding: str | None
    url: str
    content: bytes
    reason: str = ""


class _TrackedStreamResponse:
    """Minimal AsyncStreamResponse with tracked open/close lifecycle and plain dict headers."""

    def __init__(
        self,
        status_code: int,
        headers: dict[str, str],
        chunks: list[bytes],
        *,
        fail_after_chunks: int | None = None,
        delay_per_chunk: float = 0.0,
        reason: str = "",
    ) -> None:
        self.status_code = status_code
        self.headers = headers
        self.reason = reason
        self._chunks = chunks
        self._fail_after_chunks = fail_after_chunks
        self._delay_per_chunk = delay_per_chunk
        self.closed = False

    async def aiter_bytes(self, chunk_size: int | None = None) -> AsyncIterator[bytes]:
        for idx, chunk in enumerate(self._chunks):
            if self._delay_per_chunk:
                await asyncio.sleep(self._delay_per_chunk)
            else:
                await asyncio.sleep(0)
            if self._fail_after_chunks is not None and idx >= self._fail_after_chunks:
                raise ConnectionError("Simulated stream interruption")
            yield chunk

    def close(self) -> None:
        self.closed = True


@dataclass
class _FakeRoute:
    status_code: int = 200
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""
    chunks: list[bytes] | None = None
    encoding: str | None = "utf-8"
    reason: str = ""
    delay: float = 0.0
    fail_with: Exception | None = None
    fail_after_chunks: int | None = None
    delay_per_chunk: float = 0.0
    final_url: str | None = None


class _IndependentAsyncFetcher:
    """Fully independent async transport (no httpx2) for testing protocol contract.

    Tracks active/closed connections, uses plain ``dict`` headers, supports
    true ``asyncio`` suspension points, delays, failures, and request recording.
    """

    def __init__(
        self,
        routes: dict[str, _FakeRoute] | None = None,
        *,
        wsgi_app: Any = None,
        trusted_hosts: Iterable[str] = (),
        lowercase_headers: bool = True,
    ) -> None:
        self._routes = routes or {}
        self._wsgi_app = wsgi_app
        self._trusted = parse_trusted_hosts(trusted_hosts)
        self._lowercase_headers = lowercase_headers
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.open_connections = 0
        self.total_connections = 0
        self.cancelled_requests = 0

    def _normalize_headers(self, headers: Mapping[str, str]) -> dict[str, str]:
        if self._lowercase_headers:
            return {k.lower(): v for k, v in headers.items()}
        return dict(headers)

    async def _dispatch_wsgi(
        self, method: str, url: str, headers: Mapping[str, str] | None
    ) -> _FakeRoute:
        if url.startswith("file:"):
            spec = await asyncio.to_thread(build_local_file_response, method, url)
            body = (
                await asyncio.to_thread(spec.path.read_bytes)
                if spec.path is not None
                else spec.body
            )
            return _FakeRoute(
                status_code=spec.status_code,
                headers=self._normalize_headers(spec.headers),
                body=body,
                encoding="utf-8",
                reason=spec.reason,
                final_url=url,
            )

        assert self._wsgi_app is not None
        client = self._wsgi_app.test_client()
        from urllib.parse import urlsplit

        parts = urlsplit(url)
        path = parts.path or "/"
        if parts.query:
            path = f"{path}?{parts.query}"
        resp = client.open(
            path,
            method=method,
            base_url=f"{parts.scheme}://{parts.netloc}",
            headers=dict(headers or {}),
        )
        return _FakeRoute(
            status_code=resp.status_code,
            headers=self._normalize_headers(dict(resp.headers)),
            body=resp.get_data(),
            encoding="utf-8",
            reason=resp.status.split(" ", 1)[1] if " " in resp.status else "",
            final_url=url,
        )

    async def _resolve(
        self, method: str, url: str, headers: Mapping[str, str] | None
    ) -> _FakeRoute:
        self.requests.append((method, url, dict(headers or {})))
        route = self._routes.get(url)
        if route is None and self._wsgi_app is not None:
            route = await self._dispatch_wsgi(method, url, headers)
        if route is None:
            return _FakeRoute(
                status_code=404, headers={}, body=b"Not Found", reason="Not Found"
            )
        if route.delay:
            await asyncio.sleep(route.delay)
        else:
            await asyncio.sleep(0)
        if route.fail_with is not None:
            raise route.fail_with
        return route

    async def get(
        self, url: str, *, headers: Mapping[str, str] | None = None
    ) -> AsyncResponse:
        self.open_connections += 1
        self.total_connections += 1
        try:
            route = await self._resolve("GET", url, headers)
            return _PlainBufferedResponse(
                status_code=route.status_code,
                headers=self._normalize_headers(route.headers),
                encoding=route.encoding,
                url=route.final_url or url,
                content=route.body,
                reason=route.reason,
            )
        except asyncio.CancelledError:
            self.cancelled_requests += 1
            raise
        finally:
            self.open_connections -= 1

    async def head(
        self, url: str, *, headers: Mapping[str, str] | None = None
    ) -> AsyncResponse:
        self.open_connections += 1
        self.total_connections += 1
        try:
            route = await self._resolve("HEAD", url, headers)
            return _PlainBufferedResponse(
                status_code=route.status_code,
                headers=self._normalize_headers(route.headers),
                encoding=route.encoding,
                url=route.final_url or url,
                content=b"",
                reason=route.reason,
            )
        except asyncio.CancelledError:
            self.cancelled_requests += 1
            raise
        finally:
            self.open_connections -= 1

    @contextlib.asynccontextmanager
    async def get_stream(
        self, url: str, *, headers: Mapping[str, str] | None = None
    ) -> AsyncIterator[AsyncStreamResponse]:
        self.open_connections += 1
        self.total_connections += 1
        stream: _TrackedStreamResponse | None = None
        try:
            route = await self._resolve("GET", url, headers)
            chunks = (
                list(route.chunks)
                if route.chunks is not None
                else [route.body[i : i + 1024] for i in range(0, len(route.body), 1024)]
                or [b""]
            )
            stream = _TrackedStreamResponse(
                status_code=route.status_code,
                headers=self._normalize_headers(route.headers),
                chunks=chunks,
                fail_after_chunks=route.fail_after_chunks,
                delay_per_chunk=route.delay_per_chunk,
                reason=route.reason,
            )
            yield stream
        except asyncio.CancelledError:
            self.cancelled_requests += 1
            raise
        finally:
            if stream is not None:
                stream.close()
            self.open_connections -= 1

    def iter_secure_origins(self) -> Iterable[tuple[str, str, str]]:
        return iter_secure_origins(self._trusted)

    async def aclose(self) -> None:
        pass


# Static protocol conformance assertions (checked by mypy).
def _assert_static_protocol_conformance() -> None:
    _f1: AsyncFetcher = AsyncPyPIClient()
    _f2: AsyncFetcher = _IndependentAsyncFetcher()
    _r1: AsyncResponse = _PlainBufferedResponse(200, {}, "utf-8", "https://a", b"")
    _s1: AsyncStreamResponse = _TrackedStreamResponse(200, {}, [])
    del _f1, _f2, _r1, _s1


@pytest.fixture(params=["httpx2", "independent"])
def async_backend(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.fixture()
def async_pypi_session(pypi: Any, async_backend: str) -> Iterable[AsyncFetcher]:
    client: Any
    if async_backend == "httpx2":
        client = AsyncPyPIClient(transport=_WSGIAsyncTransport(pypi))
    else:
        client = _IndependentAsyncFetcher(wsgi_app=pypi, lowercase_headers=True)

    try:
        yield client
    finally:
        asyncio.run(client.aclose())
        if isinstance(client, _IndependentAsyncFetcher):
            assert client.open_connections == 0


# ---------------------------------------------------------------------------
# Sans-I/O unit tests (no network, no event loop needed)
# ---------------------------------------------------------------------------


def test_sansio_fetch_page_flow_index_get():
    link = Link("https://pypi.org/simple/click/")
    flow = _fetch_page_flow(link, headers={"X-Custom": "1"})

    req = next(flow)
    assert isinstance(req, HTTPRequest)
    assert req.method == "GET"
    assert req.url == "https://pypi.org/simple/click/"
    assert req.headers["X-Custom"] == "1"
    assert "application/vnd.pypi.simple.v1+json" in req.headers["Accept"]

    resp = _PlainBufferedResponse(
        status_code=200,
        headers={"content-type": "text/html"},
        encoding="utf-8",
        url=req.url,
        content=b"<a href='click-8.1.3.tar.gz'>click</a>",
    )
    with pytest.raises(StopIteration) as stop:
        flow.send(resp)
    page: IndexPage = stop.value.value
    assert page.content == b"<a href='click-8.1.3.tar.gz'>click</a>"
    assert page.content_type == "text/html"


def test_sansio_fetch_page_flow_archive_sends_head_with_headers():
    link = Link("https://pypi.org/files/click-8.1.3-py3-none-any.whl")
    flow = _fetch_page_flow(link, headers={"X-Index-Token": "abc"})

    head_req = next(flow)
    assert head_req.method == "HEAD"
    assert head_req.url == link.url
    assert head_req.headers["X-Index-Token"] == "abc"

    head_resp = _PlainBufferedResponse(
        status_code=200,
        headers={"content-type": "application/octet-stream"},
        encoding=None,
        url=head_req.url,
        content=b"",
    )
    with pytest.raises(LinkCollectError, match="Content-Type unsupported"):
        flow.send(head_resp)


def test_sansio_fetch_page_flow_rejects_vcs_and_http_errors():
    with pytest.raises(LinkCollectError, match="VCS"):
        next(_fetch_page_flow(Link("git+https://github.com/pallets/click.git")))

    flow = _fetch_page_flow(Link("https://pypi.org/simple/missing/"))
    req = next(flow)
    resp = _PlainBufferedResponse(
        status_code=404,
        headers={},
        encoding=None,
        url=req.url,
        content=b"",
        reason="",
    )
    with pytest.raises(LinkCollectError, match="Client Error\\(404\\): Not Found"):
        flow.send(resp)


def test_sansio_build_local_file_response(tmp_path: Path):
    sample = tmp_path / "index.html"
    sample.write_text("<html></html>", encoding="utf-8")

    ok = build_local_file_response("GET", sample.as_uri())
    assert ok.status_code == 200
    assert ok.path == sample
    assert ok.headers["Content-Type"] == "text/html"
    assert ok.headers["Content-Length"] == str(len("<html></html>"))

    head_ok = build_local_file_response("HEAD", sample.as_uri())
    assert head_ok.status_code == 200
    assert head_ok.path is None
    assert head_ok.body == b""
    assert head_ok.headers["Content-Type"] == "text/html"
    assert head_ok.headers["Content-Length"] == str(len("<html></html>"))

    method_not_allowed = build_local_file_response("POST", sample.as_uri())
    assert method_not_allowed.status_code == 405

    legacy_post = build_local_file_response(
        "POST", sample.as_uri(), allowed_methods=None
    )
    assert legacy_post.status_code == 200

    missing = build_local_file_response("GET", (tmp_path / "nope.html").as_uri())
    assert missing.status_code == 404
    assert b"FileNotFoundError" in missing.body

    missing_head = build_local_file_response("HEAD", (tmp_path / "nope.html").as_uri())
    assert missing_head.status_code == 404
    assert missing_head.body == b""


# ---------------------------------------------------------------------------
# Regression #1 & #8: generator trusted_hosts & legacy PyPISession local HEAD
# ---------------------------------------------------------------------------


def test_trusted_hosts_generator_installs_mounts_sync_and_async():
    sync_client = PyPIClient(
        trusted_hosts=(h for h in ["example.org", "192.168.0.1:8080"]),
        trust_env=False,
    )
    try:
        mount_patterns = {pattern.pattern for pattern in sync_client._mounts}
        assert "all://example.org" in mount_patterns
        assert "all://192.168.0.1:8080" in mount_patterns
        assert is_secure_origin(sync_client, Link("http://example.org/simple"))
        assert is_secure_origin(sync_client, Link("http://192.168.0.1:8080/simple"))
    finally:
        sync_client.close()

    async_client = AsyncPyPIClient(
        trusted_hosts=(h for h in ["example.org", "192.168.0.1:8080"]),
        trust_env=False,
    )
    try:
        mount_patterns = {pattern.pattern for pattern in async_client._mounts}
        assert "all://example.org" in mount_patterns
        assert "all://192.168.0.1:8080" in mount_patterns
        assert is_secure_origin(async_client, Link("http://example.org/simple"))
        assert is_secure_origin(async_client, Link("http://192.168.0.1:8080/simple"))
    finally:
        asyncio.run(async_client.aclose())


def test_async_finder_trusted_hosts_generator_survives_recreation():
    async def run() -> None:
        finder = AsyncPackageFinder(
            trusted_hosts=(h for h in ["example.org"]),
        )
        first = finder.session
        assert is_secure_origin(first, Link("http://example.org/simple"))
        await finder.aclose()

        second = finder.session
        assert second is not first
        assert is_secure_origin(second, Link("http://example.org/simple"))
        assert "all://example.org" in {p.pattern for p in second._mounts}  # type: ignore[attr-defined]
        await finder.aclose()

    asyncio.run(run())


def test_legacy_pypi_session_local_head_returns_200(tmp_path: Path):
    sample = tmp_path / "index.html"
    sample.write_text("<html></html>", encoding="utf-8")

    session = PyPISession()
    try:
        resp = session.head(sample.as_uri())
        assert resp.status_code == 200
        assert resp.headers["Content-Type"] == "text/html"
        assert resp.headers["Content-Length"] == str(len("<html></html>"))
    finally:
        session.close()


# ---------------------------------------------------------------------------
# Async fetcher secure origins, auth, concurrent 401 & event-loop responsiveness
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url, is_secure",
    [
        ("https://pypi.org/simple", True),
        ("http://localhost:8000/", True),
        ("http://example.org/simple", True),
        ("http://insecure.com/", False),
        ("http://192.168.0.1/", False),
        ("http://192.168.0.1:8080/simple", True),
    ],
)
def test_async_is_secure_origin(url: str, is_secure: bool):
    trusted = ["example.org", "192.168.0.1:8080"]
    fetcher = AsyncPyPIClient(trusted_hosts=trusted)
    try:
        assert is_secure_origin(fetcher, Link(url)) == is_secure
    finally:
        asyncio.run(fetcher.aclose())


@pytest.mark.usefixtures("pypi_auth")
def test_async_auth_401_no_prompting(pypi: Any):
    auth = MultiDomainBasicAuth(prompting=False)
    client = AsyncPyPIClient(transport=_WSGIAsyncTransport(pypi), auth=auth)

    async def run() -> None:
        async with client:
            resp = await client.get("https://pypi.org/simple")
            assert resp.status_code == 401

    asyncio.run(run())


@pytest.mark.usefixtures("pypi_auth")
def test_async_auth_from_source_urls(pypi: Any):
    auth = MultiDomainBasicAuth(
        prompting=False,
        index_urls=["https://test:password@pypi.org/simple"],
    )
    client = AsyncPyPIClient(transport=_WSGIAsyncTransport(pypi), auth=auth)

    async def run() -> None:
        async with client:
            resp = await client.get("https://pypi.org/simple/click")
            assert resp.status_code == 200

    asyncio.run(run())


@pytest.mark.usefixtures("pypi_auth")
def test_async_auth_prompting_and_wrong_creds_warning(
    pypi: Any, mocker: Any, caplog: Any
):
    caplog.set_level(logging.WARNING)
    mocker.patch.object(
        MultiDomainBasicAuth,
        "_prompt_for_password",
        return_value=("test", "incorrect", False),
    )
    auth = MultiDomainBasicAuth(prompting=True)
    client = AsyncPyPIClient(transport=_WSGIAsyncTransport(pypi), auth=auth)

    async def run() -> None:
        async with client:
            resp = await client.get("https://pypi.org/simple/click")
            assert resp.status_code == 401

    asyncio.run(run())
    assert any(
        "401 Error, Credentials not correct" in r.message for r in caplog.records
    )


def test_async_auth_concurrent_401_isolation_and_nonblocking(mocker: Any):
    """Two overlapping 401 challenges on different domains keep save state isolated,
    serialize prompts, and keep the event loop responsive during slow prompts."""
    saved_creds: list[tuple[str, str, str]] = []
    prompt_calls: list[str] = []

    class _FakeKeyring:
        def get_auth_info(self, url: str, username: str | None) -> None:
            return None

        def save_auth_info(self, url: str, username: str, secret: str) -> None:
            saved_creds.append((url, username, secret))

    mocker.patch("unearth.auth.get_keyring_provider", return_value=_FakeKeyring())

    def slow_prompt(netloc: str, username: str | None = None):
        prompt_calls.append(netloc)
        time.sleep(0.05)
        if netloc == "good.example":
            return ("gooduser", "goodpass", True)
        return ("baduser", "badpass", True)

    auth = MultiDomainBasicAuth(prompting=True)
    mocker.patch.object(auth, "_prompt_for_password", side_effect=slow_prompt)
    mocker.patch.object(auth, "_should_save_password_to_keyring", return_value=True)

    both_retrying = asyncio.Event()
    retry_count = 0

    class _ControlledAuthTransport(httpx2.AsyncBaseTransport):
        async def handle_async_request(
            self, request: httpx2.Request
        ) -> httpx2.Response:
            nonlocal retry_count
            if "Authorization" not in request.headers:
                return httpx2.Response(401, request=request)
            retry_count += 1
            if retry_count == 2:
                both_retrying.set()
            await both_retrying.wait()
            if request.url.host == "good.example":
                # Resolve after bad.example so if shared state existed it would be clobbered.
                await asyncio.sleep(0.02)
                return httpx2.Response(200, content=b"ok", request=request)
            return httpx2.Response(401, content=b"denied", request=request)

    async def run() -> None:
        ticks = 0
        stop_ticker = False

        async def ticker() -> None:
            nonlocal ticks
            while not stop_ticker:
                ticks += 1
                await asyncio.sleep(0.01)

        ticker_task = asyncio.create_task(ticker())
        try:
            async with AsyncPyPIClient(
                transport=_ControlledAuthTransport(), auth=auth
            ) as client:
                r_good, r_bad = await asyncio.gather(
                    client.get("https://good.example/simple/"),
                    client.get("https://bad.example/simple/"),
                )
                assert r_good.status_code == 200
                assert r_bad.status_code == 401
        finally:
            stop_ticker = True
            await ticker_task

        assert ticks >= 3, "Event loop was blocked during credential prompting"
        assert saved_creds == [("good.example", "gooduser", "goodpass")]

    asyncio.run(run())


def test_async_auth_same_domain_concurrent_prompts_only_once(mocker: Any):
    """Concurrent 401s for the same netloc serialize prompts and reuse cached creds."""
    prompt_calls = 0

    def slow_prompt(netloc: str, username: str | None = None):
        nonlocal prompt_calls
        prompt_calls += 1
        time.sleep(0.03)
        return ("user", "secret", False)

    auth = MultiDomainBasicAuth(prompting=True)
    mocker.patch.object(auth, "_prompt_for_password", side_effect=slow_prompt)

    class _SameDomainTransport(httpx2.AsyncBaseTransport):
        async def handle_async_request(
            self, request: httpx2.Request
        ) -> httpx2.Response:
            if "Authorization" not in request.headers:
                return httpx2.Response(401, request=request)
            return httpx2.Response(200, content=b"ok", request=request)

    async def run() -> None:
        async with AsyncPyPIClient(
            transport=_SameDomainTransport(), auth=auth
        ) as client:
            r1, r2 = await asyncio.gather(
                client.get("https://same.example/a/"),
                client.get("https://same.example/b/"),
            )
            assert r1.status_code == 200
            assert r2.status_code == 200

    asyncio.run(run())
    assert prompt_calls == 1


# ---------------------------------------------------------------------------
# Async collector tests across backends (httpx2 and independent fake backend)
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("content_type")
def test_async_collect_links_from_index(async_pypi_session: AsyncFetcher):
    async def run() -> None:
        collected = sorted(
            await async_collect_links_from_location(
                async_pypi_session, Link("https://test.pypi.org/simple/click")
            ),
            key=lambda link: link.filename,
        )
        assert len(collected) == 5
        assert all(link.url.startswith("https://test.pypi.org") for link in collected)

    asyncio.run(run())


def test_async_collect_links_local_file_and_dir(
    async_pypi_session: AsyncFetcher, fixtures_dir: Path
):
    async def run() -> None:
        link = Link.from_path(fixtures_dir / "findlinks")
        collected = sorted(
            await async_collect_links_from_location(
                async_pypi_session, link, expand=True
            ),
            key=lambda item: item.filename,
        )
        assert [item.filename for item in collected] == [
            "Jinja2-3.1.2-py3-none-any.whl",
            "click-8.1.3-py3-none-any.whl",
            "click-8.1.3.tar.gz",
            "first-2.0.3-py2.py3-none-any.whl",
            "first-2.0.3.tar.gz",
        ]

    asyncio.run(run())


def test_local_dir_collection_preserves_interleaved_order(tmp_path: Path, mocker: Any):
    """Sync and async collectors preserve directory iteration interleaving."""
    f1 = tmp_path / "demo-1.0.0-py3-none-any.whl"
    f1.write_bytes(b"whl1")
    html = tmp_path / "extra.html"
    html.write_text(
        '<a href="https://pypi.org/files/demo-2.0.0-py3-none-any.whl">2</a>',
        encoding="utf-8",
    )
    f2 = tmp_path / "demo-3.0.0-py3-none-any.whl"
    f2.write_bytes(b"whl3")

    ordered_entries = [f1, html, f2]
    mocker.patch.object(Path, "iterdir", return_value=iter(ordered_entries))

    sync_client = PyPIClient()
    try:
        sync_links = list(
            collect_links_from_location(
                sync_client, Link.from_path(tmp_path), expand=True
            )
        )
        assert [lnk.filename for lnk in sync_links] == [
            "demo-1.0.0-py3-none-any.whl",
            "demo-2.0.0-py3-none-any.whl",
            "demo-3.0.0-py3-none-any.whl",
        ]
    finally:
        sync_client.close()

    mocker.patch.object(Path, "iterdir", return_value=iter(ordered_entries))

    async def run() -> None:
        async with AsyncPyPIClient() as async_client:
            async_links = await async_collect_links_from_location(
                async_client, Link.from_path(tmp_path), expand=True
            )
            assert [lnk.filename for lnk in async_links] == [
                "demo-1.0.0-py3-none-any.whl",
                "demo-2.0.0-py3-none-any.whl",
                "demo-3.0.0-py3-none-any.whl",
            ]

    asyncio.run(run())


def test_async_collect_skips_insecure_and_archive(
    async_pypi_session: AsyncFetcher, caplog: Any
):
    async def run() -> None:
        insecure = await async_collect_links_from_location(
            async_pypi_session, Link("http://insecure.com/simple/click")
        )
        assert not insecure

        whl = Link("https://test.pypi.org/files/click-8.1.3-py3-none-any.whl")
        collected = await async_collect_links_from_location(async_pypi_session, whl)
        assert collected == [whl]

    asyncio.run(run())
    assert any("not being trusted" in r.message for r in caplog.records)
    assert any("Content-Type unsupported" in r.message for r in caplog.records)


def test_async_fetch_page_local_missing_raises(
    async_pypi_session: AsyncFetcher, tmp_path: Path
):
    async def run() -> None:
        with pytest.raises(LinkCollectError, match="Client Error\\(404\\)"):
            await async_fetch_page(
                async_pypi_session, Link.from_path(tmp_path / "missing.html")
            )

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Regression #5, #6, #7: lowercase plain-dict headers, header propagation,
# and response lifecycle cleanup after rejected HEAD/GET/streams
# ---------------------------------------------------------------------------


def test_lowercase_plain_dict_headers_and_connection_cleanup(tmp_path: Path):
    payload = b"wheel-binary-content"
    index_url = "https://index.example/simple/demo/"
    whl_url = "https://index.example/files/demo-1.0.0-py3-none-any.whl"
    bad_ct_url = "https://index.example/simple/badct/"
    err_url = "https://index.example/simple/err/"

    fetcher = _IndependentAsyncFetcher(
        routes={
            index_url: _FakeRoute(
                status_code=200,
                headers={"content-type": "text/html"},
                body=f'<a href="{whl_url}">demo</a>'.encode(),
            ),
            whl_url: _FakeRoute(
                status_code=200,
                headers={
                    "content-type": "application/octet-stream",
                    "content-length": str(len(payload)),
                },
                body=payload,
            ),
            bad_ct_url: _FakeRoute(
                status_code=200,
                headers={"content-type": "application/octet-stream"},
                body=b"not html",
            ),
            err_url: _FakeRoute(
                status_code=503, headers={}, reason="Service Unavailable"
            ),
        },
        lowercase_headers=True,
    )

    async def run() -> None:
        # 1. Valid index + download with lowercase plain-dict headers
        finder = AsyncPackageFinder(
            session=fetcher,
            index_urls=["https://index.example/simple/"],
            ignore_compatibility=True,
        )
        match = await finder.find_best_match("demo")
        assert match.best is not None
        assert match.best.version == "1.0.0"

        reports: list[tuple[int, int | None]] = []
        downloaded = await finder.download(
            match.best.link,
            tmp_path,
            download_reporter=lambda _lnk, comp, tot: reports.append((comp, tot)),
        )
        assert downloaded.read_bytes() == payload
        assert reports[-1] == (len(payload), len(payload))

        # 2. Rejected HEAD (archive URL), rejected GET (unsupported CT & 503) all clean up
        with pytest.raises(LinkCollectError, match="Content-Type unsupported"):
            await async_fetch_page(fetcher, Link(whl_url))
        with pytest.raises(LinkCollectError, match="Content-Type unsupported"):
            await async_fetch_page(fetcher, Link(bad_ct_url))
        with pytest.raises(LinkCollectError, match="Server Error\\(503\\)"):
            await async_fetch_page(fetcher, Link(err_url))

        assert fetcher.open_connections == 0
        assert fetcher.total_connections >= 5

    asyncio.run(run())


def test_finder_custom_headers_propagate_sync_and_async(tmp_path: Path):
    """finder.headers are sent on remote index GET and HEAD requests (both sync
    and async), and are not leaked onto artifact downloads."""
    from pytest_httpserver import HTTPServer

    seen_headers: list[tuple[str, str, str | None]] = []

    def make_handler(body: bytes, content_type: str) -> Callable[..., Any]:
        from werkzeug.wrappers import Request, Response

        def handler(request: Request) -> Response:
            seen_headers.append(
                (request.method, request.path, request.headers.get("X-Custom-Header"))
            )
            return Response(body, status=200, content_type=content_type)

        return handler

    with HTTPServer(host="127.0.0.1", port=0) as server:
        whl_path = "/files/demo-1.0.0-py3-none-any.whl"
        server.expect_request("/simple/demo/").respond_with_handler(
            make_handler(f'<a href="{whl_path}">demo</a>'.encode(), "text/html")
        )
        server.expect_request(whl_path).respond_with_handler(
            make_handler(b"whl-bytes", "application/octet-stream")
        )

        # Sync finder
        with PyPIClient() as sync_client:
            sync_finder = PackageFinder(
                session=sync_client,
                index_urls=[server.url_for("/simple/")],
                find_links=[server.url_for(whl_path)],
                ignore_compatibility=True,
            )
            sync_finder.headers["X-Custom-Header"] = "sync-val"
            sync_match = sync_finder.find_best_match("demo")
            assert sync_match.best is not None
            sync_finder.download(sync_match.best.link, tmp_path / "sync")

        assert ("GET", "/simple/demo/", "sync-val") in seen_headers
        assert ("HEAD", whl_path, "sync-val") in seen_headers
        # Artifact download does NOT receive finder.headers
        assert ("GET", whl_path, None) in seen_headers

        seen_headers.clear()

        # Async finder
        async def run_async() -> None:
            async with AsyncPackageFinder(
                index_urls=[server.url_for("/simple/")],
                find_links=[server.url_for(whl_path)],
                ignore_compatibility=True,
            ) as async_finder:
                async_finder.headers["X-Custom-Header"] = "async-val"
                async_match = await async_finder.find_best_match("demo")
                assert async_match.best is not None
                await async_finder.download(async_match.best.link, tmp_path / "async")

        asyncio.run(run_async())

        assert ("GET", "/simple/demo/", "async-val") in seen_headers
        assert ("HEAD", whl_path, "async-val") in seen_headers
        assert ("GET", whl_path, None) in seen_headers


# ---------------------------------------------------------------------------
# Regression #9: HTTP errors during streamed hash calculation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status_code", [302, 404, 500])
def test_validate_hashes_rejects_http_errors_sync_and_async(status_code: int):
    url = "https://index.example/files/demo-1.0.0-py3-none-any.whl"
    error_body = b"error page body"
    error_hash = hashlib.sha256(error_body).hexdigest()

    # Sync
    class _SyncErrorTransport(httpx2.BaseTransport):
        def handle_request(self, request: httpx2.Request) -> httpx2.Response:
            return httpx2.Response(status_code, content=error_body, request=request)

    sync_client = PyPIClient(transport=_SyncErrorTransport())
    try:
        sync_link = Link(url)
        sync_pkg = Package("demo", "1.0.0", link=sync_link)
        with pytest.raises(UnpackError, match="hash validation"):
            validate_hashes(sync_pkg, {"sha256": [error_hash]}, sync_client)
        assert not sync_link.hashes
    finally:
        sync_client.close()

    # Async
    fetcher = _IndependentAsyncFetcher(
        routes={url: _FakeRoute(status_code=status_code, body=error_body)}
    )

    async def run() -> None:
        async_link = Link(url)
        async_pkg = Package("demo", "1.0.0", link=async_link)
        with pytest.raises(UnpackError, match="hash validation"):
            await async_validate_hashes(async_pkg, {"sha256": [error_hash]}, fetcher)
        assert not async_link.hashes
        assert fetcher.open_connections == 0

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Regression #2, #3, #4: atomic downloads, cancellation, interrupted streams,
# hash mismatch cleanup, concurrent downloads, and non-blocking event loop
# ---------------------------------------------------------------------------


def test_async_download_failure_and_cancellation_leave_no_partial_artifacts(
    tmp_path: Path,
):
    url = "https://index.example/files/demo-1.0.0-py3-none-any.whl"
    good_payload = b"good-wheel-payload"

    async def run() -> None:
        # 1. Interrupted stream mid-download
        broken_dir = tmp_path / "broken"
        broken_fetcher = _IndependentAsyncFetcher(
            routes={
                url: _FakeRoute(
                    status_code=200,
                    chunks=[b"part1", b"part2", b"part3"],
                    fail_after_chunks=2,
                )
            }
        )
        with pytest.raises(ConnectionError, match="Simulated stream interruption"):
            await async_download_link(broken_fetcher, Link(url), broken_dir)
        assert list(broken_dir.iterdir()) == []
        assert broken_fetcher.open_connections == 0

        # 2. Cancelled download mid-stream
        cancel_dir = tmp_path / "cancel"
        slow_fetcher = _IndependentAsyncFetcher(
            routes={
                url: _FakeRoute(
                    status_code=200,
                    chunks=[b"chunk1", b"chunk2", b"chunk3"],
                    delay_per_chunk=0.05,
                )
            }
        )
        task = asyncio.create_task(
            async_download_link(slow_fetcher, Link(url), cancel_dir)
        )
        await asyncio.sleep(0.07)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert list(cancel_dir.iterdir()) == []
        assert slow_fetcher.open_connections == 0

        # 3. Hash mismatch leaves no artifact or .tmp file
        mismatch_dir = tmp_path / "mismatch"
        ok_fetcher = _IndependentAsyncFetcher(
            routes={url: _FakeRoute(status_code=200, body=good_payload)}
        )
        with pytest.raises(HashMismatchError):
            await async_download_link(
                ok_fetcher, Link(url), mismatch_dir, hashes={"sha256": ["0" * 64]}
            )
        assert list(mismatch_dir.iterdir()) == []

        # Subsequent download without hashes must actually download, not reuse poison
        downloaded = await async_download_link(ok_fetcher, Link(url), mismatch_dir)
        assert downloaded.read_bytes() == good_payload
        assert list(mismatch_dir.iterdir()) == [downloaded]

        # 4. Reporter exception leaves no artifact or .tmp file
        reporter_dir = tmp_path / "reporter"

        def bad_reporter(link: Link, completed: int, total: int | None) -> None:
            raise ValueError("reporter failed")

        with pytest.raises(ValueError, match="reporter failed"):
            await async_download_link(
                ok_fetcher,
                Link(url),
                reporter_dir,
                download_reporter=bad_reporter,
            )
        assert list(reporter_dir.iterdir()) == []

    asyncio.run(run())


def test_sync_download_hash_mismatch_leaves_no_partial_artifact(
    pypi_session: Any, tmp_path: Path
):
    dl_dir = tmp_path / "sync_mismatch"
    with pytest.raises(HashMismatchError):
        download_link(
            pypi_session,
            Link("https://pypi.org/files/first-2.0.2.tar.gz"),
            dl_dir,
            hashes={"sha256": ["0" * 64]},
        )
    assert list(dl_dir.iterdir()) == []


def test_async_concurrent_downloads_same_destination(tmp_path: Path):
    url = "https://index.example/files/demo-1.0.0-py3-none-any.whl"
    payload = b"A" * 4096 + b"B" * 4096
    digest = hashlib.sha256(payload).hexdigest()

    fetcher = _IndependentAsyncFetcher(
        routes={
            url: _FakeRoute(
                status_code=200,
                headers={"content-length": str(len(payload))},
                chunks=[payload[i : i + 1024] for i in range(0, len(payload), 1024)],
                delay_per_chunk=0.005,
            )
        }
    )

    async def run() -> None:
        paths = await asyncio.gather(
            *(
                async_download_link(
                    fetcher, Link(url), tmp_path, hashes={"sha256": [digest]}
                )
                for _ in range(5)
            )
        )
        assert len(set(paths)) == 1
        final_path = paths[0]
        assert final_path.read_bytes() == payload
        assert list(tmp_path.iterdir()) == [final_path]
        assert fetcher.open_connections == 0

    asyncio.run(run())


def test_async_download_keeps_event_loop_responsive_on_slow_disk(
    tmp_path: Path, mocker: Any
):
    """Slow disk writes execute on worker threads so concurrent coroutines tick."""
    url = "https://index.example/files/demo-1.0.0-py3-none-any.whl"
    # Exceed WRITE_BUFFER_SIZE (64 KiB) so multiple worker writes happen.
    chunks = [b"x" * (32 * 1024) for _ in range(6)]
    fetcher = _IndependentAsyncFetcher(
        routes={url: _FakeRoute(status_code=200, chunks=chunks)}
    )

    from unearth.preparer import _AsyncTempFileWriter

    orig_write = _AsyncTempFileWriter._write_sync

    def slow_write(self: Any, data: bytes) -> None:
        time.sleep(0.03)
        orig_write(self, data)

    mocker.patch.object(_AsyncTempFileWriter, "_write_sync", slow_write)

    async def run() -> None:
        ticks = 0
        done = False

        async def ticker() -> None:
            nonlocal ticks
            while not done:
                ticks += 1
                await asyncio.sleep(0.01)

        ticker_task = asyncio.create_task(ticker())
        try:
            out = await async_download_link(fetcher, Link(url), tmp_path)
            assert out.stat().st_size == sum(len(c) for c in chunks)
        finally:
            done = True
            await ticker_task

        assert ticks >= 3, "Event loop was blocked by disk writes"

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Regression #10 & #11: sibling cancellation on source failure &
# out-of-order source completion with respect_source_order=True
# ---------------------------------------------------------------------------


def test_async_finder_cancels_sibling_sources_on_failure():
    fast_fail_url = "https://fast.example/simple/demo/"
    slow_url = "https://slow.example/simple/demo/"
    fetcher = _IndependentAsyncFetcher(
        routes={
            fast_fail_url: _FakeRoute(
                delay=0.01, fail_with=RuntimeError("transport boom")
            ),
            slow_url: _FakeRoute(
                delay=5.0,
                headers={"content-type": "text/html"},
                body=b'<a href="/files/demo-1.0.0-py3-none-any.whl">1</a>',
            ),
        }
    )

    async def run() -> None:
        finder = AsyncPackageFinder(
            session=fetcher,
            index_urls=[
                "https://fast.example/simple/",
                "https://slow.example/simple/",
            ],
            ignore_compatibility=True,
        )
        with pytest.raises(RuntimeError, match="transport boom"):
            await finder.find_best_match("demo")

        assert fetcher.open_connections == 0
        assert fetcher.cancelled_requests == 1

    asyncio.run(run())


def test_async_finder_respect_source_order_out_of_order_completion():
    """Earlier source completes AFTER later source, yet still wins when
    respect_source_order=True."""
    first_url = "https://first.example/simple/demo/"
    second_url = "https://second.example/simple/demo/"
    fetcher = _IndependentAsyncFetcher(
        routes={
            first_url: _FakeRoute(
                delay=0.06,
                headers={"content-type": "text/html"},
                body=b'<a href="https://first.example/files/demo-1.0.0-py3-none-any.whl">1</a>',
            ),
            second_url: _FakeRoute(
                delay=0.0,
                headers={"content-type": "text/html"},
                body=b'<a href="https://second.example/files/demo-2.0.0-py3-none-any.whl">2</a>',
            ),
        }
    )

    async def run() -> None:
        finder = AsyncPackageFinder(
            session=fetcher,
            index_urls=[
                "https://first.example/simple/",
                "https://second.example/simple/",
            ],
            ignore_compatibility=True,
            respect_source_order=True,
        )
        match = await finder.find_best_match("demo")
        assert match.best is not None
        assert match.best.version == "1.0.0"
        assert [p.version for p in match.applicable] == ["1.0.0", "2.0.0"]

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Regression #17: AsyncFileByteStream cancellation closes file handle cleanly
# ---------------------------------------------------------------------------


def test_async_file_byte_stream_cancellation_closes_file(tmp_path: Path, mocker: Any):
    sample = tmp_path / "data.bin"
    sample.write_bytes(b"0123456789" * 100)
    opened_files: list[Any] = []
    orig_open = Path.open

    def tracked_open(self: Path, *args: Any, **kwargs: Any) -> Any:
        time.sleep(0.03)
        fh = orig_open(self, *args, **kwargs)
        opened_files.append(fh)
        return fh

    mocker.patch.object(Path, "open", tracked_open)

    async def run() -> None:
        # Cancel during delayed open
        stream1 = AsyncFileByteStream(sample, chunk_size=16)

        async def consume(stream: AsyncFileByteStream) -> None:
            async for _ in stream:
                await asyncio.sleep(0.05)

        t1 = asyncio.create_task(consume(stream1))
        await asyncio.sleep(0.01)
        t1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t1
        assert all(f.closed for f in opened_files)

        # Cancel during read loop (consumer owns aclose, mirroring httpx2.Response.aclose)
        stream2 = AsyncFileByteStream(sample, chunk_size=16)

        async def consume_with_close(stream: AsyncFileByteStream) -> None:
            try:
                async for _ in stream:
                    await asyncio.sleep(0.05)
            finally:
                await stream.aclose()

        t2 = asyncio.create_task(consume_with_close(stream2))
        await asyncio.sleep(0.05)
        t2.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t2
        assert len(opened_files) >= 1
        assert all(f.closed for f in opened_files)

    asyncio.run(run())


# ---------------------------------------------------------------------------
# AsyncPackageFinder & async preparer end-to-end tests across backends
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("content_type")
def test_async_finder_best_match_and_options(
    async_pypi_session: AsyncFetcher, fixtures_dir: Path
):
    async def run() -> None:
        finder = AsyncPackageFinder(
            session=async_pypi_session,
            index_urls=[DEFAULT_INDEX_URL],
            target_python=TargetPython(
                (3, 9), abis=["cp39"], impl="cp", platforms=["win_amd64"]
            ),
        )
        match = await finder.find_best_match("black")
        assert match.best is not None
        assert match.best.link.filename == "black-22.3.0-cp39-cp39-win_amd64.whl"

        # Hash allowance
        hashed = await finder.find_best_match(
            "first",
            hashes={
                "sha256": [
                    "41d5b64e70507d0c3ca742d68010a76060eea8a3d863e9b5130ab11a4a91aa0e"
                ]
            },
        )
        assert hashed.best is not None
        assert hashed.best.link.filename == "first-2.0.1-py2.py3-none-any.whl"

        # Multiple sources with respect_source_order
        find_link = Link.from_path(fixtures_dir / "findlinks/index.html")
        ordered_finder = AsyncPackageFinder(
            session=async_pypi_session,
            index_urls=[DEFAULT_INDEX_URL],
            find_links=[find_link.normalized],
            ignore_compatibility=True,
            respect_source_order=True,
        )
        ordered = await ordered_finder.find_best_match("first")
        assert ordered.best is not None
        assert ordered.best.link.filename == "first-2.0.2.tar.gz"

    asyncio.run(run())


@pytest.mark.usefixtures("content_type")
def test_async_finder_exclude_newer_than(
    async_pypi_session: AsyncFetcher, content_type: str
):
    async def run() -> None:
        finder = AsyncPackageFinder(
            session=async_pypi_session,
            index_urls=[DEFAULT_INDEX_URL],
            ignore_compatibility=True,
            exclude_newer_than=datetime.datetime(
                2024, 1, 31, 0, 0, 0, 0, tzinfo=datetime.timezone.utc
            ),
        )
        matches = await finder.find_matches("click")
        if content_type == "json":
            assert len(matches) == 2
        else:
            assert not matches

    asyncio.run(run())


@pytest.mark.usefixtures("content_type")
def test_async_finder_download_and_unpack(
    async_pypi_session: AsyncFetcher, fixtures_dir: Path, tmp_path: Path
):
    async def run() -> None:
        finder = AsyncPackageFinder(
            session=async_pypi_session,
            index_urls=[DEFAULT_INDEX_URL],
            ignore_compatibility=True,
        )
        best = (await finder.find_best_match("first")).best
        assert best is not None
        found = best.link

        download_reports = []
        unpack_reports = []
        download_dir = tmp_path / "download"
        unpack_dir = tmp_path / "unpack"
        download_dir.mkdir()
        unpack_dir.mkdir()

        def download_reporter(link: Link, completed: int, total: int | None) -> None:
            download_reports.append((link, completed, total))

        def unpack_reporter(filename: Path, completed: int, total: int | None) -> None:
            unpack_reports.append((filename, completed, total))

        unpacked = await finder.download_and_unpack(
            found,
            unpack_dir,
            download_dir=download_dir,
            download_reporter=download_reporter,
            unpack_reporter=unpack_reporter,
        )
        downloaded = download_dir / found.filename
        assert downloaded.exists()
        assert (
            downloaded.read_bytes()
            == (fixtures_dir / "files" / found.filename).read_bytes()
        )
        assert unpacked == unpack_dir
        assert (
            download_reports[-1][1]
            == download_reports[-1][2]
            == downloaded.stat().st_size
        )
        assert unpack_reports[-1][1] == unpack_reports[-1][2]

        # Direct download without unpacking
        direct_dir = tmp_path / "direct"
        direct = await finder.download(found, direct_dir)
        assert direct == direct_dir / found.filename
        assert direct.read_bytes() == downloaded.read_bytes()

    asyncio.run(run())


def test_async_download_errors_and_hash_mismatch(
    async_pypi_session: AsyncFetcher, tmp_path: Path
):
    async def run() -> None:
        with pytest.raises(UnpackError, match="Download failed"):
            await async_download_link(
                async_pypi_session,
                Link("https://pypi.org/files/does-not-exist.tar.gz"),
                tmp_path,
            )

        with pytest.raises(HashMismatchError):
            await async_download_link(
                async_pypi_session,
                Link("https://pypi.org/files/first-2.0.2.tar.gz"),
                tmp_path,
                hashes={"sha256": ["0" * 64]},
            )

        # Unpack remote wheel moves it into destination
        wheel_link = Link("https://pypi.org/files/click-8.1.3-py3-none-any.whl")
        dest = tmp_path / "wheels"
        dest.mkdir()
        result = await async_unpack_link(
            async_pypi_session, wheel_link, tmp_path / "dl", dest
        )
        assert result == dest / "click-8.1.3-py3-none-any.whl"
        assert result.exists()

    asyncio.run(run())


def test_async_finder_context_manager_creates_and_closes_default_session():
    async def run() -> None:
        async with AsyncPackageFinder(index_urls=[DEFAULT_INDEX_URL]) as finder:
            session = finder.session
            assert isinstance(session, AsyncPyPIClient)
            assert not session.is_closed
        assert session.is_closed

    asyncio.run(run())


def test_async_live_httpserver_httpx2():
    from pytest_httpserver import HTTPServer

    with HTTPServer(host="127.0.0.1", port=0) as server:
        server.expect_request("/simple/demo/").respond_with_data(
            '<a href="/files/demo-1.0.0-py3-none-any.whl">demo</a>',
            content_type="text/html",
        )
        server.expect_request("/files/demo-1.0.0-py3-none-any.whl").respond_with_data(
            b"wheel-bytes",
            content_type="application/octet-stream",
        )

        async def run() -> None:
            async with AsyncPackageFinder(
                index_urls=[server.url_for("/simple/")],
                ignore_compatibility=True,
            ) as finder:
                match = await finder.find_best_match("demo")
                assert match.best is not None
                assert match.best.version == "1.0.0"

        asyncio.run(run())


# ---------------------------------------------------------------------------
# Review #2 regressions: repeated cancellation, worker draining, temp dir
# creation cancellation, auth prompt cancellation, concurrent stale cache,
# and local file HEAD semantics
# ---------------------------------------------------------------------------


def test_local_file_head_metadata_without_opening_body(tmp_path: Path):
    sample = tmp_path / "index.html"
    sample.write_text("<html>ok</html>", encoding="utf-8")

    with PyPIClient() as sync_client:
        sync_resp = sync_client.head(sample.as_uri())
        assert sync_resp.status_code == 200
        assert sync_resp.content == b""
        assert sync_resp.headers["content-type"] == "text/html"
        assert sync_resp.headers["content-length"] == str(len("<html>ok</html>"))
        assert sync_client.post(sample.as_uri()).status_code == 405

    async def run() -> None:
        async with AsyncPyPIClient() as async_client:
            async_resp = await async_client.head(sample.as_uri())
            assert async_resp.status_code == 200
            assert async_resp.content == b""
            assert async_resp.headers["content-type"] == "text/html"
            assert async_resp.headers["content-length"] == str(len("<html>ok</html>"))
            assert (await async_client.post(sample.as_uri())).status_code == 405

    asyncio.run(run())


def test_async_temp_file_writer_repeated_cancellation_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Repeated cancellation while abort() waits on an in-flight worker must
    still close the file handle and unlink the temp file."""
    from unearth.preparer import _AsyncTempFileWriter

    started = threading.Event()
    release = threading.Event()
    tracked_handles: list[Any] = []
    real_open = _AsyncTempFileWriter._open_sync

    def delayed_open(self: _AsyncTempFileWriter) -> None:
        real_open(self)
        if self._file is not None:
            tracked_handles.append(self._file)
        started.set()
        release.wait(timeout=5)

    monkeypatch.setattr(_AsyncTempFileWriter, "_open_sync", delayed_open)

    async def run() -> None:
        writer = _AsyncTempFileWriter(tmp_path, "demo-1.0.whl")

        async def worker() -> None:
            try:
                await writer.open()
            finally:
                await writer.abort()

        task = asyncio.create_task(worker())
        while not started.is_set():
            await asyncio.sleep(0.005)

        # First cancellation cancels writer.open() and enters writer.abort().
        task.cancel()
        await asyncio.sleep(0.02)
        # Second cancellation fires while abort() is awaiting the in-flight worker.
        task.cancel()
        await asyncio.sleep(0.02)
        # Third cancellation for good measure, then unblock the worker thread.
        task.cancel()
        await asyncio.sleep(0.01)
        release.set()

        with pytest.raises(asyncio.CancelledError):
            await task

        assert len(tracked_handles) == 1
        assert tracked_handles[0].closed
        assert list(tmp_path.iterdir()) == []

    asyncio.run(run())


def test_async_file_byte_stream_repeated_cancellation_closes_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Repeated cancellation while AsyncFileByteStream.aclose() waits on an
    in-flight worker must still close the underlying file descriptor."""
    from unearth.fetchers.async_ import AsyncFileByteStream

    sample = tmp_path / "payload.bin"
    sample.write_bytes(b"0123456789" * 100)

    started = threading.Event()
    release = threading.Event()
    tracked_handles: list[Any] = []
    real_open = AsyncFileByteStream._open_sync

    def delayed_open(self: AsyncFileByteStream) -> bool:
        opened = real_open(self)
        if self._file is not None:
            tracked_handles.append(self._file)
        started.set()
        release.wait(timeout=5)
        return opened

    monkeypatch.setattr(AsyncFileByteStream, "_open_sync", delayed_open)

    async def run() -> None:
        stream = AsyncFileByteStream(sample, chunk_size=16)

        async def consume() -> None:
            async for _ in stream:
                pass

        task = asyncio.create_task(consume())
        while not started.is_set():
            await asyncio.sleep(0.005)

        task.cancel()
        await asyncio.sleep(0.02)
        task.cancel()
        await asyncio.sleep(0.02)
        release.set()

        with pytest.raises(asyncio.CancelledError):
            await task

        assert len(tracked_handles) == 1
        assert tracked_handles[0].closed

    asyncio.run(run())


def test_async_unpack_link_cancellation_drains_extraction_and_vcs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Cancelling async_unpack_link during extraction or VCS checkout must wait
    for the worker thread to finish before propagating CancelledError."""
    import unearth.preparer as preparer_mod

    # 1. Extraction cancellation drains worker before caller proceeds.
    archive = tmp_path / "demo-1.0.tar.gz"
    archive.write_bytes(b"fake-archive")
    extract_started = threading.Event()
    extract_release = threading.Event()
    extract_finished = threading.Event()

    def slow_finalize(
        artifact: Path, link: Link, location: Path, reporter: Any
    ) -> Path:
        extract_started.set()
        extract_release.wait(timeout=5)
        location.mkdir(parents=True, exist_ok=True)
        (location / "marker.txt").write_text("done", encoding="utf-8")
        extract_finished.set()
        return location

    monkeypatch.setattr(preparer_mod, "_finalize_downloaded_artifact", slow_finalize)

    async def run_extract() -> None:
        fetcher = _IndependentAsyncFetcher({})
        dest = tmp_path / "extract_dest"
        task = asyncio.create_task(
            async_unpack_link(fetcher, Link.from_path(archive), tmp_path / "dl", dest)
        )
        while not extract_started.is_set():
            await asyncio.sleep(0.005)

        task.cancel()
        await asyncio.sleep(0.03)
        # Task must NOT have returned while worker is still running.
        assert not task.done()
        extract_release.set()

        with pytest.raises(asyncio.CancelledError):
            await task
        # Worker must be completely finished by the time cancellation propagates.
        assert extract_finished.is_set()
        assert (dest / "marker.txt").read_text(encoding="utf-8") == "done"

    asyncio.run(run_extract())

    # 2. VCS checkout cancellation drains worker before caller proceeds.
    vcs_started = threading.Event()
    vcs_release = threading.Event()
    vcs_finished = threading.Event()

    class _SlowVCSBackend:
        def fetch(self, link: Link, location: Path) -> None:
            vcs_started.set()
            vcs_release.wait(timeout=5)
            location.mkdir(parents=True, exist_ok=True)
            (location / "checked_out.txt").write_text("ok", encoding="utf-8")
            vcs_finished.set()

    monkeypatch.setattr(
        preparer_mod.vcs_support,
        "get_backend",
        lambda name, verbosity=0: _SlowVCSBackend(),
    )

    async def run_vcs() -> None:
        fetcher = _IndependentAsyncFetcher({})
        dest = tmp_path / "vcs_dest"
        task = asyncio.create_task(
            async_unpack_link(
                fetcher,
                Link("git+https://example.com/repo.git#egg=demo"),
                tmp_path / "dl",
                dest,
            )
        )
        while not vcs_started.is_set():
            await asyncio.sleep(0.005)

        task.cancel()
        await asyncio.sleep(0.03)
        assert not task.done()
        vcs_release.set()

        with pytest.raises(asyncio.CancelledError):
            await task
        assert vcs_finished.is_set()
        assert (dest / "checked_out.txt").read_text(encoding="utf-8") == "ok"

    asyncio.run(run_vcs())


def test_async_temporary_directory_cancellation_during_mkdtemp_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Cancellation while tempfile.mkdtemp is running on a worker thread must
    still remove the created directory before CancelledError propagates."""
    import tempfile

    from unearth.finder import _async_temporary_directory

    started = threading.Event()
    release = threading.Event()
    created_paths: list[str] = []
    real_mkdtemp = tempfile.mkdtemp

    def slow_mkdtemp(
        suffix: str | None = None,
        prefix: str | None = None,
        dir: str | None = None,
    ) -> str:
        started.set()
        release.wait(timeout=5)
        path = real_mkdtemp(suffix=suffix, prefix=prefix, dir=str(tmp_path))
        created_paths.append(path)
        return path

    monkeypatch.setattr(tempfile, "mkdtemp", slow_mkdtemp)

    async def run() -> None:
        async def use_dir() -> None:
            async with _async_temporary_directory("unearth-cancel-test-"):
                pytest.fail("body should not execute after cancellation")

        task = asyncio.create_task(use_dir())
        while not started.is_set():
            await asyncio.sleep(0.005)

        task.cancel()
        await asyncio.sleep(0.02)
        task.cancel()
        await asyncio.sleep(0.02)
        release.set()

        with pytest.raises(asyncio.CancelledError):
            await task

        assert len(created_paths) == 1
        assert not Path(created_paths[0]).exists()

    asyncio.run(run())


def test_async_auth_prompt_cancellation_preserves_serialization(
    monkeypatch: pytest.MonkeyPatch,
):
    """Cancelling an interactive prompt (or save confirmation) must hold the
    prompt lock until the worker finishes so a concurrent challenge cannot
    overlap terminal input."""
    auth = MultiDomainBasicAuth(prompting=True)
    monkeypatch.setattr("unearth.auth.get_netrc_auth", lambda *a, **kw: None)
    monkeypatch.setattr("unearth.auth.get_keyring_auth", lambda *a, **kw: None)

    active = 0
    max_active = 0
    state_lock = threading.Lock()
    first_prompt_started = threading.Event()
    first_prompt_release = threading.Event()
    save_started = threading.Event()
    save_release = threading.Event()
    prompt_calls = 0

    def fake_prompt(
        netloc: str, username: str | None = None
    ) -> tuple[str | None, str | None, bool]:
        nonlocal active, max_active, prompt_calls
        with state_lock:
            prompt_calls += 1
            call_no = prompt_calls
            active += 1
            max_active = max(max_active, active)
        try:
            if call_no == 1:
                first_prompt_started.set()
                first_prompt_release.wait(timeout=5)
                return ("alice", "secret1", True)
            return ("bob", "secret2", False)
        finally:
            with state_lock:
                active -= 1

    def fake_should_save() -> bool:
        nonlocal active, max_active
        with state_lock:
            active += 1
            max_active = max(max_active, active)
        try:
            save_started.set()
            save_release.wait(timeout=5)
            return False
        finally:
            with state_lock:
                active -= 1

    monkeypatch.setattr(auth, "_prompt_for_password", fake_prompt)
    monkeypatch.setattr(auth, "_should_save_password_to_keyring", fake_should_save)

    async def challenge(url: str) -> httpx2.Request:
        flow = auth.async_auth_flow(httpx2.Request("GET", url))
        req = await flow.__anext__()
        return await flow.asend(httpx2.Response(401, request=req))

    async def run() -> None:
        # 1. Cancel during _prompt_for_password while another challenge waits
        t1 = asyncio.create_task(challenge("https://one.example.com/simple/"))
        while not first_prompt_started.is_set():
            await asyncio.sleep(0.005)

        t2 = asyncio.create_task(challenge("https://two.example.com/simple/"))
        await asyncio.sleep(0.02)

        # Cancel t1 while its prompt worker is still blocked.
        t1.cancel()
        await asyncio.sleep(0.03)
        # t2 must NOT have entered fake_prompt while t1's worker is still running.
        assert prompt_calls == 1
        assert not t1.done()

        first_prompt_release.set()
        with pytest.raises(asyncio.CancelledError):
            await t1
        req2 = await t2
        assert "authorization" in req2.headers
        assert max_active == 1

        # 2. Cancel during _should_save_password_to_keyring while another waits
        prompt_calls_before = prompt_calls
        save_started.clear()
        save_release.clear()

        def fast_prompt(
            netloc: str, username: str | None = None
        ) -> tuple[str | None, str | None, bool]:
            nonlocal active, max_active, prompt_calls
            with state_lock:
                prompt_calls += 1
                active += 1
                max_active = max(max_active, active)
            try:
                return ("carol", "secret3", True)
            finally:
                with state_lock:
                    active -= 1

        monkeypatch.setattr(auth, "_prompt_for_password", fast_prompt)

        t3 = asyncio.create_task(challenge("https://three.example.com/simple/"))
        while not save_started.is_set():
            await asyncio.sleep(0.005)

        t4 = asyncio.create_task(challenge("https://four.example.com/simple/"))
        await asyncio.sleep(0.02)
        t3.cancel()
        await asyncio.sleep(0.03)
        assert prompt_calls == prompt_calls_before + 1
        assert not t3.done()

        save_release.set()
        with pytest.raises(asyncio.CancelledError):
            await t3
        req4 = await t4
        assert "authorization" in req4.headers
        assert max_active == 1

    asyncio.run(run())


def test_concurrent_stale_cache_does_not_delete_newly_published_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Two concurrent callers validating the same stale cached file must not
    unlink a valid replacement just published by the other caller — even if
    the second caller's download subsequently fails."""
    import unearth.preparer as preparer_mod

    good_bytes = b"valid-wheel-artifact-bytes"
    good_sha256 = hashlib.sha256(good_bytes).hexdigest()
    url = "https://example.org/files/demo-1.0.0-py3-none-any.whl"
    link = Link(url)
    hashes = {"sha256": [good_sha256]}

    cached = tmp_path / link.filename
    cached.write_bytes(b"corrupted-stale-data")

    # Synchronize both callers so caller 2 catches HashMismatchError on the
    # stale file AFTER caller 1 has already published the valid replacement.
    caller1_published = threading.Event()
    real_validate_path = preparer_mod.HashValidator.validate_path
    call_count = 0
    count_lock = threading.Lock()

    def staggered_validate_path(self: Any, path: Path) -> None:
        nonlocal call_count
        with count_lock:
            call_count += 1
            idx = call_count
        if idx == 1:
            real_validate_path(self, path)
        else:
            try:
                real_validate_path(self, path)
            except HashMismatchError:
                caller1_published.wait(timeout=5)
                raise

    monkeypatch.setattr(
        preparer_mod.HashValidator, "validate_path", staggered_validate_path
    )

    real_replace = preparer_mod._atomic_replace
    replaced = 0

    def tracked_replace(src: Path, dst: Path) -> None:
        nonlocal replaced
        real_replace(src, dst)
        replaced += 1
        if replaced == 1:
            caller1_published.set()

    monkeypatch.setattr(preparer_mod, "_atomic_replace", tracked_replace)

    async def run() -> None:
        ok_fetcher = _IndependentAsyncFetcher(
            routes={
                url: _FakeRoute(
                    status_code=200,
                    headers={"Content-Type": "application/octet-stream"},
                    body=good_bytes,
                )
            }
        )
        failing_fetcher = _IndependentAsyncFetcher(
            routes={
                url: _FakeRoute(
                    status_code=503,
                    headers={},
                    reason="Service Unavailable",
                )
            }
        )
        t1 = asyncio.create_task(
            async_download_link(ok_fetcher, link, tmp_path, hashes=hashes)
        )
        t2 = asyncio.create_task(
            async_download_link(failing_fetcher, link, tmp_path, hashes=hashes)
        )
        p1 = await t1
        with pytest.raises(UnpackError, match="HTTP 503"):
            await t2
        assert p1 == cached
        assert cached.is_file()
        assert cached.read_bytes() == good_bytes
        assert list(tmp_path.iterdir()) == [cached]

    asyncio.run(run())


def test_await_uninterruptible_preserves_cancellation_when_worker_raises():
    """If a task is cancelled while waiting on a worker that subsequently fails
    with an exception, await_uninterruptible must propagate CancelledError
    rather than letting the worker exception override cancellation."""
    from unearth.fetchers.base import await_uninterruptible

    started = threading.Event()
    release = threading.Event()

    def failing_worker() -> None:
        started.set()
        release.wait(timeout=5)
        raise OSError("simulated disk error after cancel")

    async def run() -> None:
        unhandled: list[dict[str, Any]] = []
        loop = asyncio.get_running_loop()
        prev_handler = loop.get_exception_handler()
        loop.set_exception_handler(lambda _loop, ctx: unhandled.append(ctx))
        try:
            task = asyncio.create_task(
                await_uninterruptible(asyncio.to_thread(failing_worker))
            )
            while not started.is_set():
                await asyncio.sleep(0.005)

            task.cancel()
            await asyncio.sleep(0.02)
            assert not task.done()

            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task

            # Normal (uncancelled) failure still propagates the worker exception.
            with pytest.raises(OSError, match="immediate error"):
                await await_uninterruptible(
                    asyncio.to_thread(
                        lambda: (_ for _ in ()).throw(OSError("immediate error"))
                    )
                )
        finally:
            loop.set_exception_handler(prev_handler)

        assert unhandled == []

    asyncio.run(run())


def test_async_download_cancellation_during_prepare_drains_mkdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Cancellation during _prepare_local_download must wait for its worker
    thread (including download_dir.mkdir) before returning so enclosing
    temporary-directory cleanup is never raced by a late mkdir."""
    import unearth.preparer as preparer_mod
    from unearth.finder import _async_temporary_directory

    url = "https://example.org/files/demo-1.0.0-py3-none-any.whl"
    started = threading.Event()
    release = threading.Event()
    real_prepare = preparer_mod._prepare_local_download

    def slow_prepare(
        link: Link,
        download_dir: Path,
        hashes: dict[str, list[str]] | None,
        validator: Any,
    ) -> tuple[Path, bool]:
        started.set()
        release.wait(timeout=5)
        return real_prepare(link, download_dir, hashes, validator)

    monkeypatch.setattr(preparer_mod, "_prepare_local_download", slow_prepare)

    async def run() -> None:
        fetcher = _IndependentAsyncFetcher({})
        created_nested: list[Path] = []

        async def work() -> None:
            async with _async_temporary_directory("unearth-prep-cancel-") as root:
                nested = Path(root) / "nested-downloads"
                created_nested.append(nested)
                await async_download_link(fetcher, Link(url), nested)

        task = asyncio.create_task(work())
        while not started.is_set():
            await asyncio.sleep(0.005)

        task.cancel()
        await asyncio.sleep(0.03)
        assert not task.done()
        release.set()

        with pytest.raises(asyncio.CancelledError):
            await task

        assert len(created_nested) == 1
        assert not created_nested[0].exists()
        assert not created_nested[0].parent.exists()

    asyncio.run(run())


def test_async_temp_file_writer_cancellation_retrieves_worker_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Cancellation racing with a failing _AsyncTempFileWriter worker must
    never leave an unretrieved Task exception on the event loop."""
    import gc

    from unearth.preparer import _AsyncTempFileWriter

    async def run() -> None:
        unhandled: list[dict[str, Any]] = []
        loop = asyncio.get_running_loop()
        prev_handler = loop.get_exception_handler()
        loop.set_exception_handler(lambda _loop, ctx: unhandled.append(ctx))
        try:

            async def scenario_same_tick() -> None:
                started = threading.Event()
                release = threading.Event()

                def failing_open(self: _AsyncTempFileWriter) -> None:
                    started.set()
                    release.wait(timeout=5)
                    raise OSError("disk full during open")

                monkeypatch.setattr(_AsyncTempFileWriter, "_open_sync", failing_open)

                writer = _AsyncTempFileWriter(tmp_path, "demo-1.0.whl")

                async def worker() -> None:
                    try:
                        await writer.open()
                    finally:
                        await writer.abort()

                task = asyncio.create_task(worker())
                while not started.is_set() or writer._in_flight is None:
                    await asyncio.sleep(0.005)

                # Cancel task in a done-callback right after done.set() fires so
                # done.wait() raises CancelledError while task.done() is already True.
                writer._in_flight.add_done_callback(lambda _t: task.cancel())
                release.set()

                with pytest.raises(asyncio.CancelledError):
                    await task

            async def scenario_already_done() -> None:
                writer = _AsyncTempFileWriter(tmp_path, "demo-2.0.whl")

                async def _boom() -> None:
                    raise OSError("late failure before _finish")

                failed_task = asyncio.create_task(_boom())
                await asyncio.sleep(0)
                assert failed_task.done()
                writer._in_flight = failed_task
                await writer.abort()

            await scenario_same_tick()
            await scenario_already_done()
            gc.collect()
            await asyncio.sleep(0)
        finally:
            loop.set_exception_handler(prev_handler)

        assert unhandled == []

    asyncio.run(run())


def test_async_file_byte_stream_cancellation_retrieves_worker_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Cancellation racing with a failing AsyncFileByteStream worker must
    never leave an unretrieved Task exception on the event loop."""
    import gc

    from unearth.fetchers.async_ import AsyncFileByteStream

    sample = tmp_path / "payload.bin"
    sample.write_bytes(b"hello world")

    async def run() -> None:
        unhandled: list[dict[str, Any]] = []
        loop = asyncio.get_running_loop()
        prev_handler = loop.get_exception_handler()
        loop.set_exception_handler(lambda _loop, ctx: unhandled.append(ctx))
        try:

            async def scenario_same_tick() -> None:
                started = threading.Event()
                release = threading.Event()

                def failing_open(self: AsyncFileByteStream) -> bool:
                    started.set()
                    release.wait(timeout=5)
                    raise OSError("io error during open")

                monkeypatch.setattr(AsyncFileByteStream, "_open_sync", failing_open)

                stream = AsyncFileByteStream(sample)

                async def consume() -> None:
                    async for _ in stream:
                        pass

                task = asyncio.create_task(consume())
                while not started.is_set() or stream._in_flight is None:
                    await asyncio.sleep(0.005)

                stream._in_flight.add_done_callback(lambda _t: task.cancel())
                release.set()

                with pytest.raises(asyncio.CancelledError):
                    await task

            async def scenario_already_done() -> None:
                stream = AsyncFileByteStream(sample)

                async def _boom() -> None:
                    raise OSError("late read error before _finish")

                failed_task = asyncio.create_task(_boom())
                await asyncio.sleep(0)
                assert failed_task.done()
                stream._in_flight = failed_task
                await stream.aclose()

            await scenario_same_tick()
            await scenario_already_done()
            gc.collect()
            await asyncio.sleep(0)
        finally:
            loop.set_exception_handler(prev_handler)

        assert unhandled == []

    asyncio.run(run())


def test_atomic_replace_retries_transient_windows_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """On Windows, _atomic_replace retries transient WinError 5 / 32
    PermissionError and re-raises non-transient errors immediately."""
    import unearth.preparer as preparer_mod

    src = tmp_path / "temp.tmp"
    dst = tmp_path / "final.whl"
    src.write_bytes(b"payload")

    monkeypatch.setattr(preparer_mod.os, "name", "nt")
    sleeps: list[float] = []
    monkeypatch.setattr(preparer_mod.time, "sleep", sleeps.append)

    class _WinPermissionError(PermissionError):
        def __init__(self, message: str, winerror: int) -> None:
            super().__init__(message)
            self.winerror = winerror

    real_replace = preparer_mod._os_replace
    attempts = 0

    def flaky_replace(a: Path, b: Path) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise _WinPermissionError("Access is denied", 5)
        if attempts == 2:
            raise _WinPermissionError("Sharing violation", 32)
        real_replace(a, b)

    monkeypatch.setattr(preparer_mod, "_os_replace", flaky_replace)
    preparer_mod._atomic_replace(src, dst)
    assert attempts == 3
    assert len(sleeps) == 2
    assert dst.read_bytes() == b"payload"
    assert not src.exists()

    # Non-transient PermissionError (no matching winerror) is not retried.
    non_transient_calls = 0

    def hard_fail(a: Path, b: Path) -> None:
        nonlocal non_transient_calls
        non_transient_calls += 1
        raise _WinPermissionError("Permanent error", 19)

    monkeypatch.setattr(preparer_mod, "_os_replace", hard_fail)
    with pytest.raises(PermissionError, match="Permanent error"):
        preparer_mod._atomic_replace(src, dst)
    assert non_transient_calls == 1
