"""Guard: tests must never run with real TME / InvenTree credentials (see conftest.py)."""

import os

from parts_mcp import server


def test_no_real_credentials_loaded():
    assert server.S.env_file is None
    assert not server.S.tme_configured
    assert not server.S.inventree_configured
    leaked = [k for k in os.environ if k.startswith(("TME_", "INVENTREE_")) and not k.startswith("INVENTREE_TEST_")]
    assert leaked == []
