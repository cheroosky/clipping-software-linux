"""Exercise real FFmpeg output, including files too small to need compression."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import sharing


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg tools required')
class FormatTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'source.mp4'

    def generate(self, *, compatible=True, fast=False, large=False):
        command = ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-f', 'lavfi', '-i',
                   'testsrc2=size=1280x720:rate=30' if large else 'testsrc=size=320x180:rate=24',
                   '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000',
                   '-t', '2' if large else '1', '-c:v', 'libx264', '-preset', 'ultrafast',
                   '-pix_fmt', 'yuv420p' if compatible else 'yuv444p',
                   '-c:a', 'aac' if compatible else 'alac']
        if large:
            command += ['-crf', '18']
        if fast:
            command += ['-movflags', '+faststart']
        subprocess.run([*command, str(self.path)], check=True, capture_output=True, timeout=30)

    def inspect(self, path):
        value = subprocess.run(['ffprobe', '-v', 'error', '-show_streams', '-of', 'json', str(path)],
                               check=True, capture_output=True, text=True, timeout=30)
        streams = json.loads(value.stdout)['streams']
        video = next(s for s in streams if s['codec_type'] == 'video')
        audio = next(s for s in streams if s['codec_type'] == 'audio')
        self.assertEqual((video['codec_name'], video['pix_fmt'], audio['codec_name']),
                         ('h264', 'yuv420p', 'aac'))
        self.assertTrue(sharing.fast_start(path))
        subprocess.run(['ffmpeg', '-v', 'error', '-i', str(path), '-f', 'null', '-'],
                       check=True, capture_output=True, timeout=30)

    def test_small_incompatible_video_and_audio_are_converted(self):
        self.generate(compatible=False)
        self.assertLess(self.path.stat().st_size, sharing.UPLOAD_LIMIT)
        result = sharing.fit_video(self.path, 1)
        self.assertNotEqual(result, self.path)
        self.inspect(result)

    def test_compatible_video_is_remuxed_for_fast_start_without_reencoding(self):
        self.generate()
        self.assertFalse(sharing.fast_start(self.path))
        result = sharing.fit_video(self.path, 1)
        self.inspect(result)
        def digest(path):
            return subprocess.run(['ffmpeg', '-v', 'error', '-i', str(path), '-map', '0:v:0',
                                   '-c', 'copy', '-f', 'hash', '-hash', 'sha256', '-'],
                                  check=True, capture_output=True, timeout=30).stdout
        self.assertEqual(digest(self.path), digest(result))

    def test_compatible_fast_start_file_stays_unchanged(self):
        self.generate(fast=True)
        self.assertEqual(sharing.fit_video(self.path, 1), self.path)

    def test_large_video_is_compressed_under_the_budget(self):
        self.generate(large=True)
        with patch.object(sharing, 'UPLOAD_LIMIT', 250_000):
            self.assertGreater(self.path.stat().st_size, sharing.UPLOAD_LIMIT)
            result = sharing.fit_video(self.path, 2)
            self.assertLessEqual(result.stat().st_size, sharing.UPLOAD_LIMIT)
            self.inspect(result)

    def test_poster_is_a_real_jpeg_and_temporary_image_is_removed(self):
        self.generate(compatible=True, fast=True)
        images = []
        def upload(image):
            images.append(image)
            self.assertTrue(image.is_file())
            self.assertTrue(image.read_bytes().startswith(b'\xff\xd8\xff'))
            return 'https://pomf2.lain.la/f/poster123.jpg'
        with patch.object(sharing, 'upload_image', side_effect=upload):
            preview = sharing.preview_video(self.path, 1)
        self.assertEqual((preview['width'], preview['height']), (320, 180))
        self.assertEqual(preview['thumbnail_url'], 'https://pomf2.lain.la/f/poster123.jpg')
        self.assertFalse(images[0].exists())


if __name__ == '__main__':
    unittest.main()
