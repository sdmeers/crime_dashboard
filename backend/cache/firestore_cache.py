import gzip
import hashlib
import json
import logging
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from google.cloud import firestore

from .base import CacheRepository

logger = logging.getLogger(__name__)

# Firestore rejects documents over 1 MiB; leave headroom for the other fields.
MAX_COMPRESSED_BYTES = 1_000_000


class FirestoreCache(CacheRepository):
    def __init__(self, collection_name: str = "cache"):
        self.db = firestore.AsyncClient()
        self.collection_name = collection_name

    def _hash_key(self, key: str) -> str:
        # Firestore document IDs cannot contain slashes and have length limits.
        # Hashing the key ensures safe document IDs.
        return hashlib.sha256(key.encode("utf-8")).hexdigest()

    async def get(self, key: str) -> Any | None:
        hashed_key = self._hash_key(key)
        doc_ref = self.db.collection(self.collection_name).document(hashed_key)
        doc = await doc_ref.get()

        if doc.exists:
            data = doc.to_dict()
            # Explicit TTL check to handle Firestore's deletion delay
            expires_at = data.get("expires_at", 0)
            if isinstance(expires_at, datetime):
                expires_at = expires_at.timestamp()
            if expires_at > time.time():
                if "value_gz" in data:
                    return json.loads(gzip.decompress(data["value_gz"]))
                # Entries written before compression was added
                return json.loads(data.get("value"))
        return None

    async def set(self, key: str, value: Any, ttl_seconds: int = 86400) -> None:
        # Busy areas exceed Firestore's 1 MiB limit as plain JSON, so store it gzipped.
        compressed = gzip.compress(json.dumps(value).encode("utf-8"), compresslevel=6)
        if len(compressed) > MAX_COMPRESSED_BYTES:
            logger.warning(
                "Value for %s is too large to cache (%d bytes)", key, len(compressed)
            )
            return

        hashed_key = self._hash_key(key)
        doc_ref = self.db.collection(self.collection_name).document(hashed_key)

        # Firestore's TTL policy only deletes documents whose expiry is a timestamp
        expires_at = datetime.now(UTC) + timedelta(seconds=ttl_seconds)

        await doc_ref.set(
            {
                "key": key,  # Store original key for debugging
                "value_gz": compressed,
                "expires_at": expires_at,
            }
        )
