"""The secret-encryption keyring: one current key and any retired ones.

New and re-encrypted secrets always use the current key
(``WEAVES_SECRET_ENCRYPTION_KEY``). Keys listed in
``WEAVES_SECRET_ENCRYPTION_KEYS_RETIRED`` (comma-separated) still decrypt, so the
current key can be replaced without losing a stored credential:
``python -m apps.cli.rotate_secret_key --apply`` moves every row to the current key,
after which the retired key can be dropped.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from shared.errors import SecretStoreUnavailable

CURRENT_KEY_VARIABLE = "WEAVES_SECRET_ENCRYPTION_KEY"
RETIRED_KEYS_VARIABLE = "WEAVES_SECRET_ENCRYPTION_KEYS_RETIRED"


def key_id(key: str) -> str:
    """A short, non-secret fingerprint stored beside each ciphertext."""
    return hashlib.sha256(key.encode("ascii")).hexdigest()[:12]


@dataclass(frozen=True)
class SecretKeyring:
    """Encrypt with the current key; decrypt with it or any retired key."""

    cipher: MultiFernet
    current_key_id: str
    retired_key_ids: tuple[str, ...]

    @classmethod
    def of(cls, current: str, retired: Sequence[str] = ()) -> SecretKeyring:
        """Build a keyring; every key must be a valid Fernet key."""
        keys = [current, *(key for key in retired if key and key != current)]
        return cls(
            cipher=MultiFernet([_fernet(key) for key in keys]),
            current_key_id=key_id(current),
            retired_key_ids=tuple(key_id(key) for key in keys[1:]),
        )

    def encrypt(self, plaintext: bytes) -> bytes:
        """Encrypt under the current key."""
        return self.cipher.encrypt(plaintext)

    def decrypt(self, ciphertext: bytes) -> bytes:
        """Decrypt under the current key or a retired one."""
        try:
            return self.cipher.decrypt(ciphertext)
        except InvalidToken as exc:
            raise SecretStoreUnavailable(_UNKNOWN_KEY) from exc

    def reencrypt(self, ciphertext: bytes) -> bytes:
        """Return the same secret encrypted under the current key."""
        try:
            return self.cipher.rotate(ciphertext)
        except InvalidToken as exc:
            raise SecretStoreUnavailable(_UNKNOWN_KEY) from exc


@dataclass(frozen=True)
class RotationBatch:
    """One pass of rotation: what was read, moved, and could not be read."""

    scanned: int
    moved: int
    unreadable: tuple[str, ...]
    last_ref: str


def keyring_from_environment() -> SecretKeyring | None:
    """The configured keyring, or ``None`` when no current key is set."""
    current = os.environ.get(CURRENT_KEY_VARIABLE, "").strip()
    if not current:
        return None
    retired = [
        key.strip()
        for key in os.environ.get(RETIRED_KEYS_VARIABLE, "").split(",")
        if key.strip()
    ]
    return SecretKeyring.of(current, retired)


def reencrypt_batch(
    connection: Any, keyring: SecretKeyring, limit: int, after: str = ""
) -> RotationBatch:
    """Move the next ``limit`` secrets after ``after`` onto the current key.

    Runs on the database owner's connection: rotation covers every organization.
    A secret no configured key can read is skipped and reported, so one bad row
    never holds the rest on the old key. Each update applies only if the row
    still holds the ciphertext that was read: a secret saved meanwhile is kept.
    """
    if not _has_secret_table(connection):
        return RotationBatch(0, 0, (), after)
    rows = connection.execute(
        "SELECT secret_ref, ciphertext FROM product_secrets "
        "WHERE key_id IS DISTINCT FROM %s AND secret_ref > %s "
        "ORDER BY secret_ref LIMIT %s FOR UPDATE",
        (keyring.current_key_id, after, limit),
    ).fetchall()
    moved = 0
    unreadable: list[str] = []
    for secret_ref, ciphertext in rows:
        try:
            fresh = keyring.reencrypt(bytes(ciphertext))
        except SecretStoreUnavailable:
            unreadable.append(str(secret_ref))
            continue
        result = connection.execute(
            "UPDATE product_secrets SET ciphertext = %s, key_id = %s, "
            "updated_at = now() WHERE secret_ref = %s AND ciphertext = %s",
            (fresh, keyring.current_key_id, secret_ref, ciphertext),
        )
        moved += result.rowcount
    last = str(rows[-1][0]) if rows else after
    return RotationBatch(len(rows), moved, tuple(unreadable), last)


def unreadable_secrets(connection: Any, keyring: SecretKeyring) -> tuple[str, ...]:
    """References of stored secrets that no configured key can decrypt.

    Read-only: it writes nothing and takes no row locks.
    """
    if not _has_secret_table(connection):
        return ()
    rows = connection.execute(
        "SELECT secret_ref, ciphertext FROM product_secrets "
        "WHERE key_id IS DISTINCT FROM %s ORDER BY secret_ref",
        (keyring.current_key_id,),
    ).fetchall()
    unreadable: list[str] = []
    for secret_ref, ciphertext in rows:
        try:
            keyring.decrypt(bytes(ciphertext))
        except SecretStoreUnavailable:
            unreadable.append(str(secret_ref))
    return tuple(unreadable)


def secrets_by_key(connection: Any) -> dict[str, int]:
    """How many stored secrets each key id holds (``none`` for unlabelled rows)."""
    if not _has_secret_table(connection):
        return {}
    rows = connection.execute(
        "SELECT coalesce(key_id, 'none'), count(*) FROM product_secrets GROUP BY 1"
    ).fetchall()
    return {str(row[0]): int(row[1]) for row in rows}


_UNKNOWN_KEY = "a stored secret is under a key that is neither current nor retired"


def _has_secret_table(connection: Any) -> bool:
    """A database that never stored a secret has no table to rotate."""
    row = connection.execute("SELECT to_regclass('product_secrets')").fetchone()
    return row is not None and row[0] is not None


def _fernet(key: str) -> Fernet:
    try:
        return Fernet(key.encode("ascii"))
    except (ValueError, UnicodeEncodeError) as exc:
        raise SecretStoreUnavailable(
            f"{CURRENT_KEY_VARIABLE} and {RETIRED_KEYS_VARIABLE} must hold valid "
            "Fernet keys"
        ) from exc
