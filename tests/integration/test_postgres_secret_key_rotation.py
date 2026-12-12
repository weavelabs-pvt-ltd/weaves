"""The secret-encryption key can be replaced without losing a stored credential.

There used to be one Fernet key with no way to retire it: a leaked key could not
be rotated without making every stored provider token unreadable.
"""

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
            assert reencrypt_batch(connection, keyring, limit=2) == 2
            assert reencrypt_batch(connection, keyring, limit=2) == 1
            assert reencrypt_batch(connection, keyring, limit=2) == 0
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


def test_without_the_old_key_a_secret_is_unreadable_not_silently_lost(
    isolated_postgres_url, tenant
):
    old, new = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    store = ProductPostgresStore(isolated_postgres_url)
    try:
        ref = EncryptedPostgresSecretStore(store.pool, old).put("token")

        with pytest.raises(SecretStoreUnavailable):
            EncryptedPostgresSecretStore(store.pool, new).get(ref)
        with (
            psycopg.connect(isolated_postgres_url) as connection,
            pytest.raises(SecretStoreUnavailable),
        ):
            reencrypt_batch(connection, SecretKeyring.of(new), limit=10)
    finally:
        store.close()


def test_an_invalid_retired_key_is_refused_at_startup() -> None:
    with pytest.raises(SecretStoreUnavailable, match="valid Fernet keys"):
        SecretKeyring.of(Fernet.generate_key().decode(), ["not-a-key"])
