"""Wake-phrase matching and automatic 120-second clips."""
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import cliploop
import wake


class MatchTests(unittest.TestCase):
    def test_requested_pronunciations_match(self):
        for text in ("serana", "Ser ana", "se ra na", "[unk] hey serena",
                     "okay se ra na", "SERANA"):
            self.assertTrue(wake.matches(text), text)

    def test_everyday_speech_does_not_match(self):
        for text in ("the weather is nice today", "banana bread",
                     "sarah anna is coming over", "serenity now", "[unk]"):
            self.assertFalse(wake.matches(text), text)

    def test_word_boundaries_are_respected(self):
        self.assertFalse(wake.matches("serenading the crowd"))
        self.assertFalse(wake.matches("ser ananas"))

    def test_finished_phrase_needs_confident_words(self):
        confident = {"result": [{"word": "ser", "conf": 0.95},
                                 {"word": "ana", "conf": 0.91}], "text": "ser ana"}
        unsure = {"result": [{"word": "ser", "conf": 0.41},
                              {"word": "ana", "conf": 0.46}], "text": "ser ana"}
        self.assertTrue(wake.match_result(confident))
        self.assertFalse(wake.match_result(unsure))

    def test_unknown_tokens_do_not_break_a_phrase(self):
        result = {"result": [{"word": "[unk]", "conf": 1.0},
                              {"word": "se", "conf": 0.9},
                              {"word": "ra", "conf": 0.9},
                              {"word": "na", "conf": 0.9}], "text": "[unk] se ra na"}
        self.assertTrue(wake.match_result(result))


class GateTests(unittest.TestCase):
    def test_cooldown_suppresses_repeats(self):
        gate = wake.Gate(30)
        self.assertTrue(gate.allow(100))
        self.assertFalse(gate.allow(110))
        self.assertTrue(gate.allow(131))


class AutoCaptureTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for name, value in (('STATE_DIR', self.root / 'state'),
                            ('CONFIG_DIR', self.root / 'config')):
            patcher = patch.object(cliploop, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.app = cliploop.ClipLoop(dict(cliploop.DEFAULTS))

    def test_wake_capture_requests_the_configured_length(self):
        self.app.buffer_run.mkdir(parents=True)
        replay = self.app.buffer_run / 'replay.mp4'
        replay.write_bytes(b'video')
        self.app.pending.put('wake1')
        cap = cliploop.Capture('wake1', auto_seconds=120)
        self.app.captures[cap.id] = cap
        self.app.stopping.set()
        recorder = Mock()
        recorder.stdout = [str(replay) + '\n']
        self.app.recorder = recorder
        with patch.object(self.app, 'save') as save:
            self.app._read_output(recorder)
        save.assert_called_once_with('wake1', 120)
        self.assertTrue(cap.public()['auto'])

    def test_stalled_capture_is_released_and_dismissed(self):
        cap = cliploop.Capture('stalled')
        cap.created = time.time() - cliploop.CAPTURE_TIMEOUT_SECONDS - 1
        self.app.captures[cap.id] = cap
        self.app.pending.put(cap.id)
        self.app._expire_stalled_captures(time.time())
        self.assertEqual(cap.state, 'error')
        self.assertIn('display', cap.error)
        self.assertTrue(self.app.pending.empty())
        self.app.discard(cap.id)
        self.assertEqual(cap.state, 'discarded')

    def test_recent_capture_is_not_expired(self):
        cap = cliploop.Capture('fresh')
        self.app.captures[cap.id] = cap
        self.app.pending.put(cap.id)
        self.app._expire_stalled_captures(time.time())
        self.assertEqual(cap.state, 'capturing')
        self.assertEqual(self.app.pending.get_nowait(), cap.id)

    @patch('cliploop.subprocess.run')
    def test_placeholder_output_means_no_display(self, run):
        run.return_value = SimpleNamespace(returncode=0, stdout='s "Placeholder-1"\n')
        self.assertFalse(self.app._display_available())

    @patch('cliploop.subprocess.run')
    def test_real_output_means_display_present(self, run):
        run.return_value = SimpleNamespace(returncode=0, stdout='s "DP-1"\n')
        self.assertTrue(self.app._display_available())

    def test_recorder_stays_stopped_without_display(self):
        with patch.object(self.app, '_display_available', return_value=False):
            with patch.object(cliploop.subprocess, 'Popen') as popen:
                self.app._start_recorder()
        popen.assert_not_called()
        self.assertEqual(self.app.error, cliploop.NO_DISPLAY_ERROR)

    def test_recorder_starts_when_display_returns(self):
        recorder = Mock()
        recorder.poll.return_value = None
        with patch.object(self.app, '_display_available', return_value=True):
            with patch.object(cliploop.shutil, 'which', return_value='/usr/bin/gpu-screen-recorder'):
                with patch.object(cliploop.subprocess, 'Popen', return_value=recorder):
                    with patch.object(cliploop.threading, 'Thread'):
                        self.app._start_recorder()
        self.assertIs(self.app.recorder, recorder)
        self.assertEqual(self.app.error, "")

    def test_status_reports_wake_settings(self):
        status = self.app.status()['wake']
        self.assertTrue(status['enabled'])
        self.assertEqual(status['seconds'], 120)
        self.assertIn('error', status)

    def test_socket_wake_requests_the_configured_length(self):
        capture = Mock(return_value=SimpleNamespace(id='abc', state='capturing'))
        self.app.capture = capture
        result = cliploop.handle_command(self.app, 'wake')
        capture.assert_called_once_with(auto_seconds=120)
        self.assertEqual(result, {'id': 'abc', 'seconds': 120, 'state': 'capturing'})
        self.assertGreater(self.app.wake_last_trigger, 0)

    def test_toggle_is_written_to_config(self):
        self.app.set_wake_enabled(False)
        saved = json.loads((self.root / 'config' / 'config.json').read_text())
        self.assertFalse(saved['wake_enabled'])
        self.assertFalse(self.app.status()['wake']['enabled'])

    def test_bad_wake_length_is_rejected(self):
        (self.root / 'config').mkdir()
        config = dict(cliploop.DEFAULTS, wake_seconds=4000)
        (self.root / 'config' / 'config.json').write_text(json.dumps(config))
        with patch.object(cliploop, 'watch_link'):
            with self.assertRaises(ValueError):
                cliploop.load_config()


if __name__ == '__main__':
    unittest.main()
