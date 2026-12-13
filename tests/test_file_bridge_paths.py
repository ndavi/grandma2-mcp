"""Tests for the VM file bridge path helpers.

Regression cover for the two deployment bugs found by the live scenarios
(Dec 2026, server on Mac / console in Parallels VM):
- mixed separators in cmd.exe copy commands,
- POSIX basename on Windows paths returning the whole path.
"""

from src.mcp_tools import file_bridge as fb


class TestVmPath:
    def test_mixed_seimiters_become_backslashes(self):
        assert fb._vm_path("C:\\data/macros/f.xml") == "C:\\data\\macros\\f.xml"

    def test_pure_windows_path_unchanged(self):
        p = "C:\\ProgramData\\gma2\\effects\\mcp_qty_audit.xml"
        assert fb._vm_path(p) == p


class TestWinBasename:
    def test_backslash_path_on_posix_host(self):
        # The bug: os.path.basename returned the WHOLE path on macOS.
        p = "C:\\ProgramData\\MA Lighting Technologies\\grandma\\gma2_V_3.9.63\\effects\\mcp_qty_audit.xml"
        assert fb._win_basename(p) == "mcp_qty_audit.xml"

    def test_mixed_separators(self):
        assert fb._win_basename("C:\\data/macros/f.xml") == "f.xml"

    def test_forward_slash_windows_path(self):
        assert fb._win_basename("C:/data/f.xml") == "f.xml"
