"""Keep the test suite away from real credentials.

`parts_mcp.server` calls `load_settings()` when it is imported, and test modules import it at
collection time. Without this file that reads the developer's real ~/.config/parts-mcp/.env
into os.environ, and the stdio test then passes it on to a server subprocess that really calls
the TME API and InvenTree. This runs before any test module is collected.
"""

import os

from parts_mcp import config

# Never read an .env file during tests (the stdio test sets up its own empty environment).
config._load_env_file = lambda: None

# Drop credentials exported in the developer's shell. INVENTREE_TEST_* belongs to the opt-in
# live test (tests/test_inventree_live.py) and stays.
for _name in list(os.environ):
    if _name.startswith(("TME_", "INVENTREE_")) and not _name.startswith("INVENTREE_TEST_"):
        del os.environ[_name]
