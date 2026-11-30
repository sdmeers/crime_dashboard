"""Tests for FirestoreCache, using an in-memory fake that enforces Firestore's size limit."""

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta

import pytest

from cache.firestore_cache import FirestoreCache

FIRESTORE_MAX_VALUE_BYTES = 1_048_487


class FakeFirestore:
    """Minimal stand-in for firestore.AsyncClient backed by a dict."""

    def __init__(self):
        self.docs = {}

    def collection(self, _name):
        return self

    def document(self, doc_id):
        return FakeDocument(self.docs, doc_id)


class FakeDocument:
    def __init__(self, docs, doc_id):
        self.docs = docs
        self.doc_id = doc_id

    async def get(self):
        return FakeSnapshot(self.docs.get(self.doc_id))

    async def set(self, data):
        for field, value in data.items():
            if isinstance(value, (str, bytes)):
                size = len(value.encode() if isinstance(value, str) else value)
                if size > FIRESTORE_MAX_VALUE_BYTES:
                    raise ValueError(f'The value of property "{field}" is too long')
        self.docs[self.doc_id] = data


class FakeSnapshot:
    def __init__(self, data):
        self.data = data
        self.exists = data is not None

    def to_dict(self):
        return self.data


@pytest.fixture
def cache():
    instance = FirestoreCache.__new__(FirestoreCache)  # skip credentials lookup
    instance.db = FakeFirestore()
    instance.collection_name = "cache"
    return instance


def make_crimes(count):
    return [
        {
            "category": "anti-social-behaviour",
            "location_type": "Force",
            "location": {
                "latitude": f"{51.4 + i / 100000:.6f}",
                "street": {"id": 1676803 + i, "name": f"On or near Street {i}"},
                "longitude": f"{-0.1 - i / 70000:.6f}",
            },
            "context": "",
            "outcome_status": {"category": "Under investigation", "date": "2026-09"},
            "persistent_id": f"{i * 2654435761:064x}",
            "id": 137523868 + i,
            "location_subtype": "",
            "month": "2026-09",
        }
        for i in range(count)
    ]


def test_round_trips_a_maximum_size_police_response(cache):
    crimes = make_crimes(10_000)  # the Police API's cap per request
    assert len(json.dumps(crimes)) > FIRESTORE_MAX_VALUE_BYTES

    asyncio.run(cache.set("key", crimes))

    assert asyncio.run(cache.get("key")) == crimes


def test_reads_entries_written_before_compression(cache):
    cache.db.docs[cache._hash_key("old")] = {
        "key": "old",
        "value": json.dumps([{"id": 1}]),
        "expires_at": int(time.time()) + 60,
    }

    assert asyncio.run(cache.get("old")) == [{"id": 1}]


def test_expired_entries_are_ignored(cache):
    asyncio.run(cache.set("key", [1], ttl_seconds=-1))

    assert asyncio.run(cache.get("key")) is None


def test_missing_entries_return_none(cache):
    assert asyncio.run(cache.get("nope")) is None


def test_value_too_large_even_compressed_is_not_cached(cache, caplog):
    import random

    incompressible = random.Random(0).randbytes(2_000_000).hex()

    asyncio.run(cache.set("key", incompressible))

    assert asyncio.run(cache.get("key")) is None
    assert "too large to cache" in caplog.text


def test_expiry_is_stored_as_a_timestamp_so_firestore_ttl_deletes_it(cache):
    before = datetime.now(UTC)

    asyncio.run(cache.set("key", [1], ttl_seconds=60))

    expires_at = cache.db.docs[cache._hash_key("key")]["expires_at"]
    assert isinstance(expires_at, datetime)
    assert expires_at.tzinfo is not None
    assert before + timedelta(seconds=59) < expires_at < before + timedelta(seconds=70)


def test_numeric_expiry_from_older_entries_is_still_honoured(cache):
    cache.db.docs[cache._hash_key("old")] = {
        "key": "old",
        "value": "[1]",
        "expires_at": int(time.time()) - 60,
    }

    assert asyncio.run(cache.get("old")) is None
