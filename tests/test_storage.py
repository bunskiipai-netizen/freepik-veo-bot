"""Unit tests for the SQLite-backed storage."""

from __future__ import annotations

from pathlib import Path

import pytest

from freepik_veo_bot.storage import Storage


@pytest.fixture
def storage(tmp_path: Path) -> Storage:
    return Storage(tmp_path / "test.sqlite3")


def test_upsert_and_get_user(storage: Storage) -> None:
    assert storage.get_user(123) is None
    rec = storage.upsert_user(123, is_admin=True, username="alice", full_name="Alice")
    assert rec.user_id == 123
    assert rec.is_admin is True
    assert rec.username == "alice"
    assert rec.api_key is None


def test_set_and_clear_api_key(storage: Storage) -> None:
    storage.upsert_user(1)
    storage.set_api_key(1, "FPSX-secret")
    rec = storage.get_user(1)
    assert rec is not None and rec.api_key == "FPSX-secret"
    storage.set_api_key(1, None)
    rec = storage.get_user(1)
    assert rec is not None and rec.api_key is None


def test_remove_user(storage: Storage) -> None:
    storage.upsert_user(1)
    assert storage.remove_user(1) is True
    assert storage.remove_user(1) is False
    assert storage.get_user(1) is None


def test_has_admin_bootstrap(storage: Storage) -> None:
    assert storage.has_admin() is False
    storage.upsert_user(1, is_admin=False)
    assert storage.has_admin() is False
    storage.upsert_user(2, is_admin=True)
    assert storage.has_admin() is True


def test_ensure_admins_idempotent(storage: Storage) -> None:
    storage.upsert_user(1, is_admin=False)
    storage.ensure_admins([1, 2, 3])
    for uid in (1, 2, 3):
        rec = storage.get_user(uid)
        assert rec is not None and rec.is_admin


def test_list_users_orders_admins_first(storage: Storage) -> None:
    storage.upsert_user(1, is_admin=False)
    storage.upsert_user(2, is_admin=True)
    storage.upsert_user(3, is_admin=False)
    listed = [u.user_id for u in storage.list_users()]
    assert listed == [2, 1, 3]


def test_upsert_preserves_fields_when_updating_partial(storage: Storage) -> None:
    storage.upsert_user(1, is_admin=True, username="alice", full_name="Alice")
    storage.upsert_user(1, username="alice2")
    rec = storage.get_user(1)
    assert rec is not None
    assert rec.is_admin is True
    assert rec.username == "alice2"
    assert rec.full_name == "Alice"
