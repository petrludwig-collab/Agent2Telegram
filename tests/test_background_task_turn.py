"""A turn started by a finished background task belongs to whoever gave the last prompt (#11).

Claude Code wakes the agent with a NEW turn whose first record is a ``<task-notification>`` when
a subagent or a background command finishes. Nobody typed it, so it has no origin prefix, and the
bridge used to classify the whole turn as terminal-originated: the result the Telegram user was
waiting for was logged as "text NOT forwarded (turn not from Telegram)" and never arrived.
"""
import threading
import unittest

from agent2telegram.readers import ClaudeCodeReader, Ev

# Shape taken from a real transcript (Claude Code, 2026-12), trimmed to the fields that matter.
NOTIFICATION = {
    "type": "user",
    "origin": {"kind": "task-notification", "producer": "session-task"},
    "userType": "external",
    "message": {"content": "<task-notification>\n<task-id>a7067ceb88cf610b7</task-id>\n"
                           "<tool-use-id>toolu_01HXTFnSpXck3MQv1zLqV2Ya</tool-use-id>\n"
                           "<status>completed</status>\n</task-notification>"},
}
# Older Claude Code versions: no origin field, only the tag.
NOTIFICATION_NO_ORIGIN = {
    "type": "user",
    "message": {"content": "<task-notification>\n<status>completed</status>\n</task-notification>"},
}
HUMAN = {"type": "user", "origin": {"kind": "human"}, "message": {"content": "typed in the terminal"}}


class ReaderTests(unittest.TestCase):
    def test_notification_is_a_background_user_event(self):
        for rec in (NOTIFICATION, NOTIFICATION_NO_ORIGIN):
            evs = list(ClaudeCodeReader().parse(rec))
            self.assertEqual([(e.kind, e.background) for e in evs], [("user", True)])

    def test_a_typed_prompt_is_not_background(self):
        evs = list(ClaudeCodeReader().parse(HUMAN))
        self.assertEqual([(e.kind, e.background) for e in evs], [("user", False)])

    def test_explicit_human_origin_wins_over_the_tag(self):
        rec = {"type": "user", "origin": {"kind": "human"},
               "message": {"content": "<task-notification> pasted from a log"}}
        self.assertFalse(next(ClaudeCodeReader().parse(rec)).background)

    def test_tag_later_in_a_prompt_does_not_count(self):
        rec = {"type": "user", "message": {"content": "what does <task-notification> mean?"}}
        self.assertFalse(next(ClaudeCodeReader().parse(rec)).background)


class TurnOriginTests(unittest.TestCase):
    def _bridge(self):
        from agent2telegram.attach import AttachBridge
        b = object.__new__(AttachBridge)
        b._origins = ("[TG]", "Telegram:")
        b._turn_active = threading.Event()
        b._turn_from_tg = False
        b._last_prompt_from_tg = False
        return b

    def _finish_turn(self, b):
        b._turn_active.clear()

    def _notification(self):
        return Ev("user", text="<task-notification>…</task-notification>", background=True)

    def test_background_result_after_a_telegram_prompt_is_forwarded(self):
        b = self._bridge()
        b._handle_event(Ev("user", text="[TG] research this for me"))
        self._finish_turn(b)                       # agent: "running in the background", turn ends
        b._turn_from_tg = False                    # whatever the previous turn left behind
        b._handle_event(self._notification())
        self.assertTrue(b._turn_from_tg, "the result of work assigned from Telegram was kept local")

    def test_background_result_after_a_terminal_prompt_stays_local(self):
        b = self._bridge()
        b._handle_event(Ev("user", text="[TG] earlier question"))
        self._finish_turn(b)
        b._handle_event(Ev("user", text="run the tests in the background"))
        self._finish_turn(b)
        b._handle_event(self._notification())
        self.assertFalse(b._turn_from_tg)

    def test_several_notifications_in_a_row_keep_the_origin(self):
        b = self._bridge()
        b._handle_event(Ev("user", text="[TG] start three jobs"))
        for _ in range(3):
            self._finish_turn(b)
            b._handle_event(self._notification())
            self.assertTrue(b._turn_from_tg)

    def test_notification_inside_a_running_turn_changes_nothing(self):
        b = self._bridge()
        b._handle_event(Ev("user", text="[TG] hello"))
        b._turn_active.set()
        b._handle_event(self._notification())
        self.assertTrue(b._turn_from_tg)
        b2 = self._bridge()
        b2._turn_active.set()                      # a terminal turn is running
        b2._handle_event(self._notification())
        self.assertFalse(b2._turn_from_tg)

    def _notification_for(self, tool_id):
        return Ev("user", background=True,
                  text=f"<task-notification>\n<tool-use-id>{tool_id}</tool-use-id>\n</task-notification>")

    def test_task_started_in_terminal_stays_local_after_a_later_telegram_prompt(self):
        b = self._bridge()
        b._owner_chat = None                       # only the bookkeeping matters here
        b._handle_event(Ev("user", text="run the build in the background"))
        b._handle_event(Ev("tool", text="Bash", key="toolu_TERM"))
        self._finish_turn(b)
        b._handle_event(Ev("user", text="[TG] unrelated question"))
        self._finish_turn(b)
        b._handle_event(self._notification_for("toolu_TERM"))
        self.assertFalse(b._turn_from_tg, "a terminal task's result went to Telegram")

    def test_task_started_from_telegram_is_forwarded_after_a_later_terminal_prompt(self):
        b = self._bridge()
        b._owner_chat = None
        b._handle_event(Ev("user", text="[TG] research this"))
        b._handle_event(Ev("tool", text="Agent", key="toolu_TG"))
        self._finish_turn(b)
        b._handle_event(Ev("user", text="something typed locally"))
        self._finish_turn(b)
        b._handle_event(self._notification_for("toolu_TG"))
        self.assertTrue(b._turn_from_tg, "the Telegram user's result was kept local")

    def test_notification_in_the_same_drain_as_the_turn_end(self):
        b = self._bridge()
        b._owner_chat = None
        b._handle_event(Ev("user", text="build in the background"))
        b._handle_event(Ev("tool", text="Bash", key="toolu_TERM"))
        self._finish_turn(b)
        b._handle_event(Ev("user", text="[TG] question"))
        b._turn_active.set()                       # Telegram turn running
        b._handle_event(Ev("turn_end"))            # its end is read, applied after the drain
        b._handle_event(self._notification_for("toolu_TERM"))
        self.assertFalse(b._turn_from_tg, "the pending turn end hid the task's real origin")

    def test_unknown_tool_id_falls_back_to_last_prompt(self):
        b = self._bridge()
        b._owner_chat = None
        b._handle_event(Ev("user", text="[TG] hi"))
        self._finish_turn(b)
        b._handle_event(self._notification_for("toolu_from_before_restart"))
        self.assertTrue(b._turn_from_tg)

    def test_default_without_any_prompt_is_local(self):
        b = object.__new__(__import__("agent2telegram.attach", fromlist=["AttachBridge"]).AttachBridge)
        b._origins = ("[TG]",)
        b._turn_active = threading.Event()
        b._turn_from_tg = False                    # no _last_prompt_from_tg attribute at all
        b._handle_event(self._notification())
        self.assertFalse(b._turn_from_tg)


if __name__ == "__main__":
    unittest.main()
