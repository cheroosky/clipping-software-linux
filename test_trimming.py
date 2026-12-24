import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import cliploop
import sharing
from urllib.error import HTTPError
from urllib.request import Request

from trimming import SafeRedirect, cut_video, validate_range


class TrimTests(unittest.TestCase):
    def test_invalid_ranges(self):
        for start, end in [(0, 0), (2, 1), (-1, 2), (0, 3601), (float('nan'), 2),
                           (0, float('inf')), (True, 2), ('0', 2), (0, .01)]:
            with self.subTest(start=start, end=end), self.assertRaises(ValueError):
                validate_range(start, end)

    def test_cut_and_failed_upload_retry_preserve_original(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            original = root / 'original.mp4'
            subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                            'testsrc2=size=160x90:rate=30', '-f', 'lavfi', '-i',
                            'sine=frequency=440:sample_rate=48000', '-t', '4',
                            '-c:v', 'libx264', '-g', '120', '-pix_fmt', 'yuv420p',
                            '-c:a', 'aac', str(original)], check=True, capture_output=True)
            digest = hashlib.sha256(original.read_bytes()).digest()
            target = root / 'cut.mp4'
            self.assertAlmostEqual(cut_video(original, target, 1.3, 2.8), 1.5)
            probe = json.loads(subprocess.check_output(['ffprobe', '-v', 'error',
                               '-show_streams', '-show_format', '-of', 'json', str(target)]))
            self.assertAlmostEqual(float(probe['format']['duration']), 1.5, delta=.06)
            self.assertEqual([s['codec_name'] for s in probe['streams']], ['h264', 'aac'])
            self.assertEqual(probe['streams'][0]['pix_fmt'], 'yuv420p')
            self.assertTrue(sharing.fast_start(target))
            # Compare the first decoded frame with the selected source frame, not the prior keyframe.
            def frame(path, seek):
                return subprocess.check_output(['ffmpeg', '-v', 'error', '-ss', str(seek),
                    '-i', str(path), '-frames:v', '1', '-f', 'rawvideo', '-pix_fmt', 'gray', '-'])
            a, b = frame(original, 1.3), frame(target, 0)
            self.assertEqual(len(a), len(b))
            self.assertLess(sum(abs(x-y) for x,y in zip(a,b))/len(a), 5)
            with self.assertRaises(ValueError):
                cut_video(original, root/'invalid.mp4', 3, 5)
            with patch.object(cliploop, 'STATE_DIR', root/'state'):
                app = cliploop.ClipLoop(cliploop.DEFAULTS)
            row = {'id': 'parent', 'url': 'https://pomf.lain.la/f/original.mp4', 'seconds': 4}
            app.links = [row.copy()]
            with patch.object(cliploop.threading, 'Thread'):
                cap = app.trim('parent', 1.3, 2.8)
                with self.assertRaises(ValueError):
                    app.trim('parent', 0, 1)
            def download(url, destination):
                destination.write_bytes(original.read_bytes())
            uploaded = {'url': 'https://pomf.lain.la/f/new.mp4', 'host': 'Pomf', 'expires': ''}
            with patch.object(cliploop, 'download_clip', side_effect=download) as fetch, \
                 patch.object(cliploop, 'preview_video', return_value={}), \
                 patch.object(cliploop, 'upload_video', side_effect=[RuntimeError('offline'), uploaded]):
                app._finish_save(cap)
                self.assertEqual(cap.state, 'upload_error')
                self.assertTrue(cap.output.exists())
                with patch.object(cliploop.threading, 'Thread'):
                    app.save(cap.id, 1)
                self.assertAlmostEqual(cap.seconds, 1.5)
                app._finish_save(cap)
                fetch.assert_called_once()
            self.assertEqual(cap.state, 'shared')
            self.assertEqual(app.links[1], row)
            self.assertEqual(app.links[0]['parent_id'], 'parent')
            self.assertAlmostEqual(app.links[0]['seconds'], 1.5)
            self.assertEqual(hashlib.sha256(original.read_bytes()).digest(), digest)
            self.assertFalse(list(app.upload_dir.glob('*.mp4')))


    def test_redirects_cannot_leave_the_known_https_mirrors_or_change_the_file(self):
        handler = SafeRedirect()
        source = Request('https://pomf2.lain.la/f/abc123.mp4')
        for url in ['http://pomf.lain.la/f/abc123.mp4', 'https://127.0.0.1/secret', 'https://evil.example/f/abc123.mp4', 'https://pomf.lain.la/f/other.mp4', 'https://user:pass@pomf.lain.la/f/abc123.mp4']:
            with self.assertRaises(HTTPError) as error:
                handler.redirect_request(source, None, 302, 'Moved', {}, url)
            error.exception.close()
        result = handler.redirect_request(source, None, 302, 'Moved', {}, 'https://pomf.lain.la/f/abc123.mp4')
        self.assertEqual(result.full_url, 'https://pomf.lain.la/f/abc123.mp4')


if __name__ == '__main__':
    unittest.main()
