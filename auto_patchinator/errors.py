"""Errors whose message is written for the operator, not for a developer.

Raised by library code (inventory loading, wave parsing, path resolution) instead of
SystemExit, so the same code serves the terminal and the web GUI: the CLI prints the
message and exits non-zero, the GUI shows it in the page. Never a traceback.
"""
from __future__ import annotations


class UserFacingError(Exception):
    """Something the operator can fix (a missing or malformed input file, a bad option)."""
