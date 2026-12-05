"""Shared test setup.

FastMCP keeps its OAuth store under FASTMCP_HOME, or the user data directory when
that is unset. It reads the variable once, at import, so it is set here, before any
test module imports FastMCP, and points to a temporary folder removed after the run.
"""

from __future__ import annotations

import os
import shutil
import tempfile

_FASTMCP_HOME = tempfile.mkdtemp(prefix="mcp-redmine-oauth-tests-")
os.environ["FASTMCP_HOME"] = _FASTMCP_HOME


def pytest_sessionfinish(session, exitstatus):
    shutil.rmtree(_FASTMCP_HOME, ignore_errors=True)
