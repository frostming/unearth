from __future__ import annotations

from typing import TYPE_CHECKING

import httpx2
from httpx2._config import DEFAULT_LIMITS
from httpx2._content import IteratorByteStream

from unearth.fetchers._httpx2 import prepare_trusted_hosts
from unearth.fetchers.base import (
    build_local_file_response,
    iter_secure_origins,
)

if TYPE_CHECKING:
    import ssl
    from collections.abc import Iterable, Mapping
    from contextlib import AbstractContextManager
    from typing import Any

    from httpx2._types import CertTypes, TimeoutTypes

    VerifyTypes = ssl.SSLContext | bool | str


class FileByteStream(IteratorByteStream):
    def close(self) -> None:
        self._stream.close()  # type: ignore[attr-defined]


class LocalFSTransport(httpx2.BaseTransport):
    def handle_request(self, request: httpx2.Request) -> httpx2.Response:
        spec = build_local_file_response(request.method, str(request.url))
        if spec.path is not None:
            return httpx2.Response(
                status_code=spec.status_code,
                headers=spec.headers,
                stream=FileByteStream(spec.path.open("rb")),
            )
        return httpx2.Response(
            status_code=spec.status_code,
            headers=spec.headers,
            content=spec.body,
        )


class PyPIClient(httpx2.Client):
    """
    A :class:`httpx2.Client` subclass that supports file:// URLs and trusted hosts configuration.

    Args:
        trusted_hosts: A list of trusted hosts. If a host is trusted, the client will not verify the SSL certificate.
        \\**kwargs: Additional keyword arguments to pass to the :class:`httpx2.Client` constructor.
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
        # Due to lack of ability of retry behavior in httpx2, we don't support it for simplicity
        insecure_transport = httpx2.HTTPTransport(
            verify=False,
            cert=cert,
            http1=http1,
            http2=http2,
            limits=limits,
            trust_env=trust_env,
        )

        mounts: dict[str, httpx2.BaseTransport] = {"file://": LocalFSTransport()}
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
    ) -> AbstractContextManager[httpx2.Response]:
        return self.stream("GET", url, headers=headers)

    def iter_secure_origins(self) -> Iterable[tuple[str, str, str]]:
        return iter_secure_origins(self._trusted_host_ports)
