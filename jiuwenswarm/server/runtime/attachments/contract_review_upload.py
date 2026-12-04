"""Durable, content-addressed PDF staging in an authorized native review session."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import stat
import uuid
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from jiuwenswarm.common import utils
from jiuwenswarm.enterprise import is_enterprise
from jiuwenswarm.enterprise.tenant.tenant_context import TenantContext
from jiuwenswarm.server.runtime.attachments.upload_storage import UPLOAD_READ_CHUNK_BYTES

_MAX_SIZE = 32 * 1024 * 1024
_MAX_ENCODED = 4 * ((UPLOAD_READ_CHUNK_BYTES + 2) // 3)
_SHA256 = re.compile(r"[0-9a-f]{64}")
_DIR_FD = os.open in os.supports_dir_fd and hasattr(os, "O_DIRECTORY") and hasattr(os, "O_NOFOLLOW")
_BINARY = getattr(os, "O_BINARY", 0)
_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)


class UploadConflict(Exception):
    """The chunk conflicts with the persisted upload."""


class UploadNotReady(Exception):
    """The reference is not a completed upload in this source."""


def is_digest_ref(value: str) -> bool:
    return _SHA256.fullmatch(value) is not None


def _unique_object(pairs: list[tuple]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate upload field")
    return result


@dataclass(frozen=True)
class UploadChunk:
    digest: str
    offset: int
    size: int
    data: bytes

    @classmethod
    def from_json(cls, body: bytes) -> UploadChunk:
        value = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_object)
        if not isinstance(value, dict) or value.keys() != {"fileRef", "offset", "size", "data"}:
            raise ValueError("Invalid upload fields")
        digest, offset, size, encoded = (value[key] for key in ("fileRef", "offset", "size", "data"))
        if (not isinstance(digest, str) or not is_digest_ref(digest)
                or type(size) is not int or not 1 <= size <= _MAX_SIZE
                or type(offset) is not int or not 0 <= offset < size
                or not isinstance(encoded, str) or not 0 < len(encoded) <= _MAX_ENCODED):
            raise ValueError("Invalid upload fields")
        data = base64.b64decode(encoded, validate=True)
        if (not 0 < len(data) <= min(UPLOAD_READ_CHUNK_BYTES, size - offset)
                or base64.b64encode(data).decode("ascii") != encoded):
            raise ValueError("Invalid upload data")
        return cls(digest, offset, size, data)


def _is_reparse(info: os.stat_result) -> bool:
    return bool(getattr(info, "st_file_attributes", 0) & _REPARSE)


@contextmanager
def _directory(path: Path, parent_fd: int | None = None):
    if _DIR_FD:
        target = path.name if parent_fd is not None else path
        fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
        try:
            yield fd
        finally:
            os.close(fd)
    else:
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or _is_reparse(info):
            raise PermissionError("Invalid upload directory")
        yield None


class _Uploads:
    def __init__(self, path: Path, fd: int | None):
        self.path, self.fd = path, fd

    def target(self, name: str) -> Path | str:
        return self.path / name if self.fd is None else name

    def exists(self, name: str) -> bool:
        try:
            os.lstat(self.target(name), dir_fd=self.fd)
        except FileNotFoundError:
            return False
        return True

    def unlink(self, name: str) -> None:
        os.unlink(self.target(name), dir_fd=self.fd)

    def publish(self, temporary: str, name: str) -> None:
        if self.exists(name):
            raise UploadConflict("Upload path already exists")
        os.replace(self.target(temporary), self.target(name), src_dir_fd=self.fd, dst_dir_fd=self.fd)
        self.sync()

    def sync(self) -> None:
        if self.fd is not None:
            os.fsync(self.fd)

    @contextmanager
    def open(self, name: str, *, create: bool = False, writable: bool = False):
        target = self.target(name)
        before = None if create else os.lstat(target, dir_fd=self.fd)
        if before is not None and not _single_link_file(before):
            raise UploadConflict("Invalid upload file")
        flags = os.O_RDWR if writable else os.O_RDONLY
        if create:
            flags |= os.O_CREAT | os.O_EXCL
        fd = os.open(target, flags | _BINARY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
                     0o600, dir_fd=self.fd)
        try:
            info = os.fstat(fd)
            if not _single_link_file(info) or (before is not None and not os.path.samestat(before, info)):
                raise UploadConflict("Invalid upload file")
            with open(fd, "r+b" if writable else "rb", closefd=False) as stream:
                yield stream, info.st_size
        finally:
            os.close(fd)


def _single_link_file(info: os.stat_result) -> bool:
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not _is_reparse(info)


@contextmanager
def _uploads(session_id: str, *, create: bool = False):
    """Pin the same tenant/personal hierarchy used by the session upload reader."""
    sessions = utils.get_agent_sessions_dir()
    root = TenantContext.current_tenant_root()
    if root is None and not is_enterprise() and sessions.name == "sessions":
        root = sessions.parent.resolve(strict=True)
        sessions = root / sessions.name
    session = sessions / session_id
    if root is None or not session.is_relative_to(root):
        raise PermissionError("Invalid upload scope")
    with ExitStack() as stack:
        parent = stack.enter_context(_directory(root))
        path = root
        for part in session.relative_to(root).parts:
            path = path / part
            parent = stack.enter_context(_directory(path, parent))
        path = session / "uploads"
        if create:
            try:
                os.mkdir("uploads" if parent is not None else path, 0o700, dir_fd=parent)
            except FileExistsError:
                pass
            else:
                if parent is not None:
                    os.fsync(parent)
        fd = stack.enter_context(_directory(path, parent))
        yield _Uploads(path, fd)


def _names(digest: str) -> tuple[str, str, str]:
    return f"review-{digest}.pdf", f".review-{digest}.part", f".review-{digest}.meta"


def _binding(session_id: str, actor: str, project: str, size: int) -> bytes:
    scope = hashlib.sha256(json.dumps([session_id, actor, project]).encode("ascii")).hexdigest()
    return f"{size}:{scope}".encode("ascii")


def _read_binding(directory: _Uploads, name: str) -> bytes:
    with directory.open(name) as (stream, _):
        return stream.read(128)


def _write_binding(directory: _Uploads, name: str, binding: bytes) -> None:
    temporary = f"{name}.{uuid.uuid4().hex}.tmp"
    with directory.open(temporary, create=True, writable=True) as (stream, _):
        try:
            stream.write(binding)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            directory.unlink(temporary)
            raise
    try:
        directory.publish(temporary, name)
    finally:
        if directory.exists(temporary):
            directory.unlink(temporary)


def _matches_digest(stream, digest: str) -> bool:
    stream.seek(0)
    return hashlib.file_digest(stream, "sha256").hexdigest() == digest


def stage_chunk(session_id: str, actor: str, project: str, chunk: UploadChunk) -> dict:
    """Append/replay under the source's lifecycle lock; the final rename commits the upload."""
    final, partial, meta = _names(chunk.digest)
    binding = _binding(session_id, actor, project, chunk.size)
    try:
        with _uploads(session_id, create=chunk.offset == 0) as directory:
            if directory.exists(meta):
                if _read_binding(directory, meta) != binding:
                    raise UploadConflict("Upload scope or declared size changed")
            else:
                if chunk.offset or directory.exists(partial) or directory.exists(final):
                    raise UploadConflict("Upload must start at offset zero")
                _write_binding(directory, meta, binding)

            complete = directory.exists(final)
            if complete:
                if directory.exists(partial):
                    raise UploadConflict("Upload path already exists")
                with directory.open(final) as (stream, offset):
                    stream.seek(chunk.offset)
                    if (offset != chunk.size or stream.read(len(chunk.data)) != chunk.data
                            or not _matches_digest(stream, chunk.digest)):
                        raise UploadConflict("Chunk conflicts with completed upload")
            else:
                offset, complete = _append(directory, partial, final, meta, chunk)
            ack = {"fileRef": chunk.digest, "offset": offset, "complete": complete}
            if complete:
                ack["filename"] = final
            return ack
    except FileNotFoundError:
        if chunk.offset:
            raise UploadConflict("Upload must start at offset zero") from None
        raise


def _append(directory: _Uploads, partial: str, final: str, meta: str, chunk: UploadChunk) -> tuple[int, bool]:
    create = not directory.exists(partial)
    if create and chunk.offset:
        raise UploadConflict("Upload must start at offset zero")
    with directory.open(partial, create=create, writable=True) as (stream, current):
        if chunk.offset > current or current > chunk.size:
            raise UploadConflict("Unexpected upload offset")
        overlap = min(current - chunk.offset, len(chunk.data))
        stream.seek(chunk.offset)
        if stream.read(overlap) != chunk.data[:overlap]:
            raise UploadConflict("Chunk conflicts with staged bytes")
        if overlap < len(chunk.data):
            stream.write(chunk.data[overlap:])
            stream.flush()
        offset = max(current, chunk.offset + len(chunk.data))
        complete = offset == chunk.size
        valid = not complete or _matches_digest(stream, chunk.digest)
        if valid:
            os.fsync(stream.fileno())
    if not valid:
        directory.unlink(partial)
        directory.unlink(meta)
        directory.sync()
        raise ValueError("Upload digest mismatch")
    if complete:
        directory.publish(partial, final)
    else:
        directory.sync()
    return offset, complete


def require_completed_upload(session_id: str, actor: str, project: str, digest: str, filename: str) -> None:
    final, partial, meta = _names(digest)
    if filename != final:
        raise UploadNotReady
    try:
        with _uploads(session_id) as directory, directory.open(final) as (stream, size):
            if (directory.exists(partial) or not 1 <= size <= _MAX_SIZE
                    or _read_binding(directory, meta) != _binding(session_id, actor, project, size)
                    or not _matches_digest(stream, digest)):
                raise UploadNotReady
    except (OSError, UploadConflict):
        raise UploadNotReady from None
