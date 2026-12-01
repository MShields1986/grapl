"""Shared fixtures for grapl tests."""

import copy
from pathlib import Path

import pytest

from grapl.model import load_graph

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "demo.graph.yaml"


@pytest.fixture
def demo():
    """Return a fresh copy of the example graph."""
    return copy.deepcopy(load_graph(EXAMPLE))
