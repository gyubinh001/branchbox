"""Branchbox — branchable, transactional sandboxes for AI agents, built on Virtax.

The package has three layers:

* ``branchbox.core``  — :class:`Engine`, the orchestration of Virtax machines,
  points (snapshots with memory), disk copies and networks that gives a box its
  branching timeline.
* ``branchbox.http``  — a small JSON-over-HTTP service in front of the engine.
* ``branchbox.cli``   — ``bb``, the command line for the same operations.
"""

from .core import Engine, BranchboxError, BoxNotFound, NotReady, TemplateMissing
from .store import Store

__all__ = [
    "Engine",
    "Store",
    "BranchboxError",
    "BoxNotFound",
    "NotReady",
    "TemplateMissing",
]

__version__ = "0.1.0"
