"""Report or apply the move of stored secrets onto the current encryption key.

Rotation, run on the host that owns the database:

1. Generate a key: ``python -c "from cryptography.fernet import Fernet;
   print(Fernet.generate_key().decode())"``.
2. In runtime.env set ``WEAVES_SECRET_ENCRYPTION_KEY`` to the new key and
   ``WEAVES_SECRET_ENCRYPTION_KEYS_RETIRED`` to the old one, then restart the API
   and worker: they write with the new key and still read the old one.
3. ``python -m apps.cli.rotate_secret_key`` shows how many secrets each key holds;
   ``--apply`` re-encrypts every one still under a retired key, in batches.
4. When the report shows nothing left under the old key, remove it from
   ``WEAVES_SECRET_ENCRYPTION_KEYS_RETIRED`` and restart again.

Output is key fingerprints and counts only, never a key or a secret.
"""

from __future__ import annotations

import argparse
import json
import os

import psycopg

from infrastructure.secrets.keyring import (
    keyring_from_environment,
    reencrypt_batch,
    secrets_by_key,
    unreadable_secrets,
)

DESCRIPTION = "Report or apply the move of stored secrets onto the current key."


def _batch_size(value: str) -> int:
    size = int(value)
    if size < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return size


def main() -> None:
    """Default to a read-only report; re-encryption needs ``--apply``."""
    parser = argparse.ArgumentParser(description=DESCRIPTION)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--batch-size", type=_batch_size, default=500)
    args = parser.parse_args()
    database_url = os.environ.get("DATABASE_URL", "").strip()
    if not database_url:
        parser.error("DATABASE_URL must identify the operator-selected database")
    keyring = keyring_from_environment()
    if keyring is None:
        parser.error("WEAVES_SECRET_ENCRYPTION_KEY is not set")
    moved = 0
    with psycopg.connect(database_url) as connection:
        if args.apply:
            after = ""
            while True:
                batch = reencrypt_batch(connection, keyring, args.batch_size, after)
                connection.commit()
                moved += batch.moved
                after = batch.last_ref
                if batch.scanned < args.batch_size:
                    break
        else:
            connection.execute("SET TRANSACTION READ ONLY")
        report = {
            "current_key_id": keyring.current_key_id,
            "retired_key_ids": list(keyring.retired_key_ids),
            "secrets_by_key_id": secrets_by_key(connection),
            "reencrypted": moved,
            # Opaque references only: these need a key that is not configured.
            "unreadable_secret_refs": list(unreadable_secrets(connection, keyring)),
        }
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
