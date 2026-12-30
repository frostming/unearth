"""Collect links from simple index or find links location."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import mimetypes
from collections.abc import Generator, Iterable, Mapping
from datetime import datetime
from html.parser import HTMLParser
from typing import Literal, NamedTuple
from urllib import parse

from unearth.fetchers.base import (
    AsyncFetcher,
    AsyncResponse,
    Fetcher,
    HTTPRequest,
    Response,
    get_header,
    get_response_reason,
)
from unearth.link import Link
from unearth.utils import is_archive_file

SUPPORTED_CONTENT_TYPES = (
    "text/html",
    "application/vnd.pypi.simple.v1+html",
    "application/vnd.pypi.simple.v1+json",
)
ACCEPT_HEADER = (
    "application/vnd.pypi.simple.v1+json, "
    "application/vnd.pypi.simple.v1+html; q=0.1, "
    "text/html; q=0.01"
)
logger = logging.getLogger(__name__)


class LinkCollectError(Exception):
    pass


class IndexPage(NamedTuple):
    link: Link
    content: bytes
    encoding: str | None
    content_type: str


class _CollectionStep(NamedTuple):
    kind: Literal["direct", "index"]
    link: Link


class IndexHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.base_url: str | None = None
        self.anchors: list[dict[str, str | None]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "base" and self.base_url is None:
            base_url = dict(attrs).get("href")
            if base_url is not None:
                self.base_url = base_url
        elif tag == "a":
            self.anchors.append(dict(attrs))


def _compare_origin_part(allowed: str, actual: str) -> bool:
    return allowed == "*" or allowed == actual


def is_secure_origin(fetcher: Fetcher | AsyncFetcher, location: Link) -> bool:
    """
    Determine if the origin is a trusted host.

    Args:
        fetcher: The sync or async fetcher supplying secure origins.
        location (Link): The location to check.
    """
    _, _, scheme = location.parsed.scheme.rpartition("+")
    host, port = location.parsed.hostname or "", location.parsed.port
    for secure_scheme, secure_host, secure_port in fetcher.iter_secure_origins():
        if not _compare_origin_part(secure_scheme, scheme):
            continue
        try:
            addr = ipaddress.ip_address(host)
            network = ipaddress.ip_network(secure_host)
        except ValueError:
            # Either addr or network is invalid
            if not _compare_origin_part(secure_host, host):
                continue
        else:
            if addr not in network:
                continue

        if not _compare_origin_part(secure_port, "*" if port is None else str(port)):
            continue
        # We've got here, so all the parts match
        return True

    logger.warning(
        "Skipping %s for not being trusted, please add it to `trusted_hosts` list",
        location.redacted,
    )
    return False


def parse_html_page(page: IndexPage) -> Iterable[Link]:
    """PEP 503 simple index API"""
    parser = IndexHTMLParser()
    parser.feed(page.content.decode(page.encoding or "utf-8"))
    base_url = parser.base_url or page.link.url_without_fragment
    for anchor in parser.anchors:
        href = anchor.get("href")
        if href is None:
            continue
        url = parse.urljoin(base_url, href)
        requires_python = anchor.get("data-requires-python")
        yank_reason = anchor.get("data-yanked")
        metadata_hash = anchor.get(
            "data-core-metadata", anchor.get("data-dist-info-metadata")
        )
        dist_info_metadata: bool | dict[str, str] | None = None
        if metadata_hash:
            hash_name, has_hash, hash_value = metadata_hash.partition("=")
            if has_hash:
                dist_info_metadata = {hash_name: hash_value}
            else:
                dist_info_metadata = True
        yield Link(
            url,
            base_url,
            yank_reason=yank_reason,
            requires_python=requires_python,
            dist_info_metadata=dist_info_metadata,
        )


def parse_json_response(page: IndexPage) -> Iterable[Link]:
    """PEP 691 JSON simple API"""
    data = json.loads(page.content)
    base_url = page.link.url_without_fragment
    for file in data.get("files", []):
        url = file.get("url")
        if not url:
            continue
        url = parse.urljoin(base_url, url)
        requires_python: str | None = file.get("requires-python")
        yank_reason: str | None = file.get("yanked") or None
        dist_info_metadata: bool | dict[str, str] | None = file.get(
            "core-metadata",
            file.get("dist-info-metadata", file.get("data-dist-info-metadata")),
        )
        hashes: dict[str, str] | None = file.get("hashes")
        yield Link(
            url,
            base_url,
            yank_reason=yank_reason,
            requires_python=requires_python,
            dist_info_metadata=dist_info_metadata,
            hashes=hashes,
            upload_time=datetime.fromisoformat(upload_time.replace("Z", "+00:00"))
            if (upload_time := file.get("upload-time"))
            else None,
        )


def parse_index_page(page: IndexPage) -> Iterable[Link]:
    """Parse an index page (PEP 691 JSON or PEP 503 HTML) into links."""
    content_type_l = page.content_type.lower()
    if content_type_l.startswith("application/vnd.pypi.simple.v1+json"):
        return parse_json_response(page)
    return parse_html_page(page)


# ---------------------------------------------------------------------------
# Pure sans-I/O protocol state machines & planners shared by sync and async
# ---------------------------------------------------------------------------


def _fetch_page_flow(
    location: Link, headers: Mapping[str, str] | None = None
) -> Generator[HTTPRequest, Response | AsyncResponse, IndexPage]:
    """Sans-I/O generator driving the HTTP exchange for fetching an index page.

    Yields :class:`HTTPRequest` objects (optionally a ``HEAD`` check followed by
    a ``GET``) and expects the corresponding buffered response to be sent back
    via ``generator.send(resp)``. Validates status codes and ``Content-Type``
    and returns the resulting :class:`IndexPage`.
    """
    if location.is_vcs:
        raise LinkCollectError("It is a VCS link.")

    extra_headers = dict(headers) if headers else {}

    if is_archive_file(location.filename):
        # If the URL looks like a file, send a HEAD request to ensure
        # the link is an HTML page to avoid downloading a large file.
        if location.parsed.scheme not in {"http", "https"}:
            raise LinkCollectError(
                "NotHTTP: the file looks like an archive but its content-type "
                "cannot be checked by a HEAD request."
            )
        head_resp = yield HTTPRequest("HEAD", location.url, extra_headers)
        _check_for_status(head_resp)
        _ensure_index_content_type(head_resp)

    get_headers = {"Accept": ACCEPT_HEADER, **extra_headers}
    resp = yield HTTPRequest("GET", location.normalized, get_headers)
    _check_for_status(resp)
    content_type = _ensure_index_content_type(resp)
    from_cache = getattr(resp, "from_cache", False)
    cache_text = " (from cache)" if from_cache else ""
    logger.debug("Fetching HTML page %s%s", location.redacted, cache_text)
    resp_url = "" if resp.url is None else str(resp.url)
    return IndexPage(Link(resp_url), resp.content, resp.encoding, content_type)


def _plan_location_steps(
    location: Link,
    *,
    is_dir: bool = False,
    dir_entries: Iterable[str] = (),
    index_html_uri: str | None = None,
    is_secure: bool = True,
    expand: bool = False,
) -> list[_CollectionStep]:
    """Pure sans-I/O planner returning ordered collection actions for a location.

    Preserves directory iteration order so direct artifacts and HTML index pages
    remain interleaved identically to the original synchronous collector.
    """
    steps: list[_CollectionStep] = []
    if location.is_file:
        if is_dir:
            if expand:
                for file_url in dir_entries:
                    if _is_html_file(file_url):
                        steps.append(_CollectionStep("index", Link(file_url)))
                    else:
                        steps.append(_CollectionStep("direct", Link(file_url)))
            elif index_html_uri is not None:
                steps.append(_CollectionStep("index", Link(index_html_uri)))
        else:
            if _is_html_file(str(location.file_path)):
                steps.append(_CollectionStep("index", location))
            else:
                steps.append(_CollectionStep("direct", location))
    else:  # remote url, can be either a remote file or an index URL containing files
        if is_secure and not location.is_vcs:
            steps.append(_CollectionStep("direct", location))
        steps.append(_CollectionStep("index", location))
    return steps


def _inspect_local_location(
    location: Link, expand: bool
) -> tuple[bool, list[str], str | None]:
    """Filesystem inspection helper for local ``file://`` locations.

    Note: Performs synchronous filesystem calls (``is_dir``, ``iterdir``).
    Async callers must offload this helper via ``asyncio.to_thread``.
    """
    path = location.file_path
    if not path.is_dir():
        return False, [], None
    if expand:
        return True, [child.as_uri() for child in path.iterdir()], None
    return True, [], path.joinpath("index.html").as_uri()


# ---------------------------------------------------------------------------
# Sync I/O drivers
# ---------------------------------------------------------------------------


def _run_sync_request(session: Fetcher, req: HTTPRequest) -> Response:
    req_headers = req.headers or None
    if req.method == "HEAD":
        return session.head(req.url, headers=req_headers)
    return session.get(req.url, headers=req_headers)


def fetch_page(
    session: Fetcher, location: Link, headers: Mapping[str, str] | None = None
) -> IndexPage:
    flow = _fetch_page_flow(location, headers)
    try:
        req = next(flow)
        while True:
            resp = _run_sync_request(session, req)
            req = flow.send(resp)
    except StopIteration as stop:
        return stop.value


def _collect_links_from_index(
    session: Fetcher, location: Link, headers: Mapping[str, str] | None = None
) -> Iterable[Link]:
    if not is_secure_origin(session, location):
        return []
    try:
        page = fetch_page(session, location, headers)
    except LinkCollectError as e:
        logger.warning("Failed to collect links from %s: %s", location.redacted, e)
        return []
    else:
        return parse_index_page(page)


def collect_links_from_location(
    session: Fetcher,
    location: Link,
    expand: bool = False,
    headers: Mapping[str, str] | None = None,
) -> Iterable[Link]:
    """Collect package links from a remote URL or local path.

    If the path is a directory and expand is True, collect links from all HTML files
    as well as local artifacts. Otherwise, collect links from $dir/index.html.
    If the path is a file, parse it and collect links from it.
    """
    logger.debug("Collecting links from %s", location.redacted)
    if location.is_file:
        is_dir, dir_entries, index_html_uri = _inspect_local_location(location, expand)
        steps = _plan_location_steps(
            location,
            is_dir=is_dir,
            dir_entries=dir_entries,
            index_html_uri=index_html_uri,
            expand=expand,
        )
    else:
        steps = _plan_location_steps(
            location,
            is_secure=is_secure_origin(session, location),
            expand=expand,
        )

    for step in steps:
        if step.kind == "direct":
            yield step.link
        else:
            yield from _collect_links_from_index(session, step.link, headers)


# ---------------------------------------------------------------------------
# Async I/O drivers
# ---------------------------------------------------------------------------


async def _run_async_request(session: AsyncFetcher, req: HTTPRequest) -> AsyncResponse:
    req_headers = req.headers or None
    if req.method == "HEAD":
        return await session.head(req.url, headers=req_headers)
    return await session.get(req.url, headers=req_headers)


async def async_fetch_page(
    session: AsyncFetcher, location: Link, headers: Mapping[str, str] | None = None
) -> IndexPage:
    """Async counterpart to :func:`fetch_page`, driven by the same sans-I/O flow."""
    flow = _fetch_page_flow(location, headers)
    try:
        req = next(flow)
        while True:
            resp = await _run_async_request(session, req)
            req = flow.send(resp)
    except StopIteration as stop:
        return stop.value


async def _async_collect_links_from_index(
    session: AsyncFetcher, location: Link, headers: Mapping[str, str] | None = None
) -> list[Link]:
    if not is_secure_origin(session, location):
        return []
    try:
        page = await async_fetch_page(session, location, headers)
    except LinkCollectError as e:
        logger.warning("Failed to collect links from %s: %s", location.redacted, e)
        return []
    else:
        return list(parse_index_page(page))


async def async_collect_links_from_location(
    session: AsyncFetcher,
    location: Link,
    expand: bool = False,
    headers: Mapping[str, str] | None = None,
) -> list[Link]:
    """Async counterpart to :func:`collect_links_from_location`."""
    logger.debug("Collecting links from %s", location.redacted)
    if location.is_file:
        is_dir, dir_entries, index_html_uri = await asyncio.to_thread(
            _inspect_local_location, location, expand
        )
        steps = _plan_location_steps(
            location,
            is_dir=is_dir,
            dir_entries=dir_entries,
            index_html_uri=index_html_uri,
            expand=expand,
        )
    else:
        steps = _plan_location_steps(
            location,
            is_secure=is_secure_origin(session, location),
            expand=expand,
        )

    results: list[Link] = []
    for step in steps:
        if step.kind == "direct":
            results.append(step.link)
        else:
            results.extend(
                await _async_collect_links_from_index(session, step.link, headers)
            )
    return results


# ---------------------------------------------------------------------------
# Response validation helpers (sans-I/O)
# ---------------------------------------------------------------------------


def _is_html_file(file_url: str) -> bool:
    return mimetypes.guess_type(file_url, strict=False)[0] == "text/html"


def _check_for_status(resp: Response | AsyncResponse) -> None:
    reason = get_response_reason(resp)
    if 400 <= resp.status_code < 500:
        raise LinkCollectError(f"Client Error({resp.status_code}): {reason}")
    if 500 <= resp.status_code < 600:
        raise LinkCollectError(f"Server Error({resp.status_code}): {reason}")


def _ensure_index_content_type(resp: Response | AsyncResponse) -> str:
    content_type = get_header(resp.headers, "Content-Type", "Unknown") or "Unknown"

    content_type_l = content_type.lower()
    if content_type_l.startswith(SUPPORTED_CONTENT_TYPES):
        return content_type

    raise LinkCollectError(
        f"Content-Type unsupported: {content_type}. "
        f"The only supported are {', '.join(SUPPORTED_CONTENT_TYPES)}."
    )
