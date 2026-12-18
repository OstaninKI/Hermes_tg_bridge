"""Tests for backend process lock."""

import tempfile
import unittest
from pathlib import Path

from hermes_tg_bridge.lock import ProcessLock, ProcessLockError


class TestProcessLock(unittest.TestCase):
    def test_acquire_writes_pid_and_release_keeps_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            lock_path = Path(tmpdir) / "bridge.lock"
            lock = ProcessLock(lock_path)
            lock.acquire()
            self.assertTrue(lock_path.read_text().strip().isdigit())
            lock.release()
            # the file is never deleted, so a racing process cannot lock a dead inode
            self.assertTrue(lock_path.exists())

    def test_second_holder_raises_and_release_allows_reacquire(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            lock_path = Path(tmpdir) / "bridge.lock"
            first = ProcessLock(lock_path)
            first.acquire()
            with self.assertRaises(ProcessLockError):
                ProcessLock(lock_path).acquire()
            first.release()
            second = ProcessLock(lock_path)
            second.acquire()
            second.release()

    def test_stale_pid_file_does_not_block(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            lock_path = Path(tmpdir) / "bridge.lock"
            lock_path.write_text("999999\n", encoding="utf-8")
            lock = ProcessLock(lock_path)
            lock.acquire()
            lock.release()

    def test_none_path_is_noop(self) -> None:
        lock = ProcessLock(None)
        lock.acquire()
        lock.release()


if __name__ == "__main__":
    unittest.main()
