"""Advisory lock keys (docs/17 §4, #78): one place, no two features on one key."""

from __future__ import annotations

from delphi.platform import locks


def test_every_lock_key_is_distinct() -> None:
    keys = [v for k, v in vars(locks).items() if k.endswith("_LOCK_KEY")]
    assert sorted(keys) == sorted(locks.ALL_LOCK_KEYS.values())
    assert len(set(keys)) == len(keys)


def test_every_lock_class_is_distinct_from_the_keys() -> None:
    """A two-key class is a number of its own: no one-key lock and no other class uses it."""
    classes = [v for k, v in vars(locks).items() if k.endswith("_LOCK_CLASS")]
    assert len(set(classes)) == len(classes)
    assert not set(classes) & set(locks.ALL_LOCK_KEYS.values())
    assert locks.PAYMENT_CHASE_LOCK_CLASS in classes
