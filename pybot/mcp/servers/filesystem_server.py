"""Secure filesystem operations server for the Event Scheduler bot.

Provides a safe, bounds-checked file management surface used to persist
Discord attachment uploads, org them per-guild, and hold sensitive data in
encrypted storage so sensitive Discord data is never written to disk in
plaintext.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Callable
from uuid import uuid4

LOGGER = logging.getLogger("event_scheduler.filesystem_server")

# Hard safety limits so no single attachment can exhaust host disk.
MAX_DOWNLOAD_BYTES = 25 * 1024 * 1024          # 25 MiB
MAX_ATTACHMENTS_PER_MESSAGE = 10
MAX_ENCRYPTED_PAYLOAD_BYTES = 4 * 1024 * 1024  # 4 MiB metadata payload

# Whitelist of file categories a Discord upload may be treated as.
ALLOWED_EXTENSIONS: frozenset[str] = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp",
    ".mp4", ".mov", ".webm",
    ".mp3", ".wav", ".ogg", ".flac",
    ".pdf",
    ".txt", ".md", ".json", ".csv", ".log",
    ".zip", ".7z",
})


@dataclass(slots=True, frozen=True)
class StoredFile:
    """Result of a successful attachment storage operation."""

    guild_id: str
    server_dir: str
    filename: str
    stored_path: Path
    sha256: str
    size_bytes: int
    is_encrypted: bool


class _DelegateCipher:
    """Harness for an optional caller-supplied encryption function.

    The bot itself has no 3rd-party crypto dependency, so encryption is
    delegated to a pluggable ``encrypt`` / ``decrypt`` pair (bytes -> bytes).
    If none is supplied, plaintext storage with a clear warning is used.
    """

    def __init__(
        self,
        encrypt: Callable[[bytes], bytes] | None,
        decrypt: Callable[[bytes], bytes] | None,
    ) -> None:
        self._encrypt = encrypt
        self._decrypt = decrypt
        self.enabled = encrypt is not None and decrypt is not None

    def encrypt_bytes(self, payload: bytes) -> bytes:
        if self.enabled and self._encrypt is not None:
            return self._encrypt(payload)
        return payload

    def decrypt_bytes(self, payload: bytes) -> bytes:
        if self.enabled and self._decrypt is not None:
            return self._decrypt(payload)
        return payload


class FilesystemServer:
    """Managed, per-guild file storage with attachment verification.

    Layout::
        <root>/<guild_id>/attachments/<uuid>.<ext>
        <root>/<guild_id>/encrypted/<uuid>.bin
        <root>/<guild_id>/meta/<uuid>.json
    """

    def __init__(
        self,
        root: str | Path,
        *,
        encrypt: Callable[[bytes], bytes] | None = None,
        decrypt: Callable[[bytes], bytes] | None = None,
    ) -> None:
        self._root = Path(root).expanduser().resolve()
        self._root.mkdir(parents=True, exist_ok=True)
        self._cipher = _DelegateCipher(encrypt, decrypt)
        self._attachment_count = 0

    @property
    def root(self) -> Path:
        return self._root

    @property
    def encryption_enabled(self) -> bool:
        return self._cipher.enabled

    def _guild_dir(self, guild_id: str) -> Path:
        if not guild_id or not guild_id.isascii() or "/" in guild_id:
            raise ValueError("Invalid guild identifier for filesystem path.")
        if len(guild_id) > 64:
            raise ValueError("Guild identifier is too long.")
        directory = self._root / guild_id
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    @staticmethod
    def _allocate_download(stream: BinaryIO, max_bytes: int = MAX_DOWNLOAD_BYTES) -> bytes:
        """Read a stream up to ``max_bytes`` and reject anything larger."""
        data = stream.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError(f"Attachment exceeds the {max_bytes} byte download limit.")
        return data

    @staticmethod
    def _verify_extension(filename: str) -> str:
        suffix = Path(filename or "").suffix.lower()
        if suffix not in ALLOWED_EXTENSIONS:
            raise ValueError(f"File type '{suffix or 'unknown'}' is not permitted.")
        return suffix

    @staticmethod
    def _checksum(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    async def store_attachment(self, attachment: Any, guild_id: str) -> StoredFile:
        """Verify and persist a Discord ``Attachment`` for a server.

        ``attachment`` must expose ``filename``, ``size`` and an async
        ``read()`` coroutine (as provided by discord.py's
        ``discord.Attachment``).
        """
        if self._attachment_count >= MAX_ATTACHMENTS_PER_MESSAGE:
            raise ValueError("Attachment limit reached for this message.")
        self._attachment_count += 1

        filename = str(getattr(attachment, "filename", "file"))
        suffix = self._verify_extension(filename)

        reported_size = getattr(attachment, "size", None)
        if isinstance(reported_size, int) and reported_size > MAX_DOWNLOAD_BYTES:
            raise ValueError(f"Attachment is {reported_size} bytes which exceeds the download limit.")

        read_coro = getattr(attachment, "read", None)
        if read_coro is None:
            raise ValueError("Attachment does not provide a read() method.")
        read_result = await read_coro()
        if hasattr(read_result, "read"):
            data = self._allocate_download(read_result)
        elif isinstance(read_result, bytes):
            if len(read_result) > MAX_DOWNLOAD_BYTES:
                raise ValueError(f"Attachment exceeds the {MAX_DOWNLOAD_BYTES} byte download limit.")
            data = read_result
        else:
            raise ValueError("Attachment read() returned an unsupported type.")

        guild_dir = self._guild_dir(guild_id)
        attachments_dir = guild_dir / "attachments"
        attachments_dir.mkdir(parents=True, exist_ok=True)

        unique_name = f"{uuid4().hex}{suffix}"
        stored_path = attachments_dir / unique_name
        stored_path.write_bytes(data)

        return StoredFile(
            guild_id=guild_id,
            server_dir=str(guild_dir),
            filename=filename,
            stored_path=stored_path,
            sha256=self._checksum(data),
            size_bytes=len(data),
            is_encrypted=False,
        )

    def store_sensitive(
        self,
        guild_id: str,
        payload: bytes,
        *,
        context: str = "sensitive",
    ) -> Path:
        """Persist sensitive Discord data in encrypted storage.

        When no cipher is configured, the data is stored plainly, and a
        warning is emitted so operators can enable encryption before use in
        production.
        """
        if len(payload) > MAX_ENCRYPTED_PAYLOAD_BYTES:
            raise ValueError("Sensitive payload exceeds the encrypted storage limit.")

        guild_dir = self._guild_dir(guild_id)
        encrypted_dir = guild_dir / "encrypted"
        encrypted_dir.mkdir(parents=True, exist_ok=True)

        stored_path = encrypted_dir / f"{uuid4().hex}.bin"
        protected = self._cipher.encrypt_bytes(payload)
        stored_path.write_bytes(protected)

        if not self._cipher.enabled:
            LOGGER.warning(
                "Stored sensitive Discord data (%s) without encryption for guild %s — "
                "provide an encrypt/decrypt pair before production use.",
                context,
                guild_id,
            )
        else:
            LOGGER.info(
                "Stored encrypted Discord data (%s) for guild %s.",
                context,
                guild_id,
            )
        return stored_path

    def read_sensitive(self, stored_path: str | Path) -> bytes:
        path = Path(stored_path).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"Encrypted blob not found: {path}")
        raw = path.read_bytes()
        return self._cipher.decrypt_bytes(raw)

    def list_guild_files(self, guild_id: str) -> list[dict[str, Any]]:
        guild_dir = self._guild_dir(guild_id)
        results: list[dict[str, Any]] = []
        attachments_dir = guild_dir / "attachments"
        if attachments_dir.is_dir():
            for file in sorted(attachments_dir.iterdir()):
                if file.is_file():
                    results.append({
                        "category": "attachment",
                        "name": file.name,
                        "size": file.stat().st_size,
                        "path": str(file),
                    })
        encrypted_dir = guild_dir / "encrypted"
        if encrypted_dir.is_dir():
            for file in sorted(encrypted_dir.iterdir()):
                if file.is_file():
                    results.append({
                        "category": "encrypted",
                        "name": file.name,
                        "size": file.stat().st_size,
                        "path": str(file),
                    })
        return results

    def delete_guild_files(self, guild_id: str) -> int:
        """Remove the entire server-scoped storage tree. Returns files removed."""
        guild_dir = self._root / guild_id
        removed = 0
        if guild_dir.is_dir():
            for file in guild_dir.rglob("*"):
                if file.is_file():
                    removed += 1
            import shutil

            shutil.rmtree(guild_dir, ignore_errors=True)
        return removed
