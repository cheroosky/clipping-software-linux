"""Sharing failures must preserve footage; successful links must survive restart."""
import json
import io
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import cliploop
import sharing

URL = 'https://pomf2.lain.la/f/abc12345.mp4'
UPLOADED = {'url': URL, 'expires': '', 'host': 'Pomf'}


class ShareTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        state = patch.object(cliploop, 'STATE_DIR', self.root / 'state')
        state.start()
        self.addCleanup(state.stop)
        self.app = cliploop.ClipLoop(cliploop.DEFAULTS | {'watch_base_url': 'https://clipping.example'})
        source = self.root / 'source.mp4'
        source.write_bytes(b'test video')
        self.cap = cliploop.Capture('abc123', state='ready', source=source, seconds=5)
        self.app.captures[self.cap.id] = self.cap
        probe = patch.object(cliploop.subprocess, 'run', return_value=Mock(stdout='5'))
        probe.start()
        self.addCleanup(probe.stop)
        self.fit = patch.object(cliploop, 'fit_video', side_effect=lambda path, seconds: path).start()
        self.preview = patch.object(cliploop, 'preview_video', return_value={
            'width': 640, 'height': 360, 'thumbnail_url': 'https://pomf2.lain.la/f/preview123.jpg'}).start()
        self.addCleanup(patch.stopall)

    def test_failed_upload_survives_restart(self):
        self.cap.title = "A named moment"
        with patch.object(cliploop, 'upload_video', side_effect=RuntimeError('offline')):
            self.app._finish_save(self.cap)
        restarted = cliploop.ClipLoop(self.app.config)
        recovered = restarted.captures[self.cap.id]
        self.assertEqual(recovered.state, 'upload_error')
        self.assertEqual(recovered.title, 'A named moment')
        self.assertTrue(recovered.output.is_file())
        self.assertTrue(recovered.source.is_file())

    def test_rename_changes_future_share_metadata_and_survives_restart(self):
        with patch.object(cliploop, 'upload_video', return_value=UPLOADED):
            self.app._finish_save(self.cap)
        self.app.rename(self.cap.id, 'My best play & win')
        restarted = cliploop.ClipLoop(self.app.config)
        link = restarted.status()['links'][0]
        self.assertEqual(link['title'], 'My best play & win')
        self.assertIn('title=My+best+play+%26+win', link['watch_url'])
        self.assertEqual(link['url'], URL)

    def test_invalid_rename_keeps_existing_history(self):
        self.app.links = [{'id': 'one', 'url': URL}]
        with self.assertRaises(ValueError):
            self.app.rename('one', 'a' * 97)
        self.assertNotIn('title', self.app.links[0])

    def test_success_keeps_only_a_durable_link(self):
        with patch.object(cliploop, 'upload_video', return_value=UPLOADED):
            self.app._finish_save(self.cap)
        self.assertEqual(self.cap.state, 'shared')
        self.assertFalse((self.root / 'source.mp4').exists())
        self.assertFalse(list(self.app.upload_dir.glob('*.mp4')))
        self.assertFalse((self.root / 'Videos').exists())
        restarted = cliploop.ClipLoop(self.app.config)
        self.assertEqual(restarted.status()['links'][0]['url'], URL)

    def test_failed_upload_can_be_retried_without_losing_video(self):
        with patch.object(cliploop, 'upload_video', side_effect=[RuntimeError('offline'), UPLOADED]) as upload:
            self.app._finish_save(self.cap)
            self.assertEqual(self.cap.state, 'upload_error')
            self.assertTrue(self.cap.source.exists())
            self.assertTrue(self.cap.output.exists())
            prepared = self.cap.output
            self.assertEqual(self.app.links, [])
            self.app._finish_save(self.cap)
        self.assertEqual(self.cap.state, 'shared')
        self.assertEqual(upload.call_args_list[0].args[0], prepared)
        self.assertEqual(upload.call_args_list[1].args[0], prepared)

    def test_poster_failure_does_not_lose_a_successfully_uploaded_video(self):
        self.preview.side_effect = RuntimeError('Thumbnail host unavailable')
        with patch.object(cliploop, 'upload_video', return_value=UPLOADED):
            self.app._finish_save(self.cap)
        self.assertEqual(self.cap.state, 'shared')
        self.assertEqual(self.app.links[0]['url'], URL)
        self.assertNotIn('thumbnail_url', self.app.links[0])
        self.assertFalse(list(self.app.upload_dir.glob('*.mp4')))

    def test_history_retry_keeps_the_poster_without_publishing_it_twice(self):
        with patch.object(cliploop, 'upload_video', return_value=UPLOADED):
            with patch.object(cliploop, 'save_links', side_effect=OSError('disk full')):
                self.app._finish_save(self.cap)
            self.app._finish_save(self.cap)
        self.preview.assert_called_once()
        self.assertEqual(self.app.links[0]['thumbnail_url'], 'https://pomf2.lain.la/f/preview123.jpg')

    def test_history_failure_never_deletes_the_only_copy_or_reuploads(self):
        with patch.object(cliploop, 'upload_video', return_value=UPLOADED) as upload:
            with patch.object(cliploop, 'save_links', side_effect=OSError('disk full')):
                self.app._finish_save(self.cap)
            self.assertEqual(self.cap.state, 'upload_error')
            self.assertTrue(self.cap.output.exists())
            self.assertTrue(self.cap.source.exists())
            self.assertEqual(self.app.links, [])
            self.app._finish_save(self.cap)
            upload.assert_called_once()
        self.assertEqual(self.cap.state, 'shared')
        self.assertEqual(len(self.app.links), 1)

    def test_failed_compression_is_retried(self):
        self.fit.side_effect = [RuntimeError('encoder unavailable'), self.app.upload_dir / 'prepared.mp4']
        with patch.object(cliploop, 'upload_video', return_value=UPLOADED) as upload:
            self.app._finish_save(self.cap)
            upload.assert_not_called()
            self.assertTrue(self.cap.source.exists())
            self.fit.side_effect = lambda path, seconds: path
            self.app._finish_save(self.cap)
            upload.assert_called_once()
        self.assertEqual(self.cap.state, 'shared')

    def test_discard_failed_upload_removes_temporary_footage(self):
        with patch.object(cliploop, 'upload_video', side_effect=RuntimeError('offline')):
            self.app._finish_save(self.cap)
        self.app.discard(self.cap.id)
        self.assertFalse((self.root / 'source.mp4').exists())
        self.assertFalse(list(self.app.upload_dir.glob('*.mp4')))
        self.assertEqual(self.cap.state, 'discarded')

    def test_compatible_fast_start_video_is_not_reencoded(self):
        self.cap.source.write_bytes(b'\x00\x00\x00\x08ftyp\x00\x00\x00\x08moov\x00\x00\x00\x08mdat')
        streams = {'streams': [{'codec_type': 'video', 'codec_name': 'h264', 'pix_fmt': 'yuv420p'},
                                {'codec_type': 'audio', 'codec_name': 'aac'}]}
        with patch.object(sharing.subprocess, 'run', return_value=Mock(stdout=json.dumps(streams))) as run:
            self.assertEqual(sharing.fit_video(self.cap.source, 5), self.cap.source)
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[0][0], 'ffprobe')

    def test_uploaded_url_must_be_the_expected_https_video_host(self):
        for output in ['javascript:alert(1)', 'https://evil.invalid/a.mp4', URL + '\nextra', 'error']:
            with self.subTest(output=output), patch.object(sharing.subprocess, 'run',
                    return_value=Mock(returncode=0, stdout=output)):
                with self.assertRaisesRegex(RuntimeError, 'valid video link'):
                    sharing.upload_video(self.cap.source)

    def test_host_error_is_not_treated_as_a_link(self):
        with patch.object(sharing.subprocess, 'run', return_value=Mock(
                returncode=22, stdout='upload rejected', stderr='HTTP 413')):
            with self.assertRaisesRegex(RuntimeError, 'upload failed'):
                sharing.upload_video(self.cap.source)

    def test_upload_size_limit_is_checked_before_network_access(self):
        with patch.object(sharing, 'UPLOAD_LIMIT', 2), patch.object(sharing.subprocess, 'run') as run:
            with self.assertRaises(ValueError):
                sharing.upload_video(self.cap.source)
            run.assert_not_called()

    def test_successful_host_response_matches_the_uploaded_file(self):
        response = {'success': True, 'files': [{'url': URL, 'size': self.cap.source.stat().st_size}]}
        with patch.object(sharing, 'verify_video_link') as verify, \
             patch.object(sharing.subprocess, 'run', return_value=Mock(
                 returncode=0, stdout=json.dumps(response))):
            self.assertEqual(sharing.upload_video(self.cap.source), UPLOADED)
            verify.assert_called_once_with(URL)

    def test_host_metadata_mismatch_is_not_a_successful_upload(self):
        response = {'success': True, 'files': [{'url': URL, 'size': 0}]}
        with patch.object(sharing.subprocess, 'run', return_value=Mock(
                 returncode=0, stdout=json.dumps(response))):
            with self.assertRaisesRegex(RuntimeError, 'valid video link'):
                sharing.upload_video(self.cap.source)

    def test_upload_rejects_an_untrusted_response_url(self):
        response = {'success': True, 'files': [{'url': 'https://evil.invalid/a.mp4',
                    'size': self.cap.source.stat().st_size}]}
        with patch.object(sharing, 'verify_video_link') as verify, \
             patch.object(sharing.subprocess, 'run', return_value=Mock(
                 returncode=0, stdout=json.dumps(response))):
            with self.assertRaises(RuntimeError):
                sharing.upload_video(self.cap.source)
            verify.assert_not_called()

    def test_cookie_verification_page_is_not_a_playable_video(self):
        response = io.BytesIO(b'<html>Verification required</html>')
        response.status = 200
        response.headers = {'Content-Type': 'text/html'}
        with patch.object(sharing.urllib.request, 'urlopen', return_value=response):
            with self.assertRaisesRegex(RuntimeError, 'directly playable'):
                sharing.verify_video_link(URL)

    def test_fresh_media_range_request_is_validated(self):
        response = io.BytesIO(b'\x00\x00\x00\x20ftypisom' + b'0' * 20)
        response.status = 206
        response.headers = {'Content-Type': 'video/mp4', 'Content-Range': 'bytes 0-31/1024'}
        with patch.object(sharing.urllib.request, 'urlopen', return_value=response) as open_url:
            sharing.verify_video_link(URL)
            request = open_url.call_args.args[0]
            self.assertIsNone(request.get_header('Cookie'))
            self.assertIn('Discordbot', request.get_header('User-agent'))

    def test_download_attachment_is_not_accepted_as_inline_playback(self):
        response = io.BytesIO(b'\x00\x00\x00\x20ftypisom' + b'0' * 20)
        response.status = 206
        response.headers = {'Content-Type': 'video/mp4', 'Content-Disposition': 'attachment'}
        with patch.object(sharing.urllib.request, 'urlopen', return_value=response):
            with self.assertRaises(RuntimeError):
                sharing.verify_video_link(URL)

    def test_broken_partial_response_is_not_accepted_as_playable_media(self):
        response = io.BytesIO(b'\x00\x00\x00\x20ftypisom' + b'0' * 20)
        response.status = 206
        response.headers = {'Content-Type': 'video/mp4', 'Content-Range': 'bytes 64-95/1024'}
        with patch.object(sharing.urllib.request, 'urlopen', return_value=response):
            with self.assertRaisesRegex(RuntimeError, 'directly playable'):
                sharing.verify_video_link(URL)

    def test_legacy_filebin_history_can_still_be_loaded(self):
        path = self.root / 'legacy.json'
        sharing.save_links(path, [{'id': 'old', 'url': 'https://filebin.net/' + 'a' * 32 + '/clip.mp4'}])
        self.assertEqual(sharing.load_links(path)[0]['id'], 'old')

    def test_watch_link_preserves_the_video_and_adds_public_preview_details(self):
        value = sharing.watch_link(URL, 'https://clipping.example', {
            'width': 640, 'height': 360, 'thumbnail_url': 'https://pomf2.lain.la/f/poster123.jpg'})
        self.assertEqual(value, 'https://clipping.example/v/p2/abc12345?w=640&h=360&poster=p2%3Aposter123')
        self.assertEqual(sharing.watch_link('https://filebin.net/' + 'a'*32 + '/clip.mp4',
                                         'https://clipping.example'),
                         'https://filebin.net/' + 'a'*32 + '/clip.mp4')

    def test_watch_link_rejects_non_https_or_credential_bearing_origins(self):
        for base in ['javascript:alert(1)', 'https://user:secret@example.com', 'http://example.com',
                     'https://example.com/admin']:
            with self.subTest(base=base), self.assertRaises(ValueError):
                sharing.watch_link(URL, base)

    def test_watch_link_includes_a_valid_duration(self):
        from urllib.parse import parse_qs, urlsplit
        value = sharing.watch_link(URL, 'https://clipping.example', {'seconds': 120})
        self.assertEqual(parse_qs(urlsplit(value).query)['s'], ['120'])
        for invalid in [True, 0, -1, 3601, '120', 1.5]:
            value = sharing.watch_link(URL, 'https://clipping.example', {'seconds': invalid})
            self.assertNotIn('s', parse_qs(urlsplit(value).query))

    def test_share_endpoint_requires_the_local_app_token(self):
        handler = object.__new__(cliploop.make_handler(self.app))
        handler.headers = {}
        handler.path = '/api/share'
        handler._json = Mock()
        with patch.object(self.app, 'save') as share:
            handler.do_POST()
            share.assert_not_called()
        handler._json.assert_called_once_with(403, {'error': 'Forbidden'})

    def test_share_endpoint_starts_selected_clip_upload(self):
        handler = object.__new__(cliploop.make_handler(self.app))
        body = json.dumps({'id': self.cap.id, 'seconds': 5}).encode()
        handler.headers = {'X-ClipLoop-Token': self.app.token, 'Content-Length': str(len(body))}
        handler.path = '/api/share'
        handler.rfile = io.BytesIO(body)
        handler._json = Mock()
        with patch.object(self.app, 'save') as share:
            handler.do_POST()
            share.assert_called_once_with(self.cap.id, 5)
        handler._json.assert_called_once_with(202, {'ok': True})

    def test_atomic_history_write_keeps_old_links_on_failure(self):
        path = self.root / 'links.json'
        sharing.save_links(path, [{'id': 'one', 'url': URL}])
        with patch.object(sharing.os, 'fsync', side_effect=OSError('disk failure')):
            with self.assertRaises(OSError):
                sharing.save_links(path, [{'id': 'two', 'url': URL}])
        self.assertEqual(sharing.load_links(path)[0]['id'], 'one')

    def test_trim_endpoint_authorization_and_range(self):
        handler = object.__new__(cliploop.make_handler(self.app))
        handler.path = '/api/trim'
        handler.headers = {}
        handler._json = Mock()
        with patch.object(self.app, 'trim') as trim:
            handler.do_POST()
            trim.assert_not_called()
        handler._json.assert_called_once_with(403, {'error': 'Forbidden'})
        body = json.dumps({'id': 'parent', 'start': 1.3, 'end': 2.8}).encode()
        handler.headers = {'X-ClipLoop-Token': self.app.token, 'Content-Length': str(len(body))}
        handler.rfile = io.BytesIO(body)
        handler._json.reset_mock()
        with patch.object(self.app, 'trim', return_value=Mock(id='new')) as trim:
            handler.do_POST()
            trim.assert_called_once_with('parent', 1.3, 2.8)
        handler._json.assert_called_once_with(202, {'id': 'new'})
        self.assertFalse(list(self.root.glob('.links-*')))


if __name__ == '__main__':
    unittest.main()

class AutoCutAndFallbackTests(unittest.TestCase):
    def test_capture_remembers_tail_and_rejects_invalid_offsets(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(cliploop, 'STATE_DIR', Path(tmp)):
            app = cliploop.ClipLoop(cliploop.DEFAULTS)
            app.recorder = Mock()
            app.recorder.poll.return_value = None
            cap = app.capture(exclude_tail=6.25)
            self.assertEqual(cap.exclude_tail, 6.25)
            self.assertEqual(cap.public()['excluded_seconds'], 6.25)
            app.recorder.send_signal.assert_called_once()
            for value in (-1, float('nan'), float('inf'), True, '5', 1800):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    app.capture(exclude_tail=value)

    def test_catbox_failure_uses_pomf(self):
        with patch.object(sharing, '_upload_file', side_effect=[RuntimeError('connection timeout'), URL]) as upload, \
             patch.object(sharing, 'verify_video_link') as verify:
            result = sharing.upload_video(Path('test.mp4'))
        self.assertEqual(result, UPLOADED)
        self.assertEqual([c.args[3] for c in upload.call_args_list], ['Catbox', 'Pomf'])
        verify.assert_called_once_with(URL)

    def test_verified_catbox_result_uses_existing_watch_route(self):
        url = 'https://files.catbox.moe/example.mp4'
        with patch.object(sharing, '_upload_file', return_value=url) as upload, \
             patch.object(sharing, 'verify_video_link'):
            result = sharing.upload_video(Path('test.mp4'))
        upload.assert_called_once()
        self.assertEqual(result['host'], 'Catbox')
        self.assertIn('/v/c/example', sharing.watch_link(result['url'], 'https://clipping.example'))

    def test_failed_verification_retains_uploaded_url_for_retry(self):
        with patch.object(sharing, '_upload_file', side_effect=['https://files.catbox.moe/example.mp4', RuntimeError('offline')]), \
             patch.object(sharing, 'verify_video_link', side_effect=TimeoutError('media timeout')):
            with self.assertRaises(sharing.UploadedVideoError) as raised:
                sharing.upload_video(Path('test.mp4'))
        self.assertEqual(raised.exception.uploaded['url'], 'https://files.catbox.moe/example.mp4')

    def test_real_auto_cut_excludes_recorder_frames_and_keeps_audio(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(cliploop, 'STATE_DIR', Path(tmp)/'state'):
            root = Path(tmp)
            # The final second turns red, representing the switch into the recorder UI.
            source = root/'source.mp4'
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i',
                            'color=c=blue:s=160x90:r=15:d=4,drawbox=enable=gte(t\\,3):color=red:t=fill',
                            '-f', 'lavfi', '-i', 'sine=frequency=440:duration=4', '-shortest',
                            '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac', str(source)],check=True)
            app = cliploop.ClipLoop(cliploop.DEFAULTS)
            cap = cliploop.Capture('cut-check',state='ready',source=source,seconds=2,exclude_tail=1.2)
            app.captures[cap.id] = cap
            with patch.object(cliploop, 'upload_video', side_effect=RuntimeError('offline')), \
                 patch.object(cliploop, 'fit_video', side_effect=lambda path, seconds:path):
                app._finish_save(cap)
            self.assertEqual(cap.state, 'upload_error')
            self.assertAlmostEqual(cap.seconds, 2, delta=.05)
            info=json.loads(subprocess.check_output(['ffprobe','-v','error','-show_entries',
                           'format=duration:stream=codec_name','-of','json',str(cap.output)]))
            self.assertAlmostEqual(float(info['format']['duration']), 2, delta=.1)
            self.assertEqual([s['codec_name'] for s in info['streams']], ['h264','aac'])
            pixels=subprocess.check_output(['ffmpeg','-v','error','-sseof','-0.15','-i',str(cap.output),
                                            '-frames:v','1','-f','rawvideo','-pix_fmt','rgb24','-'])
            self.assertTrue(pixels)
            self.assertGreater(sum(pixels[2::3]), 3*sum(pixels[0::3]))
            recovered = cliploop.ClipLoop(app.config).captures[cap.id]
            self.assertEqual(recovered.exclude_tail, 1.2)
            self.assertGreater(recovered.retry_after, 0)
            self.assertEqual(recovered.upload_attempts, 1)
