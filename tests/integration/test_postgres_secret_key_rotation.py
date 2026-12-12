"""The secret-encryption key can be replaced without losing a stored credential.

There used to be one Fernet key with no way to retire it: a leaked key could not
be rotated without making every stored provider token unreadable.
"""

import json
import subprocess
import sys

import psycopg
import pytest
from cryptography.fernet import Fernet

from infrastructure.database.store import ProductPostgresStore
from infrastructure.secrets.keyring import (
    SecretKeyring,
    key_id,
    reencrypt_batch,
    secrets_by_key,
)
from infrastructure.secrets.store import EncryptedPostgresSecretStore
from shared.errors import SecretStoreUnavailable
from shared.request_context import reset_request_principal, set_request_identity


@pytest.fixture
def tenant():
    token = set_request_identity("principal", "org-a", "ws")
    yield
    reset_request_principal(token)


def test_a_retired_key_still_reads_and_rotation_moves_every_secret(
    isolated_postgres_url, tenant
):
    old, new = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    store = ProductPostgresStore(isolated_postgres_url)
    try:
        before = EncryptedPostgresSecretStore(store.pool, old)
        refs = [before.put(f"token-{n}", purpose="oauth_token") for n in range(3)]

        during = EncryptedPostgresSecretStore(store.pool, SecretKeyring.of(new, [old]))
        assert [during.get(ref) for ref in refs] == ["token-0", "token-1", "token-2"]
        written_now = during.put("token-new", purpose="oauth_token")

        with psycopg.connect(isolated_postgres_url) as connection:
            assert secrets_by_key(connection) == {key_id(old): 3, key_id(new): 1}
            keyring = SecretKeyring.of(new, [old])
            first = reencrypt_batch(connection, keyring, limit=2)
            second = reencrypt_batch(connection, keyring, limit=2, after=first.last_ref)
            assert (first.moved, second.moved, second.scanned) == (2, 1, 1)
            connection.commit()
            assert secrets_by_key(connection) == {key_id(new): 4}

        after = EncryptedPostgresSecretStore(store.pool, new)
        assert [after.get(ref) for ref in [*refs, written_now]] == [
            "token-0",
            "token-1",
            "token-2",
            "token-new",
        ]
    finally:
        store.close()


def test_an_unreadable_secret_is_reported_and_the_rest_still_rotate(
    isolated_postgres_url, tenant
):
    lost, old, new = (Fernet.generate_key().decode() for _ in range(3))
    store = ProductPostgresStore(isolated_postgres_url)
    try:
        orphan = EncryptedPostgresSecretStore(store.pool, lost).put("orphaned")
        kept = [
            EncryptedPostgresSecretStore(store.pool, old).put(f"t{n}") for n in range(3)
        ]
        keyring = SecretKeyring.of(new, [old])

        with pytest.raises(SecretStoreUnavailable):
            EncryptedPostgresSecretStore(store.pool, keyring).get(orphan)
        with psycopg.connect(isolated_postgres_url) as connection:
            batch = reencrypt_batch(connection, keyring, limit=10)
            connection.commit()

        assert (batch.moved, batch.unreadable) == (3, (orphan,))
        after = EncryptedPostgresSecretStore(store.pool, new)
        assert [after.get(ref) for ref in kept] == ["t0", "t1", "t2"]
    finally:
        store.close()


def test_a_secret_saved_after_it_was_read_is_not_overwritten(
    isolated_postgres_url, tenant
):
    old, new = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    store = ProductPostgresStore(isolated_postgres_url)
    try:
        secrets = EncryptedPostgresSecretStore(store.pool, old)
        ref = secrets.put("first")
        keyring = SecretKeyring.of(new, [old])

        class SaveDuringRotation:
            """Re-encrypts like the keyring, after someone saves a new value."""

            current_key_id = keyring.current_key_id

            def reencrypt(self, ciphertext: bytes) -> bytes:
                secrets.replace(ref, "second")
                return keyring.reencrypt(ciphertext)

        # Autocommit: the row lock ends with the read, as the review describes.
        with psycopg.connect(isolated_postgres_url, autocommit=True) as connection:
            batch = reencrypt_batch(connection, SaveDuringRotation(), limit=10)

        assert batch.moved == 0
        assert EncryptedPostgresSecretStore(store.pool, keyring).get(ref) == "second"
    finally:
        store.close()


def test_an_invalid_retired_key_is_refused_at_startup() -> None:
    with pytest.raises(SecretStoreUnavailable, match="valid Fernet keys"):
        SecretKeyring.of(Fernet.generate_key().decode(), ["not-a-key"])


def _run_cli(monkeypatch, capsys, database_url: str, keyring_env: dict, *argv: str):
    from apps.cli import rotate_secret_key

    monkeypatch.setenv("DATABASE_URL", database_url)
    for name, value in keyring_env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr("sys.argv", ["rotate_secret_key", *argv])
    rotate_secret_key.main()
    return json.loads(capsys.readouterr().out)


def test_the_report_lists_unreadable_secrets_without_applying(
    isolated_postgres_url, tenant, monkeypatch, capsys
):
    lost, old, new = (Fernet.generate_key().decode() for _ in range(3))
    store = ProductPostgresStore(isolated_postgres_url)
    try:
        orphan = EncryptedPostgresSecretStore(store.pool, lost).put("orphaned")
        EncryptedPostgresSecretStore(store.pool, old).put("kept")
    finally:
        store.close()
    env = {
        "WEAVES_SECRET_ENCRYPTION_KEY": new,
        "WEAVES_SECRET_ENCRYPTION_KEYS_RETIRED": old,
    }

    report = _run_cli(monkeypatch, capsys, isolated_postgres_url, env)
    assert (report["reencrypted"], report["unreadable_secret_refs"]) == (0, [orphan])

    applied = _run_cli(monkeypatch, capsys, isolated_postgres_url, env, "--apply")
    assert (applied["reencrypted"], applied["unreadable_secret_refs"]) == (1, [orphan])


@pytest.mark.parametrize("size", ["0", "-3"])
def test_a_batch_size_below_one_is_refused(monkeypatch, capsys, size: str) -> None:
    from apps.cli import rotate_secret_key

    monkeypatch.setattr("sys.argv", ["rotate_secret_key", "--batch-size", size])
    with pytest.raises(SystemExit) as exited:
        rotate_secret_key.main()
    assert exited.value.code == 2
    assert "must be at least 1" in capsys.readouterr().err


def test_the_command_starts_with_docstrings_stripped() -> None:
    result = subprocess.run(
        [sys.executable, "-OO", "-m", "apps.cli.rotate_secret_key", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
