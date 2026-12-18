"""write_session_string must produce an owner-only file."""

import os
import stat
import tempfile
import unittest
from pathlib import Path

from hermes_tg_bridge.auth import write_session_string


class TestWriteSessionString(unittest.TestCase):
    def test_new_and_preexisting_files_are_0600(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            old = os.umask(0o022)
            try:
                fresh = Path(tmpdir) / "fresh.txt"
                write_session_string(str(fresh), "abc")
                loose = Path(tmpdir) / "loose.txt"
                loose.write_text("old-longer-content\n")
                loose.chmod(0o644)
                write_session_string(str(loose), "abc")
            finally:
                os.umask(old)
            for p in (fresh, loose):
                self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
                self.assertEqual(p.read_text(), "abc\n")


if __name__ == "__main__":
    unittest.main()
