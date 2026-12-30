```{caution}
This API is not finalized, and may change in a patch version.
```

# `unearth.fetchers`

## Implementing a custom `AsyncFetcher`

`unearth` ships :class:`~unearth.fetchers.AsyncPyPIClient` (built on ``httpx2``) as its
default async client, and defines three minimal structural protocols —
:class:`~unearth.fetchers.AsyncFetcher`, :class:`~unearth.fetchers.AsyncResponse`, and
:class:`~unearth.fetchers.AsyncStreamResponse` — so you can adapt any async HTTP library
(such as ``aiohttp``, ``httpx``, or a custom transport) to work with
:class:`~unearth.AsyncPackageFinder`.

Adapter contract:

* **Buffered vs. streaming ownership**: ``get()`` and ``head()`` must return an
  :class:`AsyncResponse` whose body has already been read (``content``) and whose
  underlying network connection has been released before returning. ``unearth`` does not
  close ``AsyncResponse`` instances on error status codes or unsupported content types.
  Streaming downloads and hash validation exclusively use ``get_stream()``, whose async
  context manager owns the connection and must release it on normal exit, exceptions,
  and task cancellation.
* **Header casing**: ``headers`` may be any ``Mapping[str, str]`` (including a plain
  ``dict``); ``unearth`` looks up response headers case-insensitively.
* **URLs and redirects**: ``url`` should represent the final post-redirect URL (either a
  ``str`` or any object whose ``str(url)`` produces the URL string). Clients are
  expected to follow HTTP redirects according to their configuration; non-2xx responses
  on downloads and hash checks are rejected by ``unearth`` via ``status_code``.
* **HTTP status and exceptions**: Do not raise on 4xx/5xx responses in ``get()``,
  ``head()``, or ``get_stream()`` — return the response with its ``status_code`` so
  ``unearth`` can handle status policies uniformly across backends. Transport/network
  errors (DNS failures, timeouts, broken connections) propagate directly to the caller.
* **Secure origins**: Implement ``iter_secure_origins()`` (for example using
  :func:`~unearth.fetchers.iter_secure_origins` and
  :func:`~unearth.fetchers.parse_trusted_hosts`) to declare which origins are trusted.
* **Session ownership & runtime**: :class:`~unearth.AsyncPackageFinder` runs on
  ``asyncio``. When you inject a custom ``session``, you retain ownership and are
  responsible for closing it; when ``session`` is omitted, ``AsyncPackageFinder``
  creates an :class:`AsyncPyPIClient` lazily and closes it when exiting
  ``async with AsyncPackageFinder(...) as finder:`` or calling ``await finder.aclose()``.

Minimal custom adapter example:

```python
import contextlib
from collections.abc import AsyncIterator, Iterable, Mapping
from dataclasses import dataclass

from unearth import AsyncPackageFinder
from unearth.fetchers import iter_secure_origins, parse_trusted_hosts


@dataclass(frozen=True)
class BufferedResponse:
    status_code: int
    headers: Mapping[str, str]
    encoding: str | None
    url: str
    content: bytes
    reason: str = ""


class MyAsyncFetcher:
    def __init__(self, client, trusted_hosts: Iterable[str] = ()) -> None:
        self._client = client
        self._trusted = parse_trusted_hosts(trusted_hosts)

    async def get(
        self, url: str, *, headers: Mapping[str, str] | None = None
    ) -> BufferedResponse:
        async with self._client.get(url, headers=headers) as resp:
            return BufferedResponse(
                status_code=resp.status,
                headers=dict(resp.headers),
                encoding=resp.charset,
                url=str(resp.url),
                content=await resp.read(),
                reason=resp.reason or "",
            )

    async def head(
        self, url: str, *, headers: Mapping[str, str] | None = None
    ) -> BufferedResponse:
        async with self._client.head(url, headers=headers) as resp:
            await resp.read()
            return BufferedResponse(
                status_code=resp.status,
                headers=dict(resp.headers),
                encoding=resp.charset,
                url=str(resp.url),
                content=b"",
                reason=resp.reason or "",
            )

    @contextlib.asynccontextmanager
    async def get_stream(self, url: str, *, headers: Mapping[str, str] | None = None):
        async with self._client.get(url, headers=headers) as resp:
            yield resp  # wrapped to expose status_code, headers, aiter_bytes()

    def iter_secure_origins(self) -> Iterable[tuple[str, str, str]]:
        return iter_secure_origins(self._trusted)
```

```{eval-rst}
.. automodule:: unearth.fetchers

.. autoclass:: unearth.fetchers.Fetcher
    :members:

.. autoclass:: unearth.fetchers.Response
    :members:

.. autoclass:: unearth.fetchers.AsyncFetcher
    :members:

.. autoclass:: unearth.fetchers.AsyncResponse
    :members:

.. autoclass:: unearth.fetchers.AsyncStreamResponse
    :members:

.. autoclass:: unearth.fetchers.PyPIClient
    :members:

.. autoclass:: unearth.fetchers.AsyncPyPIClient
    :members:
```
