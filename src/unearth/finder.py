"""The main class for the unearth package."""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import functools
import itertools
import os
import pathlib
import posixpath
import shutil
import tempfile
import warnings
from collections.abc import AsyncIterator, Generator, Iterable, Sequence
from datetime import datetime
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any, NamedTuple

import packaging.requirements
from packaging.utils import BuildTag, canonicalize_name, parse_wheel_filename
from packaging.version import parse as parse_version

from unearth.auth import MultiDomainBasicAuth
from unearth.collector import (
    async_collect_links_from_location,
    collect_links_from_location,
)
from unearth.evaluator import (
    Evaluator,
    FormatControl,
    Package,
    TargetPython,
    async_validate_hashes,
    evaluate_package,
    is_equality_specifier,
    validate_hashes,
)
from unearth.fetchers import AsyncFetcher, AsyncPyPIClient, Fetcher, PyPIClient
from unearth.fetchers.base import await_uninterruptible
from unearth.link import Link
from unearth.preparer import (
    async_download_link,
    async_unpack_link,
    download_link,
    noop_download_reporter,
    noop_unpack_reporter,
    unpack_link,
)
from unearth.utils import LazySequence

if TYPE_CHECKING:
    import sys
    from typing import TypedDict

    from unearth.preparer import DownloadReporter, UnpackReporter

    if sys.version_info >= (3, 11):
        from typing import Self
    else:
        from typing_extensions import Self

    class Source(TypedDict):
        url: str
        type: str

else:
    Source = dict


def _check_legacy_session(session: Any) -> None:
    try:
        from requests import Session
    except ModuleNotFoundError:
        return

    if isinstance(session, Session):
        warnings.warn(
            "The legacy requests.Session is used, which is deprecated and will be removed in the next release. "
            "Please use `httpx2.Client` instead. ",
            DeprecationWarning,
            stacklevel=2,
        )


@contextlib.asynccontextmanager
async def _async_temporary_directory(prefix: str) -> AsyncIterator[str]:
    """Create and clean up a temporary directory on worker threads."""
    create_task: asyncio.Task[str] = asyncio.ensure_future(
        asyncio.to_thread(tempfile.mkdtemp, prefix=prefix)
    )
    path: str | None = None
    try:
        path = await await_uninterruptible(create_task)
        yield path
    finally:

        async def _cleanup() -> None:
            dir_path = path
            if dir_path is None:
                with contextlib.suppress(BaseException):
                    dir_path = await create_task
            if dir_path is not None:
                await asyncio.to_thread(shutil.rmtree, dir_path, ignore_errors=True)

        await await_uninterruptible(_cleanup())


class BestMatch(NamedTuple):
    """The best match for a package."""

    #: The best matching package, or None if no match was found.
    best: Package | None
    #: The applicable packages, excluding those with unmatching versions.
    applicable: Sequence[Package]
    #: All candidates found for the requirement.
    candidates: Sequence[Package]


class _BasePackageFinder:
    """Shared base class holding finder config, planning, evaluation and sorting."""

    def __init__(
        self,
        *,
        index_urls: Iterable[str] = (),
        find_links: Iterable[str] = (),
        trusted_hosts: Iterable[str] = (),
        target_python: TargetPython | None = None,
        ignore_compatibility: bool = False,
        no_binary: Iterable[str] = (),
        only_binary: Iterable[str] = (),
        prefer_binary: Iterable[str] = (),
        respect_source_order: bool = False,
        verbosity: int = 0,
        exclude_newer_than: datetime | None = None,
    ) -> None:
        self.sources: list[Source] = []
        for url in index_urls:
            self.add_index_url(url)
        for url in find_links:
            self.add_find_links(url)
        # Add PyPI as the default index.
        if not self.sources:
            self.add_index_url("https://pypi.org/simple/")
        self.target_python = target_python or TargetPython()
        self.ignore_compatibility = ignore_compatibility
        self.no_binary = {canonicalize_name(name) for name in no_binary}
        self.only_binary = {canonicalize_name(name) for name in only_binary}
        self.prefer_binary = {canonicalize_name(name) for name in prefer_binary}
        self.trusted_hosts: list[str] = list(trusted_hosts)
        self.respect_source_order = respect_source_order
        self.verbosity = verbosity
        self.exclude_newer_than = exclude_newer_than
        #: Extra HTTP headers sent on index and find-links collection requests
        #: (``GET`` and ``HEAD``). They are not forwarded to artifact downloads;
        #: use ``MultiDomainBasicAuth`` or session-level auth for origin-scoped
        #: credentials across multiple indexes.
        self.headers: dict[str, str] = {}

        self._tag_priorities = {
            tag: i for i, tag in enumerate(self.target_python.supported_tags())
        }

    def _index_urls(self) -> list[str]:
        return [source["url"] for source in self.sources if source["type"] == "index"]

    def add_index_url(self, url: str) -> None:
        """Add an index URL to the finder search scope.

        Args:
            url (str): The index URL to add.
        """
        self.sources.append({"url": url, "type": "index"})

    def add_find_links(self, url: str) -> None:
        """Add a find links URL to the finder search scope.

        Args:
            url (str): The find links URL to add.
        """
        self.sources.append({"url": url, "type": "find_links"})

    def build_evaluator(
        self, package_name: str, allow_yanked: bool = False
    ) -> Evaluator:
        """Build an evaluator for the given package name.

        Args:
            package_name : The desired package name
            allow_yanked: Whether to allow yanked candidates.

        Returns:
            Evaluator: The evaluator for the given package name
        """
        format_control = FormatControl(
            no_binary=self.no_binary, only_binary=self.only_binary
        )
        return Evaluator(
            package_name=package_name,
            target_python=self.target_python,
            ignore_compatibility=self.ignore_compatibility,
            allow_yanked=allow_yanked,
            format_control=format_control,
            exclude_newer_than=self.exclude_newer_than,
        )

    def _build_index_page_link(self, index_url: str, package_name: str) -> Link:
        url = posixpath.join(index_url, canonicalize_name(package_name)) + "/"
        return self._build_find_link(url)

    def _build_find_link(self, find_link: str) -> Link:
        if os.path.exists(find_link):
            return Link.from_path(os.path.abspath(find_link))
        elif "://" in find_link:
            return Link(find_link)
        raise ValueError(f"Invalid find link or non-existing path: {find_link}")

    def _build_source_request(
        self, source: Source, package_name: str
    ) -> tuple[Link, bool]:
        """Build ``(location_link, expand)`` for one source entry."""
        if source["type"] == "index":
            return self._build_index_page_link(source["url"], package_name), False
        return self._build_find_link(source["url"]), True

    def _evaluate_links(
        self, links: Iterable[Link], evaluator: Evaluator
    ) -> Iterable[Package]:
        return filter(None, map(evaluator.evaluate_link, links))

    def _evaluate_packages(
        self,
        packages: Iterable[Package],
        requirement: packaging.requirements.Requirement,
        allow_prereleases: bool | None = None,
    ) -> Iterable[Package]:
        evaluator = functools.partial(
            evaluate_package,
            requirement=requirement,
            allow_prereleases=allow_prereleases,
        )
        first_iter, second_iter = itertools.tee(packages)
        check, it = itertools.tee(filter(evaluator, first_iter))
        if next(check, None) is None and allow_prereleases is None:
            # Allow prereleases if they are all the index has.
            evaluator = functools.partial(
                evaluate_package,
                requirement=requirement,
                allow_prereleases=True,
            )
            it = filter(evaluator, second_iter)
        return it

    def _sort_key(self, package: Package) -> tuple:
        """The key for sort, package with the largest value is the most preferred."""
        link = package.link
        pri = len(self._tag_priorities) + 1  # default priority for sdist.
        build_tag: BuildTag = ()
        prefer_binary = False
        if link.is_wheel:
            *_, build_tag, file_tags = parse_wheel_filename(link.filename)
            pri = min(
                (self._tag_priorities.get(tag, pri - 1) for tag in file_tags),
                default=pri - 1,
            )
            if (
                canonicalize_name(package.name) in self.prefer_binary
                or ":all:" in self.prefer_binary
            ):
                prefer_binary = True

        return (
            -int(link.is_yanked),
            int(prefer_binary),
            parse_version(package.version) if package.version is not None else 0,
            -pri,
            build_tag,
        )

    def _sort_source_packages(
        self, per_source_packages: Iterable[Iterable[Package]]
    ) -> Iterable[Package]:
        """Combine and sort packages across sources respecting ``respect_source_order``."""
        if self.respect_source_order:
            return itertools.chain.from_iterable(
                sorted(result, key=self._sort_key, reverse=True)
                for result in per_source_packages
            )
        all_packages = itertools.chain.from_iterable(per_source_packages)
        return sorted(all_packages, key=self._sort_key, reverse=True)

    @staticmethod
    def _coerce_requirement(
        requirement: packaging.requirements.Requirement | str,
    ) -> packaging.requirements.Requirement:
        if isinstance(requirement, str):
            return packaging.requirements.Requirement(requirement)
        return requirement

    @staticmethod
    def _resolve_allow_yanked(
        requirement: packaging.requirements.Requirement,
        allow_yanked: bool | None,
    ) -> bool:
        if allow_yanked is None:
            return is_equality_specifier(requirement.specifier)
        return allow_yanked


class PackageFinder(_BasePackageFinder):
    """The main class for the unearth package.

    Args:
        session: The session to use for the finder.
            If not provided, a temporary session will be created.
        index_urls: The index URLs to search for packages.
        find_links: The links to search for packages.
        trusted_hosts:: The trusted hosts.
        target_python: The links must match
            the target Python
        ignore_compatibility: Whether to ignore the compatibility check
        no_binary: The names of the packages to disallow wheels
        only_binary: The names of the packages to disallow non-wheels
        prefer_binary: The names of the packages to prefer binary
            distributions even if newer sdist pacakges exist.
        respect_source_order: If True, packages from the source coming earlier
            are more preferred, even if they have lower versions.
        verbosity: The verbosity level.
        exclude_newer_than: A datetime that when provided, excludes any version
            newer than it.
    """

    def __init__(
        self,
        session: Fetcher | None = None,
        *,
        index_urls: Iterable[str] = (),
        find_links: Iterable[str] = (),
        trusted_hosts: Iterable[str] = (),
        target_python: TargetPython | None = None,
        ignore_compatibility: bool = False,
        no_binary: Iterable[str] = (),
        only_binary: Iterable[str] = (),
        prefer_binary: Iterable[str] = (),
        respect_source_order: bool = False,
        verbosity: int = 0,
        exclude_newer_than: datetime | None = None,
    ) -> None:
        super().__init__(
            index_urls=index_urls,
            find_links=find_links,
            trusted_hosts=trusted_hosts,
            target_python=target_python,
            ignore_compatibility=ignore_compatibility,
            no_binary=no_binary,
            only_binary=only_binary,
            prefer_binary=prefer_binary,
            respect_source_order=respect_source_order,
            verbosity=verbosity,
            exclude_newer_than=exclude_newer_than,
        )
        _check_legacy_session(session)
        self._session = session

    @property
    def session(self) -> Fetcher:
        if self._session is None:
            session = PyPIClient(trusted_hosts=self.trusted_hosts)
            session.auth = MultiDomainBasicAuth(index_urls=self._index_urls())
            atexit.register(session.close)
            self._session = session
        return self._session

    def _evaluate_hashes(
        self, packages: Iterable[Package], hashes: dict[str, list[str]]
    ) -> Iterable[Package]:
        evaluator = functools.partial(
            validate_hashes, hashes=hashes, session=self.session
        )
        return filter(evaluator, packages)

    def _find_packages(
        self, package_name: str, allow_yanked: bool = False
    ) -> Iterable[Package]:
        """Find all packages with the given name.

        Args:
            package_name: The desired package name
            allow_yanked: Whether to allow yanked candidates.

        Returns:
            The packages with the given name, sorted by best match.
        """
        evaluator = self.build_evaluator(package_name, allow_yanked)

        def find_one_source(source: Source) -> Iterable[Package]:
            link, expand = self._build_source_request(source, package_name)
            return self._evaluate_links(
                collect_links_from_location(
                    self.session, link, expand=expand, headers=self.headers
                ),
                evaluator,
            )

        return self._sort_source_packages(map(find_one_source, self.sources))

    def find_all_packages(
        self,
        package_name: str,
        allow_yanked: bool = False,
        hashes: dict[str, list[str]] | None = None,
    ) -> Sequence[Package]:
        """Find all packages with the given package name, best match first.

        Args:
            package_name (str): The desired package name
            allow_yanked (bool): Whether to allow yanked candidates.
            hashes (dict[str, list[str]]|None): The hashes to filter on.

        Returns:
            Sequence[Package]: The packages list sorted by best match
        """
        return LazySequence(
            self._evaluate_hashes(
                self._find_packages(package_name, allow_yanked), hashes=hashes or {}
            )
        )

    def _find_packages_from_requirement(
        self,
        requirement: packaging.requirements.Requirement,
        allow_yanked: bool | None = None,
    ) -> Generator[Package, None, None]:
        resolved_yanked = self._resolve_allow_yanked(requirement, allow_yanked)
        if requirement.url:
            yield Package(requirement.name, None, link=Link(requirement.url))
        else:
            yield from self._find_packages(requirement.name, resolved_yanked)

    def find_matches(
        self,
        requirement: packaging.requirements.Requirement | str,
        allow_yanked: bool | None = None,
        allow_prereleases: bool | None = None,
        hashes: dict[str, list[str]] | None = None,
    ) -> Sequence[Package]:
        """Find all packages matching the given requirement, best match first.

        Args:
            requirement: A packaging.requirements.Requirement
                instance or a string to construct it.
            allow_yanked (bool|None): Whether to allow yanked candidates,
                or None to infer from the specifier.
            allow_prereleases (bool|None): Whether to allow prereleases,
                or None to infer from the specifier.
            hashes (dict[str, list[str]]|None): The hashes to filter on.

        Returns:
            Sequence[Package]: The packages sorted by best match
        """
        requirement = self._coerce_requirement(requirement)
        return LazySequence(
            self._evaluate_hashes(
                self._evaluate_packages(
                    self._find_packages_from_requirement(requirement, allow_yanked),
                    requirement,
                    allow_prereleases,
                ),
                hashes=hashes or {},
            )
        )

    def find_best_match(
        self,
        requirement: packaging.requirements.Requirement | str,
        allow_yanked: bool | None = None,
        allow_prereleases: bool | None = None,
        hashes: dict[str, list[str]] | None = None,
    ) -> BestMatch:
        """Find the best match for the given requirement.

        Args:
            requirement: A packaging.requirements.Requirement
                instance or a string to construct it.
            allow_yanked (bool|None): Whether to allow yanked candidates,
                or None to infer from the specifier.
            allow_prereleases (bool|None): Whether to allow prereleases,
                or None to infer from the specifier.
            hashes (dict[str, list[str]]|None): The hashes to filter on.

        Returns:
            BestMatch: The best match
        """
        requirement = self._coerce_requirement(requirement)
        packages = self._find_packages_from_requirement(requirement, allow_yanked)
        first_iter, second_iter = itertools.tee(packages)
        candidates = LazySequence(first_iter)
        applicable_candidates = LazySequence(
            self._evaluate_hashes(
                self._evaluate_packages(second_iter, requirement, allow_prereleases),
                hashes=hashes or {},
            )
        )
        best_match = next(iter(applicable_candidates), None)
        return BestMatch(best_match, applicable_candidates, candidates)

    def download_and_unpack(
        self,
        link: Link,
        location: str | pathlib.Path,
        download_dir: str | pathlib.Path | None = None,
        hashes: dict[str, list[str]] | None = None,
        download_reporter: DownloadReporter = noop_download_reporter,
        unpack_reporter: UnpackReporter = noop_unpack_reporter,
    ) -> pathlib.Path:
        """Download and unpack the package at the given link.

        If the link is a remote link, it will be downloaded to the ``download_dir``.
        Then, if the link is a wheel, the path of wheel file will be returned,
        otherwise it will be unpacked to the destination. Specially, if the link refers
        to a local directory, the path will be returned directly, otherwise the unpacked
        source path will be returned. And if the link has a subdirectory fragment, the
        subdirectory will be returned.

        Args:
            link (Link): The link to download
            location: The destination directory
            download_dir: The directory to download to, or None to use a
                temporary directory created by unearth.
            hashes (dict[str, list[str]]|None): The optional hash dict for validation.
            download_reporter (DownloadReporter): The download reporter for progress
                reporting. By default, it does nothing.
            unpack_reporter (UnpackReporter): The unpack reporter for progress
                reporting. By default, it does nothing.

        Returns:
            The path to the installable file or directory.
        """
        if hashes is None:
            hashes = link.hash_option

        with contextlib.ExitStack() as stack:
            if download_dir is None:
                download_dir = stack.enter_context(
                    TemporaryDirectory(prefix="unearth-download-")
                )
            file = unpack_link(
                self.session,
                link,
                pathlib.Path(download_dir),
                pathlib.Path(location),
                hashes,
                verbosity=self.verbosity,
                download_reporter=download_reporter,
                unpack_reporter=unpack_reporter,
            )
        return file.joinpath(link.subdirectory) if link.subdirectory else file

    def download(
        self,
        link: Link,
        location: str | pathlib.Path,
        hashes: dict[str, list[str]] | None = None,
        download_reporter: DownloadReporter = noop_download_reporter,
    ) -> pathlib.Path:
        """Download the package at the given link without unpacking it.

        Args:
            link: The link to download.
            location: The directory to download the artifact to.
            hashes: The optional hash dict for validation.
            download_reporter: The download reporter for progress reporting.

        Returns:
            The path to the downloaded artifact.
        """
        if hashes is None:
            hashes = link.hash_option
        return download_link(
            self.session,
            link,
            pathlib.Path(location),
            hashes,
            download_reporter,
        )


class AsyncPackageFinder(_BasePackageFinder):
    """Async counterpart to :class:`PackageFinder`.

    Accepts any :class:`~unearth.fetchers.AsyncFetcher` implementation such as
    :class:`~unearth.fetchers.AsyncPyPIClient` (httpx2) or a custom adapter
    wrapping another async HTTP library (e.g., ``aiohttp`` or ``httpx``).
    When no ``session`` is provided, creates an :class:`AsyncPyPIClient` lazily
    (use as ``async with AsyncPackageFinder(...) as finder:`` or call
    ``await finder.aclose()`` to close it cleanly).
    """

    def __init__(
        self,
        session: AsyncFetcher | None = None,
        *,
        index_urls: Iterable[str] = (),
        find_links: Iterable[str] = (),
        trusted_hosts: Iterable[str] = (),
        target_python: TargetPython | None = None,
        ignore_compatibility: bool = False,
        no_binary: Iterable[str] = (),
        only_binary: Iterable[str] = (),
        prefer_binary: Iterable[str] = (),
        respect_source_order: bool = False,
        verbosity: int = 0,
        exclude_newer_than: datetime | None = None,
    ) -> None:
        super().__init__(
            index_urls=index_urls,
            find_links=find_links,
            trusted_hosts=trusted_hosts,
            target_python=target_python,
            ignore_compatibility=ignore_compatibility,
            no_binary=no_binary,
            only_binary=only_binary,
            prefer_binary=prefer_binary,
            respect_source_order=respect_source_order,
            verbosity=verbosity,
            exclude_newer_than=exclude_newer_than,
        )
        self._session = session
        self._owns_session = session is None

    @property
    def session(self) -> AsyncFetcher:
        if self._session is None:
            session = AsyncPyPIClient(trusted_hosts=self.trusted_hosts)
            session.auth = MultiDomainBasicAuth(index_urls=self._index_urls())
            self._session = session
        return self._session

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the internally created async session, if any."""
        if self._owns_session and self._session is not None:
            aclose = getattr(self._session, "aclose", None)
            if aclose is not None:
                await aclose()
            self._session = None

    async def _evaluate_hashes(
        self, packages: Iterable[Package], hashes: dict[str, list[str]]
    ) -> list[Package]:
        if not hashes:
            return list(packages)
        result: list[Package] = []
        for pkg in packages:
            if await async_validate_hashes(pkg, hashes, self.session):
                result.append(pkg)
        return result

    async def _find_packages(
        self, package_name: str, allow_yanked: bool = False
    ) -> list[Package]:
        evaluator = self.build_evaluator(package_name, allow_yanked)

        async def find_one_source(source: Source) -> list[Package]:
            link, expand = await asyncio.to_thread(
                self._build_source_request, source, package_name
            )
            links = await async_collect_links_from_location(
                self.session, link, expand=expand, headers=self.headers
            )
            return list(self._evaluate_links(links, evaluator))

        tasks = [
            asyncio.create_task(find_one_source(source)) for source in self.sources
        ]
        try:
            per_source = await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        return list(self._sort_source_packages(per_source))

    async def find_all_packages(
        self,
        package_name: str,
        allow_yanked: bool = False,
        hashes: dict[str, list[str]] | None = None,
    ) -> Sequence[Package]:
        """Find all packages with the given package name, best match first."""
        packages = await self._find_packages(package_name, allow_yanked)
        return await self._evaluate_hashes(packages, hashes=hashes or {})

    async def _find_packages_from_requirement(
        self,
        requirement: packaging.requirements.Requirement,
        allow_yanked: bool | None = None,
    ) -> list[Package]:
        resolved_yanked = self._resolve_allow_yanked(requirement, allow_yanked)
        if requirement.url:
            return [Package(requirement.name, None, link=Link(requirement.url))]
        return await self._find_packages(requirement.name, resolved_yanked)

    async def find_matches(
        self,
        requirement: packaging.requirements.Requirement | str,
        allow_yanked: bool | None = None,
        allow_prereleases: bool | None = None,
        hashes: dict[str, list[str]] | None = None,
    ) -> Sequence[Package]:
        """Find all packages matching the given requirement, best match first."""
        requirement = self._coerce_requirement(requirement)
        packages = await self._find_packages_from_requirement(requirement, allow_yanked)
        matched = self._evaluate_packages(packages, requirement, allow_prereleases)
        return await self._evaluate_hashes(matched, hashes=hashes or {})

    async def find_best_match(
        self,
        requirement: packaging.requirements.Requirement | str,
        allow_yanked: bool | None = None,
        allow_prereleases: bool | None = None,
        hashes: dict[str, list[str]] | None = None,
    ) -> BestMatch:
        """Find the best match for the given requirement."""
        requirement = self._coerce_requirement(requirement)
        candidates = await self._find_packages_from_requirement(
            requirement, allow_yanked
        )
        matched = self._evaluate_packages(candidates, requirement, allow_prereleases)
        applicable = await self._evaluate_hashes(matched, hashes=hashes or {})
        best_match = applicable[0] if applicable else None
        return BestMatch(best_match, applicable, candidates)

    async def download_and_unpack(
        self,
        link: Link,
        location: str | pathlib.Path,
        download_dir: str | pathlib.Path | None = None,
        hashes: dict[str, list[str]] | None = None,
        download_reporter: DownloadReporter = noop_download_reporter,
        unpack_reporter: UnpackReporter = noop_unpack_reporter,
    ) -> pathlib.Path:
        """Download and unpack the package at the given link asynchronously."""
        if hashes is None:
            hashes = link.hash_option

        async with contextlib.AsyncExitStack() as stack:
            if download_dir is None:
                download_dir = await stack.enter_async_context(
                    _async_temporary_directory(prefix="unearth-download-")
                )
            file = await async_unpack_link(
                self.session,
                link,
                pathlib.Path(download_dir),
                pathlib.Path(location),
                hashes,
                verbosity=self.verbosity,
                download_reporter=download_reporter,
                unpack_reporter=unpack_reporter,
            )
        return file.joinpath(link.subdirectory) if link.subdirectory else file

    async def download(
        self,
        link: Link,
        location: str | pathlib.Path,
        hashes: dict[str, list[str]] | None = None,
        download_reporter: DownloadReporter = noop_download_reporter,
    ) -> pathlib.Path:
        """Download the package at the given link asynchronously without unpacking it."""
        if hashes is None:
            hashes = link.hash_option
        return await async_download_link(
            self.session,
            link,
            pathlib.Path(location),
            hashes,
            download_reporter,
        )
