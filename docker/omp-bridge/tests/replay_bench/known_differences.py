"""Differences between two sides that were looked at and explained.

Empty today: the only side is today's, and it equals itself. When the new
journal side exists, every difference the bench shows is either fixed or
entered here WITH its reason and the recordings it applies to — "the old
side was provably wrong" is the only kind of reason the gate accepts
(etappe 1, point 5). A wildcard never goes in here.

Known, measured, and expected to land here first (see expected.py): today's
sink treats the first "done" of a step as final; omp's sub-agent sends "done"
first and more "running" for the same id after it, and the last state counts.
"""
from __future__ import annotations

from .model import KnownDifference

KNOWN_DIFFERENCES: list[KnownDifference] = []
