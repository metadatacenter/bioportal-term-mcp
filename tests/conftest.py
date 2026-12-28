"""Shared pytest fixtures for bioportal-term-mcp tests."""

from __future__ import annotations

import pytest

from bioportal_term_mcp import server


@pytest.fixture(autouse=True)
def _reset_response_cache():
    """Keep the in-memory GET TTL cache isolated across tests."""
    server.clear_cache()
    yield
    server.clear_cache()
