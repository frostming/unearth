"""Shared httpx2 compatibility helpers for sync and async PyPI clients."""

from __future__ import annotations

from collections.abc import Iterable

import httpx2

from unearth.fetchers.base import parse_trusted_hosts


def is_absolute_url(self: httpx2.URL) -> bool:
    return bool(self._uri_reference.scheme or self._uri_reference.host)


# Patch httpx2.URL.is_absolute_url once on import to allow file:// URLs.
httpx2.URL.is_absolute_url = property(is_absolute_url)  # type: ignore[assignment,method-assign]


def prepare_trusted_hosts(
    trusted_hosts: Iterable[str],
) -> tuple[tuple[str, ...], set[tuple[str, int | None]]]:
    """Materialize ``trusted_hosts`` once and return ``(hosts, parsed_host_ports)``.

    Materializing avoids exhausting generator/iterator inputs when both mount
    registration and secure-origin tracking need the host list.
    """
    hosts = tuple(trusted_hosts)
    return hosts, parse_trusted_hosts(hosts)
