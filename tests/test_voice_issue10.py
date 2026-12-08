"""Offline regression tests for configurable STT and actionable private TTS errors (#10)."""
import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import Mock, patch

from agent2telegram import stt, tts
from agent2telegram.bridge import Bridge
from agent2telegram.config import Config, ConfigError, load, save
from tests.test_bridge import _FakeClient
from tests.test_voice import _voice_bridge
from tests.test_stt_language import LanguageIsSent


def provider_error(code, payload, reason="fixture reason"):
    return urllib.error.HTTPError("https://example.invalid", code, reason, {},
                                  io.BytesIO(payload))


class VoiceIssue10Tests(unittest.TestCase):
    def test_issue10_model_in_request(self):
        capture = LanguageIsSent()._capture
        _, body = capture(model_id="scribe_v2", language="cs")
        self.assertIn('name="model_id"\r\n\r\nscribe_v2\r\n', body)
        self.assertIn('name="language_code"\r\n\r\ncs\r\n', body)
        _, default = capture()
        self.assertIn('name="model_id"\r\n\r\nscribe_v1\r\n', default)

    def test_issue10_model_dispatcher(self):
        with patch.object(stt, "transcribe_elevenlabs", return_value="ok") as call:
            self.assertEqual(stt.transcribe(b"a", api_key="fixture", model_id="scribe_v3"), "ok")
            self.assertEqual(call.call_args.kwargs["model_id"], "scribe_v3")

    def test_issue10_config_per_bot_and_legacy_default(self):
        with tempfile.TemporaryDirectory() as d:
            a, b = Path(d)/"a.json", Path(d)/"b.json"
            a.write_text(json.dumps({"agent":"codex","token":"1:2","stt_model_id":"scribe_v2"}))
            b.write_text(json.dumps({"agent":"codex","token":"1:2"}))
            self.assertEqual(load(a).stt_model_id, "scribe_v2")
            self.assertEqual(load(b).stt_model_id, "scribe_v1")
            save(load(a), a)
            self.assertEqual(load(a).stt_model_id, "scribe_v2")

    def test_issue10_invalid_model_is_rejected_without_echo(self):
        for invalid in ("", None, True, 123, "scribe_v2\r\nprivate-marker", "x"*129):
            with self.subTest(invalid_type=type(invalid)):
                cfg = Config(agent="codex", token="1:2", stt_model_id=invalid)
                with self.assertRaises(ConfigError) as err:
                    cfg.validate()
                self.assertNotIn("private-marker", str(err.exception))
                with self.assertRaises(stt.STTError):
                    stt.transcribe_elevenlabs(b"a", api_key="fixture", model_id=invalid,
                                              opener=Mock())

    def test_issue10_both_bridge_modes_pass_model(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Config(agent="codex", token="1:2", allowed_user_ids=[7],
                         workdir=d, elevenlabs_api_key="fixture", stt_model_id="scribe_v2")
            b = Bridge(cfg, client=_FakeClient())
            a = _voice_bridge(d)
            a.cfg.stt_model_id = "scribe_v3"
            a.tg = _FakeClient()
            with patch.object(stt, "transcribe", return_value="ok") as call:
                self.assertEqual(b._transcribe(7, "fake"), "ok")
                self.assertEqual(call.call_args.kwargs["model_id"], "scribe_v2")
                self.assertEqual(a._transcribe({"file_id":"fake"}, 7), "ok")
                self.assertEqual(call.call_args.kwargs["model_id"], "scribe_v3")

    def test_issue10_free_voice_error_is_actionable_without_private_body(self):
        secret = "sk_fixture_not_a_real_key"
        private = "PRIVATE-REPLY-TEXT"
        payload = json.dumps({"detail":{"message":"Free users cannot use library voices via the API. "
                              + private + " " + secret}}).encode()
        opener = Mock()
        opener.open.side_effect = provider_error(402, payload, secret)
        with self.assertRaises(tts.TTSError) as caught:
            tts.synthesize(private, api_key=secret, voice_id="V", opener=opener)
        error = str(caught.exception)
        self.assertIn("402", error)
        self.assertIn("Voice Library", error)
        self.assertNotIn(secret, error)
        self.assertNotIn(private, error)
        self.assertEqual(opener.open.call_count, 1)

    def test_issue10_unknown_error_body_is_not_exposed(self):
        for body in (b"PRIVATE-REPLY-TEXT", b'{"detail":{"message":"PRIVATE-REPLY-TEXT"}}',
                     b'{"detail":null}', b"x"*5000):
            with self.subTest(body_type=type(body)):
                error = tts._describe_error(provider_error(402, body, "PRIVATE-REPLY-TEXT"))
                self.assertIn("402", error)
                self.assertNotIn("PRIVATE-REPLY-TEXT", error)

    def test_issue10_http_error_response_is_closed(self):
        for status in (402, 403, 429, 503):
            with self.subTest(status=status):
                err = provider_error(status, b'{"detail":"PRIVATE"}', "PRIVATE")
                try:
                    tts._describe_error(err)
                    self.assertTrue(err.fp.closed)
                finally:
                    err.close()

    def test_issue10_retry_diagnostics_are_safe_and_responses_closed(self):
        secret = "PRIVATE-REPLY-TEXT"
        first = provider_error(503, b'{"detail":"PRIVATE"}', secret)
        second = provider_error(402, b'{"detail":"PRIVATE"}', secret)
        opener = Mock()
        opener.open.side_effect = [first, second]
        sleeper = Mock()
        with self.assertLogs("agent2telegram.tts", level="WARNING") as logs:
            with self.assertRaises(tts.TTSError) as caught:
                tts.synthesize("reply", api_key="fixture", voice_id="V", opener=opener,
                               retry_backoffs=(0.1,), sleeper=sleeper)
        self.assertNotIn(secret, str(caught.exception) + "\n".join(logs.output))
        self.assertEqual(opener.open.call_count, 2)
        sleeper.assert_called_once_with(0.1)
        self.assertTrue(first.fp.closed and second.fp.closed)

    def test_issue10_missing_ffmpeg_fallback_explains_reason(self):
        with tempfile.TemporaryDirectory() as d:
            b = _voice_bridge(d, on=True)
            with patch("agent2telegram.attach.shutil.which", return_value=None), \
                 patch.object(tts, "synthesize_long") as synth:
                b._send_final("original reply", key="ffmpeg")
            synth.assert_not_called()
            self.assertIn("original reply", b.tg.sent[-1])
            self.assertIn("ffmpeg", b.tg.sent[-1])

    def test_issue10_provider_failure_preserves_reply_and_gives_safe_hint(self):
        with tempfile.TemporaryDirectory() as d:
            b = _voice_bridge(d, on=True)
            opener = Mock()
            opener.open.side_effect = provider_error(402, b'{"detail":{"message":"Free users cannot use library voices via the API. PRIVATE"}}')
            original = tts.synthesize_long
            with patch("agent2telegram.attach.shutil.which", return_value="fixture-ffmpeg"), \
                 patch.object(tts, "synthesize_long", side_effect=lambda *a, **k: original(*a, **k, opener=opener)), \
                 self.assertLogs("agent2telegram.attach", level="WARNING") as logs:
                b._send_final("original reply", key="tts")
            combined = "\n".join(b.tg.sent)
            self.assertIn("original reply", combined)
            self.assertIn("Voice Library", combined)
            self.assertIn("402", "\n".join(logs.output))
            self.assertNotIn("PRIVATE", combined + "\n".join(logs.output))
