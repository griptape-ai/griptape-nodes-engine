"""Whether the current chain is replaying a node's saved structure.

A saved workflow can hold two elements on a node that share a name, made before the engine refused to
create them. Replaying it has to keep both, so the check that refuses a shared name stands down.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

_replaying: ContextVar[bool] = ContextVar("_replaying_saved_structure", default=False)


@contextmanager
def replaying_saved_structure(*, active: bool) -> Iterator[None]:
    """Mark the enclosed block as replaying saved structure when `active` is true."""
    token = _replaying.set(active)
    try:
        yield
    finally:
        _replaying.reset(token)


def is_replaying_saved_structure() -> bool:
    """Whether the current chain is replaying a node's saved structure."""
    return _replaying.get()
