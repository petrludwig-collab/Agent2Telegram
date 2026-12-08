"""Fail closed when the driven Claude tmux session cannot be identified (issue #7)."""
import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

from agent2telegram.attach import AttachBridge
from agent2telegram.config import Config


class ClaudeTranscriptScopeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.own_cwd = "/home/user/bot-workdir"
        self.other_cwd = "/home/user/other-workdir"
        self.own = self.project(self.own_cwd, "own.jsonl", 1000)
        self.other = self.project(self.other_cwd, "other.jsonl", 9000)
        self.bridge = object.__new__(AttachBridge)
        self.bridge.cfg = Config(agent="claude-code", token="1:2", allowed_user_ids=[7],
                                 tmux_session="bot", transcript_path="auto")
        self.bridge._transcript = None
        self.bridge._turn_active = threading.Event()
        self.bridge._last_resolve = time.monotonic() - 10
        self.bridge._seek_to_turn = Mock()
        self.bridge._arm_background = Mock()
        home_patch = patch.object(Path, "home", return_value=self.home)
        home_patch.start()
        self.addCleanup(home_patch.stop)

    def project(self, cwd, name, mtime):
        path = self.home / ".claude" / "projects" / cwd.replace("/", "-") / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}\n", encoding="utf-8")
        os.utime(path, (mtime, mtime))
        return path

    def test_missing_cwd_never_selects_foreign_transcript(self):
        with patch.object(self.bridge, "_session_cwd", return_value=None):
            self.assertIsNone(self.bridge._resolve_transcript())

    def test_missing_cwd_does_not_scan_any_project(self):
        with patch.object(self.bridge, "_session_cwd", return_value=None), \
             patch.object(self.bridge, "_newest_under") as scan:
            self.assertIsNone(self.bridge._newest_claude())
            scan.assert_not_called()

    def test_missing_cwd_keeps_previously_selected_transcript(self):
        self.bridge._transcript = self.own
        with patch.object(self.bridge, "_session_cwd", return_value=None):
            for active in (False, True):
                if active:
                    self.bridge._turn_active.set()
                self.bridge._last_resolve = time.monotonic() - 10
                self.bridge._maybe_reresolve()
                self.assertEqual(self.bridge._transcript, self.own)
                self.bridge._seek_to_turn.assert_not_called()

    def test_recovery_selects_own_new_transcript_not_newer_foreign(self):
        self.bridge._transcript = self.own
        replacement = self.project(self.own_cwd, "new.jsonl", 2000)
        with patch.object(self.bridge, "_session_cwd", return_value=None):
            self.bridge._maybe_reresolve()
            self.assertEqual(self.bridge._transcript, self.own)
        self.bridge._last_resolve = time.monotonic() - 10
        with patch.object(self.bridge, "_session_cwd", return_value=self.own_cwd):
            self.bridge._maybe_reresolve()
        self.assertEqual(self.bridge._transcript, replacement)
        self.bridge._seek_to_turn.assert_called_once()

    def test_known_cwd_with_no_transcript_does_not_fall_back(self):
        with patch.object(self.bridge, "_session_cwd", return_value="/home/user/empty"):
            self.assertIsNone(self.bridge._newest_claude())

    def test_known_cwd_keeps_own_and_excludes_newer_subagent(self):
        p = self.own.parent / "session" / "subagents" / "child.jsonl"
        p.parent.mkdir(parents=True)
        p.write_text("{}\n")
        os.utime(p, (9999, 9999))
        with patch.object(self.bridge, "_session_cwd", return_value=self.own_cwd):
            self.assertEqual(self.bridge._newest_claude(), self.own)

    def test_explicit_transcript_still_works_without_cwd(self):
        self.bridge.cfg.transcript_path = str(self.own)
        with patch.object(self.bridge, "_session_cwd", return_value=None):
            self.assertEqual(self.bridge._resolve_transcript(), self.own)

    def test_tmux_empty_or_failed_response_is_unknown(self):
        for code, output in ((0, ""), (1, self.other_cwd + "\n")):
            with self.subTest(code=code), patch(
                    "agent2telegram.attach.subprocess.run",
                    return_value=subprocess.CompletedProcess([], code, output, "")):
                self.assertIsNone(self.bridge._session_cwd())

    def test_tmux_exact_session_target_prevents_prefix_match(self):
        with patch("agent2telegram.attach.subprocess.run",
                   return_value=subprocess.CompletedProcess([], 0, self.own_cwd + "\n", "")) as run:
            self.assertEqual(self.bridge._session_cwd(), self.own_cwd)
            self.assertEqual(run.call_args.args[0],
                             ["tmux", "display-message", "-p", "-t", "=bot:", "#{pane_current_path}"])

    def test_codex_cwd_lookup_keeps_existing_behavior(self):
        self.bridge.cfg.agent = "codex"
        with patch("agent2telegram.attach.subprocess.run",
                   return_value=subprocess.CompletedProcess([], 1, self.own_cwd + "\n", "")) as run:
            self.assertEqual(self.bridge._session_cwd(), self.own_cwd)
            self.assertEqual(run.call_args.args[0],
                             ["tmux", "display-message", "-p", "-t", "bot", "#{pane_current_path}"])

    def test_tmux_timeout_is_unknown(self):
        with patch("agent2telegram.attach.subprocess.run", side_effect=subprocess.TimeoutExpired("tmux", 5)):
            self.assertIsNone(self.bridge._resolve_transcript())


if __name__ == "__main__":
    unittest.main()
