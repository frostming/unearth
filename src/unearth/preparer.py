"""Unpack the link to an installed wheel or source."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import functools
import hashlib
import logging
import mimetypes
import os
import shutil
import stat
import tarfile
import tempfile
import threading
import time
import zipfile
from collections.abc import Iterable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import IO, TYPE_CHECKING, Any, cast

import httpx2

from unearth.errors import HashMismatchError, UnpackError
from unearth.fetchers import AsyncFetcher, Fetcher
from unearth.fetchers.base import (
    ResponseStatusLike,
    await_uninterruptible,
    get_header,
    get_response_reason,
)
from unearth.link import Link
from unearth.utils import (
    BZ2_EXTENSIONS,
    TAR_EXTENSIONS,
    XZ_EXTENSIONS,
    ZIP_EXTENSIONS,
    display_path,
    format_size,
    iter_with_callback,
)
from unearth.vcs import vcs_support

# Capture os.replace at import time for atomic publication of temporary download
# files, keeping module-level os.replace used by _finalize_downloaded_artifact
# independently patchable in tests.
_os_replace = os.replace
_WIN_REPLACE_RETRY_ERRORS = frozenset({5, 32})  # ERROR_ACCESS_DENIED, SHARING_VIOLATION
_WIN_REPLACE_LOCK = threading.Lock()
WRITE_BUFFER_SIZE = 64 * 1024


def _atomic_replace(src: Path, dst: Path) -> None:
    """Atomically replace ``dst`` with ``src``.

    On Windows, concurrent ``MoveFileExW`` calls or transient readers/scanners
    holding ``dst`` can raise ``PermissionError`` (WinError 5 or 32). Serialize
    in-process renames and retry briefly on those transient sharing errors.
    """
    if os.name != "nt":
        _os_replace(src, dst)
        return

    delay = 0.005
    for attempt in range(10):
        try:
            with _WIN_REPLACE_LOCK:
                _os_replace(src, dst)
            return
        except PermissionError as exc:
            if (
                getattr(exc, "winerror", None) not in _WIN_REPLACE_RETRY_ERRORS
                or attempt == 9
            ):
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.1)


HTTPErrors: tuple[type[Exception], ...] = (httpx2.HTTPError,)
try:
    from requests import HTTPError

    HTTPErrors += (HTTPError,)
except ModuleNotFoundError:
    pass

if TYPE_CHECKING:
    from typing import Protocol

    class DownloadReporter(Protocol):
        def __call__(self, link: Link, completed: int, total: int | None) -> None: ...

    class UnpackReporter(Protocol):
        def __call__(
            self, filename: Path, completed: int, total: int | None
        ) -> None: ...


def noop_download_reporter(link: Link, completed: int, total: int | None) -> None:
    pass


def noop_unpack_reporter(filename: Path, completed: int, total: int | None) -> None:
    pass


READ_CHUNK_SIZE = 8192
logger = logging.getLogger(__name__)


def current_umask() -> int:
    """Get the current umask, which can only be read by setting it."""
    mask = os.umask(0)
    os.umask(mask)
    return mask


def set_extracted_file_to_default_mode_plus_executable(path: str) -> None:
    """
    Make file present at path have execute for user/group/world
    (chmod +x) is no-op on windows per python docs
    """
    os.chmod(path, (0o777 & ~current_umask() | 0o111))


def zip_item_is_executable(info: zipfile.ZipInfo) -> bool:
    mode = info.external_attr >> 16
    # if mode and regular file and any execute permissions for
    # user/group/world?
    return bool(mode and stat.S_ISREG(mode) and mode & 0o111)


def is_within_directory(directory: str | Path, path: str | Path) -> bool:
    try:
        Path(os.path.realpath(path)).relative_to(os.path.realpath(directory))
    except ValueError:
        return False
    return True


def safe_makedirs(dest_dir: str | Path, location: str | Path) -> None:
    """Create directory, then verify the resolved path is still within location.

    The post-creation check is necessary because ``is_within_directory`` uses
    ``os.path.realpath``, which cannot resolve symlinks along a path that does
    not yet exist.  A malicious archive can first extract a symlink pointing
    outside ``location`` and then reference a path through that symlink.  By
    re-checking *after* ``os.makedirs`` has materialised the directory (and
    any intermediate symlinks have landed on disk), we catch traversals that
    the pre-creation check misses.
    """
    os.makedirs(dest_dir, exist_ok=True)
    if not is_within_directory(location, dest_dir):
        raise UnpackError(
            f"Path traversal detected: {dest_dir!r} resolves outside "
            f"target directory ({location!r})"
        )


def split_leading_dir(path: str) -> list[str]:
    path = path.lstrip("/").lstrip("\\")
    if "/" in path and (
        ("\\" in path and path.find("/") < path.find("\\")) or "\\" not in path
    ):
        return path.split("/", 1)
    elif "\\" in path:
        return path.split("\\", 1)
    else:
        return [path, ""]


def has_leading_dir(paths: Iterable[str]) -> bool:
    """Returns true if all the paths have the same leading path name
    (i.e., everything is in one subdirectory in an archive)"""
    common_prefix = None
    for path in paths:
        prefix, _ = split_leading_dir(path)
        if not prefix:
            return False
        elif common_prefix is None:
            common_prefix = prefix
        elif prefix != common_prefix:
            return False
    return True


class HashValidator:
    """Validate the hashes of a file."""

    def __init__(self, package_link: Link, hashes: dict[str, list[str]] | None) -> None:
        if hashes is not None:
            # Always sort the hash values for better comparison.
            hashes = {k: sorted(value) for k, value in hashes.items()}
        self.allowed = hashes
        self.package_link = package_link
        self.got = {}
        if hashes is not None:
            for name in hashes:
                try:
                    self.got[name] = hashlib.new(name)
                except (TypeError, ValueError):
                    raise UnpackError(f"Unknown hash name: {name!r}") from None

    def update(self, chunk: bytes) -> None:
        for hasher in self.got.values():
            hasher.update(chunk)

    def validate(self) -> None:
        if not self.allowed:
            return
        gots: dict[str, str] = {}
        for name, hash_list in self.allowed.items():
            got = self.got[name].hexdigest()
            if got in hash_list:
                return
            gots[name] = got
        raise HashMismatchError(self.package_link, self.allowed, gots)

    def validate_path(self, path: Path) -> None:
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(READ_CHUNK_SIZE), b""):
                self.update(chunk)
        self.validate()


def _check_downloaded(path: Path, hashes: dict[str, list[str]] | None) -> bool:
    """Check if the file has been downloaded and matches ``hashes``.

    Leaves stale or mismatched files in place rather than unlinking them so
    concurrent downloads cannot delete an artifact just published via atomic
    ``os.replace()`` by another caller.
    """
    if not path.is_file():
        return False
    try:
        HashValidator(Link.from_path(path), hashes).validate_path(path)
    except FileNotFoundError:
        return False
    except HashMismatchError:
        logger.debug("File exists at %s, but the hashes don't match", path)
        return False
    logger.debug("The file is already downloaded: %s", path)
    return True


def unpack_archive(
    archive: Path, dest: Path, reporter: UnpackReporter = noop_unpack_reporter
) -> None:
    content_type = mimetypes.guess_type(str(archive))[0]
    if (
        content_type == "application/zip"
        or zipfile.is_zipfile(archive)
        or archive.suffix.lower() in ZIP_EXTENSIONS
    ):
        _unzip_archive(archive, dest, reporter=reporter)
    elif (
        content_type == "application/x-gzip"
        or tarfile.is_tarfile(archive)
        or archive.suffix.lower() in (TAR_EXTENSIONS + XZ_EXTENSIONS + BZ2_EXTENSIONS)
    ):
        _untar_archive(archive, dest, reporter=reporter)
    else:
        raise UnpackError(f"Unknown archive type: {archive.name}")


def _unzip_archive(filename: Path, location: Path, reporter: UnpackReporter) -> None:
    os.makedirs(location, exist_ok=True)
    with zipfile.ZipFile(filename, allowZip64=True) as zip:
        leading = has_leading_dir(zip.namelist())
        callback = functools.partial(reporter, filename, total=len(zip.infolist()))
        for info in iter_with_callback(zip.infolist(), callback):
            name = info.filename
            fn = name
            if leading:
                fn = split_leading_dir(name)[1]
            fn = os.path.join(location, fn)
            dir = os.path.dirname(fn)
            if not is_within_directory(location, fn):
                message = (
                    f"The zip file ({filename}) has a file ({fn}) trying to install "
                    f"outside target directory ({location})"
                )
                raise UnpackError(message)
            if fn.endswith(("/", "\\")):
                # A directory
                safe_makedirs(fn, location)
            else:
                safe_makedirs(dir, location)
                # Don't use read() to avoid allocating an arbitrarily large
                # chunk of memory for the file's content
                with zip.open(name) as fp, open(fn, "wb") as destfp:
                    shutil.copyfileobj(fp, destfp)

                if zip_item_is_executable(info):
                    set_extracted_file_to_default_mode_plus_executable(fn)


def _untar_archive(filename: Path, location: Path, reporter: UnpackReporter) -> None:
    """Untar the file (with path `filename`) to the destination `location`."""
    os.makedirs(location, exist_ok=True)
    lower_fn = str(filename).lower()
    if lower_fn.endswith((".gz", ".tgz")):
        mode = "r:gz"
    elif lower_fn.endswith(BZ2_EXTENSIONS):
        mode = "r:bz2"
    elif lower_fn.endswith(XZ_EXTENSIONS):
        mode = "r:xz"
    elif lower_fn.endswith(".tar"):
        mode = "r"
    else:
        logger.warning(
            "Cannot determine compression type for file %s",
            filename,
        )
        mode = "r:*"
    with tarfile.open(filename, mode, encoding="utf-8") as tar:  # type: ignore[call-overload]
        leading = has_leading_dir([member.name for member in tar.getmembers()])
        callback = functools.partial(reporter, filename, total=len(tar.getmembers()))
        for member in iter_with_callback(tar.getmembers(), callback):
            fn = member.name
            if leading:
                fn = split_leading_dir(fn)[1]
            path = os.path.join(location, fn)
            if not is_within_directory(location, path):
                message = (
                    f"The tar file ({filename}) has a file ({path}) trying to install "
                    f"outside target directory ({location})"
                )
                raise UnpackError(message)
            if member.isdir():
                safe_makedirs(path, location)
            elif member.issym():
                if os.path.isabs(member.linkname):
                    link_target = member.linkname
                else:
                    link_target = os.path.join(os.path.dirname(path), member.linkname)
                if not is_within_directory(location, link_target):
                    logger.warning(
                        "In the tar file %s the member %s -> %s points outside %s, skipping",
                        filename,
                        member.name,
                        member.linkname,
                        location,
                    )
                    continue
                try:
                    tar._extract_member(member, path)
                except Exception as exc:  # noqa: BLE001
                    # Some corrupt tar files seem to produce this
                    # (specifically bad symlinks)
                    logger.warning(
                        "In the tar file %s the member %s is invalid: %s",
                        filename,
                        member.name,
                        exc,
                    )
                    continue
            else:
                try:
                    fp = tar.extractfile(member)
                except (KeyError, AttributeError) as exc:
                    # Some corrupt tar files seem to produce this
                    # (specifically bad symlinks)
                    logger.warning(
                        "In the tar file %s the member %s is invalid: %s",
                        filename,
                        member.name,
                        exc,
                    )
                    continue
                safe_makedirs(os.path.dirname(path), location)
                assert fp is not None
                with open(path, "wb") as destfp:
                    shutil.copyfileobj(fp, destfp)
                fp.close()
                # Update the timestamp (useful for cython compiled files)
                tar.utime(member, path)
                # member have any execute permissions for user/group/world?
                if member.mode & 0o111:
                    set_extracted_file_to_default_mode_plus_executable(path)


def _finalize_downloaded_artifact(
    artifact: Path,
    link: Link,
    location: Path,
    unpack_reporter: UnpackReporter,
) -> Path:
    """Move wheel or unpack sdist into ``location`` (shared by sync & async)."""
    if artifact.is_dir():
        return artifact
    if link.is_wheel:
        if link.is_file:
            # Use the local file directly
            return artifact
        target_file = location / link.filename
        if target_file != artifact:
            # For wheels downloaded from remote locations, move it to the destination.
            try:
                os.replace(artifact, target_file)
            except OSError as error:
                if error.errno != errno.EXDEV:
                    raise
                with TemporaryDirectory(dir=location) as temp_dir:
                    temp_file = Path(temp_dir) / artifact.name
                    shutil.copy2(artifact, temp_file)
                    os.replace(temp_file, target_file)
                artifact.unlink()
        return target_file

    unpack_archive(artifact, location, reporter=unpack_reporter)
    return location


def _prepare_download_response(resp: ResponseStatusLike, link: Link) -> int | None:
    """Validate response status, log download metadata, and return total size."""
    if not (200 <= resp.status_code < 300):
        reason = get_response_reason(resp)
        detail = f"HTTP {resp.status_code} {reason}".strip()
        raise UnpackError(f"Download failed: {detail} for {link.redacted}")
    content_length = get_header(resp.headers, "Content-Length")
    try:
        total: int | None = int(content_length) if content_length is not None else None
    except (ValueError, TypeError):
        total = None
    if getattr(resp, "from_cache", False):
        logger.info("Using cached %s", link)
    else:
        size = format_size(content_length or "")
        logger.info("Downloading %s (%s)", link, size)
    return total


class _DownloadProgress:
    """Shared sans-I/O state tracking download progress and hash validation."""

    def __init__(
        self,
        link: Link,
        validator: HashValidator,
        reporter: DownloadReporter,
        total: int | None,
    ) -> None:
        self._link = link
        self._validator = validator
        self._reporter = reporter
        self._total = total
        self.completed = 0

    def record_chunk(self, chunk: bytes) -> None:
        self._validator.update(chunk)
        self.completed += len(chunk)
        self._reporter(self._link, self.completed, self._total)


def _create_temp_download_file(
    download_dir: Path, filename: str
) -> tuple[Path, IO[bytes]]:
    """Create a unique temporary file in ``download_dir`` for atomic publishing."""
    tmp = tempfile.NamedTemporaryFile(  # noqa: SIM115
        mode="wb",
        prefix=f".{filename}.",
        suffix=".tmp",
        dir=download_dir,
        delete=False,
    )
    return Path(tmp.name), tmp


def _cleanup_temp_file(temp_path: Path) -> None:
    with contextlib.suppress(FileNotFoundError):
        temp_path.unlink()


class _AsyncTempFileWriter:
    """Cancellation-safe worker-thread writer for atomic async file downloads.

    All filesystem operations (open, write, close, atomic replace, cleanup)
    execute on worker threads under a shared lock so task cancellation cannot
    leak file descriptors or leave partial artifacts behind.
    """

    def __init__(self, download_dir: Path, filename: str) -> None:
        self._download_dir = download_dir
        self._filename = filename
        self._temp_path: Path | None = None
        self._file: IO[bytes] | None = None
        self._published = False
        self._aborted = False
        self._lock = threading.Lock()
        self._in_flight: asyncio.Task[Any] | None = None
        self._abort_task: asyncio.Task[None] | None = None

    def _open_sync(self) -> None:
        with self._lock:
            if self._aborted:
                return
            temp_path, file_obj = _create_temp_download_file(
                self._download_dir, self._filename
            )
            if self._aborted:
                file_obj.close()
                _cleanup_temp_file(temp_path)
                return
            self._temp_path = temp_path
            self._file = file_obj

    def _write_sync(self, data: bytes) -> None:
        with self._lock:
            if self._aborted or self._file is None:
                return
            self._file.write(data)

    def _close_sync(self) -> None:
        with self._lock:
            file_obj, self._file = self._file, None
            if file_obj is not None:
                file_obj.close()

    def _publish_sync(self, artifact: Path) -> None:
        with self._lock:
            file_obj, self._file = self._file, None
            if file_obj is not None:
                file_obj.close()
            if self._aborted or self._temp_path is None:
                return
            _atomic_replace(self._temp_path, artifact)
            self._published = True

    def _abort_sync(self) -> None:
        with self._lock:
            self._aborted = True
            file_obj, self._file = self._file, None
            if file_obj is not None:
                file_obj.close()
            if not self._published and self._temp_path is not None:
                _cleanup_temp_file(self._temp_path)
                self._temp_path = None

    async def _run_worker(self, func: Any, *args: Any) -> Any:
        task: asyncio.Task[Any] = asyncio.ensure_future(asyncio.to_thread(func, *args))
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

    async def open(self) -> None:
        await self._run_worker(self._open_sync)

    async def write(self, data: bytes) -> None:
        if data:
            await self._run_worker(self._write_sync, data)

    async def close(self) -> None:
        await self._run_worker(self._close_sync)

    async def publish(self, artifact: Path) -> None:
        await self._run_worker(self._publish_sync, artifact)

    async def abort(self) -> None:
        self._aborted = True
        if self._abort_task is None:
            in_flight, self._in_flight = self._in_flight, None

            async def _finish() -> None:
                if in_flight is not None:
                    with contextlib.suppress(BaseException):
                        await in_flight
                if not self._published:
                    await asyncio.to_thread(self._abort_sync)

            self._abort_task = asyncio.ensure_future(_finish())
        await await_uninterruptible(self._abort_task)


def _prepare_local_download(
    link: Link,
    download_dir: Path,
    hashes: dict[str, list[str]] | None,
    validator: HashValidator,
) -> tuple[Path, bool]:
    """Handle local files or already-cached remote artifacts.

    Returns ``(artifact_path, needs_network_download)``.
    """
    if link.is_file:
        if link.file_path.is_dir():
            logger.info(
                "The file %s is a local directory, use it directly",
                display_path(link.file_path),
            )
            return link.file_path, False
        artifact = link.file_path
        validator.validate_path(artifact)
        return artifact, False

    download_dir.mkdir(parents=True, exist_ok=True)
    artifact = download_dir / link.filename
    if _check_downloaded(artifact, hashes):
        return artifact, False
    return artifact, True


def unpack_link(
    session: Fetcher,
    link: Link,
    download_dir: Path,
    location: Path,
    hashes: dict[str, list[str]] | None = None,
    verbosity: int = 0,
    download_reporter: DownloadReporter = noop_download_reporter,
    unpack_reporter: UnpackReporter = noop_unpack_reporter,
) -> Path:
    """Unpack link into location.

    The link can be a VCS link or a file link.

    Args:
        session (Fetcher): the requests session
        link (Link): the link to unpack
        download_dir (Path): the directory to download the file to
        location (Path): the destination directory
        hashes (dict[str, list[str]]|None): Optional hash dict for validation
        progress_bar (bool): whether to show the progress bar

    Returns:
        Path: the path to the unpacked file or directory
    """
    location.parent.mkdir(parents=True, exist_ok=True)
    if link.is_vcs:
        backend = vcs_support.get_backend(cast(str, link.vcs), verbosity=verbosity)
        download_reporter(link, 0, 1)
        backend.fetch(link, location)
        download_reporter(link, 1, 1)
        return location

    artifact = download_link(
        session,
        link,
        download_dir,
        hashes,
        download_reporter=download_reporter,
    )
    return _finalize_downloaded_artifact(artifact, link, location, unpack_reporter)


def download_link(
    session: Fetcher,
    link: Link,
    download_dir: Path,
    hashes: dict[str, list[str]] | None = None,
    download_reporter: DownloadReporter = noop_download_reporter,
) -> Path:
    """Download an artifact link without unpacking it.

    Streams into a unique temporary file in ``download_dir``, validates hashes,
    and publishes atomically via ``os.replace()`` so interrupted, failed, or
    concurrent downloads never leave partial files at the target path.
    """
    if link.is_vcs:
        raise UnpackError("VCS links cannot be downloaded without unpacking")

    validator = HashValidator(link, hashes)
    artifact, needs_download = _prepare_local_download(
        link, download_dir, hashes, validator
    )
    if needs_download:
        with session.get_stream(link.normalized) as resp:
            total = _prepare_download_response(resp, link)
            progress = _DownloadProgress(link, validator, download_reporter, total)
            temp_path, f = _create_temp_download_file(download_dir, link.filename)
            published = False
            try:
                with f:
                    for chunk in resp.iter_bytes(chunk_size=READ_CHUNK_SIZE):
                        if chunk:
                            f.write(chunk)
                            progress.record_chunk(chunk)
                validator.validate()
                _atomic_replace(temp_path, artifact)
                published = True
            finally:
                if not published:
                    _cleanup_temp_file(temp_path)
    return artifact


async def async_unpack_link(
    session: AsyncFetcher,
    link: Link,
    download_dir: Path,
    location: Path,
    hashes: dict[str, list[str]] | None = None,
    verbosity: int = 0,
    download_reporter: DownloadReporter = noop_download_reporter,
    unpack_reporter: UnpackReporter = noop_unpack_reporter,
) -> Path:
    """Async counterpart to :func:`unpack_link`.

    Worker-thread VCS checkout and archive extraction operations are drained
    before ``CancelledError`` propagates so callers do not delete temporary
    download directories or observe mutations after cancellation returns.
    """
    await await_uninterruptible(
        asyncio.to_thread(location.parent.mkdir, parents=True, exist_ok=True)
    )
    if link.is_vcs:
        backend = vcs_support.get_backend(cast(str, link.vcs), verbosity=verbosity)
        download_reporter(link, 0, 1)
        await await_uninterruptible(asyncio.to_thread(backend.fetch, link, location))
        download_reporter(link, 1, 1)
        return location

    artifact = await async_download_link(
        session,
        link,
        download_dir,
        hashes,
        download_reporter=download_reporter,
    )
    return await await_uninterruptible(
        asyncio.to_thread(
            _finalize_downloaded_artifact, artifact, link, location, unpack_reporter
        )
    )


async def async_download_link(
    session: AsyncFetcher,
    link: Link,
    download_dir: Path,
    hashes: dict[str, list[str]] | None = None,
    download_reporter: DownloadReporter = noop_download_reporter,
) -> Path:
    """Async counterpart to :func:`download_link`.

    All filesystem I/O runs on worker threads, writes are batched to avoid
    excessive thread scheduling, and artifacts are written to a unique
    temporary file before hash validation and atomic publication.
    """
    if link.is_vcs:
        raise UnpackError("VCS links cannot be downloaded without unpacking")

    validator = HashValidator(link, hashes)
    artifact, needs_download = await await_uninterruptible(
        asyncio.to_thread(
            _prepare_local_download, link, download_dir, hashes, validator
        )
    )
    if needs_download:
        async with session.get_stream(link.normalized) as resp:
            total = _prepare_download_response(resp, link)
            progress = _DownloadProgress(link, validator, download_reporter, total)
            writer = _AsyncTempFileWriter(download_dir, link.filename)
            buffer = bytearray()
            try:
                await writer.open()
                async for chunk in resp.aiter_bytes(chunk_size=READ_CHUNK_SIZE):
                    if chunk:
                        buffer.extend(chunk)
                        if len(buffer) >= WRITE_BUFFER_SIZE:
                            await writer.write(bytes(buffer))
                            buffer.clear()
                        progress.record_chunk(chunk)
                if buffer:
                    await writer.write(bytes(buffer))
                    buffer.clear()
                await writer.close()
                validator.validate()
                await writer.publish(artifact)
            finally:
                await writer.abort()
    return artifact
