"""Shared platform markers for tests whose expected outcome depends on the host OS.

A fixed local drive (``C:\\``) can only be told apart from a network or removable one by asking Windows
(GetDriveTypeW). On any other host the shell classifier correctly fails closed for a drive-letter path, so a test
asserting "``dir C:\\Users`` is read-only" is a Windows-host test; the fail-closed side is tested everywhere.
"""
import re
import sys

import pytest

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows shell/path semantics")
_DRIVE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]")


def winp(cmd):
    """``cmd`` as a parameter, skipped off Windows when it names a drive-letter path."""
    return pytest.param(cmd, marks=windows_only) if _DRIVE.search(cmd) else cmd
