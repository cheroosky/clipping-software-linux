"""Video hosting and durable share-link history for Clipping."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import urllib.request
from urllib.parse import urlencode, urlsplit

UPLOAD_LIMIT = 200_000_000


def watch_link(url: str, base_url: str, details: dict | None = None) -> str:
    """Build a stateless public watch URL; preserve legacy hosts as direct links."""
    if not base_url:
        return url
    base = urlsplit(base_url)
    if (base.scheme != 'https' or not base.hostname or base.username or base.password or
            base.path not in ('', '/') or base.query or base.fragment):
        raise ValueError('The watch website must be an HTTPS origin.')
    source = urlsplit(url)
    provider = {'pomf.lain.la': 'p', 'pomf2.lain.la': 'p2', 'files.catbox.moe': 'c'}.get(source.hostname)
    if not provider or not valid_link(url):
        return url
    identifier = Path(source.path).stem
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', identifier):
        return url
    details = details or {}
    query = {}
    for key in ('width', 'height'):
        if type(details.get(key)) is int and 16 <= details[key] <= 8192:
            query['w' if key == 'width' else 'h'] = details[key]
    thumbnail = urlsplit(details.get('thumbnail_url', ''))
    thumb_provider = {'pomf.lain.la': 'p', 'pomf2.lain.la': 'p2', 'files.catbox.moe': 'c'}.get(thumbnail.hostname)
    if (thumb_provider and thumbnail.scheme == 'https' and
            re.fullmatch(r'(?:/f)?/[A-Za-z0-9_-]{1,128}\.jpg', thumbnail.path)):
        query['poster'] = thumb_provider + ':' + Path(thumbnail.path).stem
    if details.get('title'):
        query['title'] = str(details['title'])[:96]
    if type(details.get('seconds')) is int and 1 <= details['seconds'] <= 3600:
        query['s'] = details['seconds']
    result = base_url.rstrip('/') + '/v/' + provider + '/' + identifier
    return result + ('?' + urlencode(query) if query else '')


def valid_link(value: str) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(
        r'https://(?:files\.catbox\.moe/[A-Za-z0-9_-]+\.mp4|filebin\.net/[a-f0-9]{32}/clip\.mp4|'
        r'(?:pomf|pomf2)\.lain\.la/f/[A-Za-z0-9_-]+\.mp4)', value))


def verify_video_link(url: str):
    """Require a fresh, cookie-free media response instead of a download interstitial."""
    request = urllib.request.Request(url, headers={
        'User-Agent': 'Mozilla/5.0 (compatible; Discordbot/2.0; +https://discordapp.com)',
        'Range': 'bytes=0-31',
    })
    with urllib.request.urlopen(request, timeout=10) as response:
        content_type = response.headers.get('Content-Type', '').split(';')[0].strip().lower()
        disposition = response.headers.get('Content-Disposition', '').lower()
        content_range = response.headers.get('Content-Range', '')
        range_ok = bool(re.fullmatch(r'bytes 0-31/[0-9]+', content_range))
        if (response.status not in (200, 206) or content_type != 'video/mp4' or
                (response.status == 206 and not range_ok) or
                'attachment' in disposition or response.read(32)[4:8] != b'ftyp'):
            raise RuntimeError('The video host is not serving a directly playable MP4. Retry upload.')
        return {'media_verified': True, 'byte_ranges': range_ok}


class UploadedVideoError(RuntimeError):
    def __init__(self, uploaded: dict, message: str):
        super().__init__(message)
        self.uploaded = uploaded


def _upload_file(path: Path, extension: str, mime: str, host: str = 'Catbox') -> str:
    if not path.is_file() or not 0 < path.stat().st_size <= UPLOAD_LIMIT:
        raise ValueError('The prepared video must be between 1 byte and 200 MB.')
    limit = 600 if extension == 'mp4' else 45
    if host == 'Catbox':
        form = ['--form', 'reqtype=fileupload', '--form', f'fileToUpload=@{path};filename=clip.{extension};type={mime}']
        endpoint = 'https://catbox.moe/user/api.php'
    else:
        form = ['--form', f'files[]=@{path};filename=clip.{extension};type={mime}']
        endpoint = 'https://pomf.lain.la/upload.php'
    result = subprocess.run([
        'curl', '--fail-with-body', '--silent', '--show-error', '--proto', '=https',
        '--ipv4', '--connect-timeout', '8', '--max-time', str(limit),
        '--speed-limit', '1024', '--speed-time', '30',
        *form, endpoint,
    ], capture_output=True, text=True, timeout=limit + 10)
    if result.returncode:
        raise RuntimeError(f'{host} upload failed: ' + (result.stderr.strip() or result.stdout.strip())[-300:])
    try:
        if host == 'Catbox':
            url = result.stdout.strip()
            expected = rf'https://files\.catbox\.moe/[A-Za-z0-9_-]+\.{extension}'
        else:
            response = json.loads(result.stdout)
            uploaded = response['files'][0]
            url = uploaded['url']
            if response.get('success') is not True or int(uploaded['size']) != path.stat().st_size:
                raise ValueError('Upload metadata mismatch')
            expected = rf'https://(?:pomf|pomf2)\.lain\.la/f/[A-Za-z0-9_-]+\.{extension}'
        if not isinstance(url, str) or not re.fullmatch(expected, url):
            raise ValueError('Unexpected upload host')
    except (ValueError, KeyError, TypeError, IndexError):
        raise RuntimeError(f'{host} did not return a valid video link. Try again later.')
    return url


def upload_video(path: Path) -> dict:
    errors = []
    uploaded = None
    for host in ('Catbox', 'Pomf'):
        try:
            url = _upload_file(path, 'mp4', 'video/mp4', host)
            uploaded = {'url': url, 'expires': '', 'host': host}
            verify_video_link(url)
            return uploaded
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            errors.append(str(exc))
    message = 'Sharing is temporarily unavailable. Your clip is kept locally. ' + ' | '.join(errors)
    if uploaded:
        raise UploadedVideoError(uploaded, message)
    raise RuntimeError(message)


def upload_image(path: Path) -> str:
    errors = []
    for host in ('Catbox', 'Pomf'):
        try:
            url = _upload_file(path, 'jpg', 'image/jpeg', host)
            request = urllib.request.Request(url, headers={
                'User-Agent': 'Mozilla/5.0 (compatible; Discordbot/2.0; +https://discordapp.com)',
                'Range': 'bytes=0-31',
            })
            with urllib.request.urlopen(request, timeout=10) as response:
                if (response.status not in (200, 206) or
                        response.headers.get('Content-Type', '').split(';')[0].lower() != 'image/jpeg' or
                        'attachment' in response.headers.get('Content-Disposition', '').lower() or
                        response.read(3) != b'\xff\xd8\xff'):
                    raise RuntimeError('The thumbnail host did not return a viewable image.')
            return url
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            errors.append(str(exc))
    raise RuntimeError('Thumbnail upload failed: ' + ' | '.join(errors))


def preview_video(path: Path, seconds: float) -> dict:
    """Publish a small JPEG poster; callers can retain the video link if this fails."""
    result = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0',
                             '-show_entries', 'stream=width,height', '-of', 'json', str(path)],
                            check=True, capture_output=True, text=True, timeout=30)
    stream = json.loads(result.stdout)['streams'][0]
    width, height = int(stream['width']), int(stream['height'])
    if width <= 0 or height <= 0:
        raise ValueError('Invalid video dimensions.')
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.preview-', suffix='.jpg', delete=False) as file:
        thumbnail = Path(file.name)
    try:
        subprocess.run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-y',
                        '-ss', f'{min(max(seconds, 0) * .25, 1):.3f}', '-i', str(path),
                        '-frames:v', '1', '-vf', r'scale=min(640\,iw):-2',
                        '-q:v', '3', '-update', '1', str(thumbnail)],
                       check=True, capture_output=True, timeout=60)
        if not thumbnail.is_file() or not thumbnail.stat().st_size:
            raise RuntimeError('Could not prepare a thumbnail.')
        return {'width': width, 'height': height, 'thumbnail_url': upload_image(thumbnail)}
    finally:
        thumbnail.unlink(missing_ok=True)


def load_links(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows = json.loads(path.read_text())
    if not isinstance(rows, list) or any(
            not isinstance(row, dict) or not valid_link(row.get('url')) for row in rows):
        raise ValueError('The saved share-link history is invalid.')
    return rows


def save_links(path: Path, rows: list[dict]):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, prefix='.links-',
                                         delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(rows, stream, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)


def encode(source: Path, target: Path, bitrate: int, *, seek=(), length=(), height=0,
           fps=(), audio: str = '160k', strict: bool = False, gpu: bool = True):
    """Encode H.264 on the GPU; use a low-priority CPU encode when that is unavailable.

    strict keeps the bitrate from ever rising above the target, for size limits.
    """
    peak = bitrate if strict else bitrate * 3 // 2
    def run(before, video):
        subprocess.run(['nice', '-n', '19', 'ffmpeg', '-hide_banner', '-loglevel', 'error', '-nostdin', '-y',
                        *before, *seek, '-i', str(source), *length, '-map', '0:v:0', '-map', '0:a:0?',
                        *video, *fps, '-b:v', str(bitrate), '-maxrate', str(peak),
                        '-bufsize', str(bitrate if strict else bitrate * 2), '-c:a', 'aac', '-b:a', audio,
                        '-movflags', '+faststart', str(target)],
                       check=True, capture_output=True, text=True, timeout=3600)

    device = next(iter(sorted(Path('/dev/dri').glob('renderD*'))), None)
    if gpu and device:
        size = f'w=-2:h=min({height}\\,ih):' if height else ''
        try:
            return run(['-hwaccel', 'vaapi', '-hwaccel_device', str(device),
                        '-hwaccel_output_format', 'vaapi'],
                       ['-vf', f'scale_vaapi={size}format=nv12', '-c:v', 'h264_vaapi', '-rc_mode', 'VBR'])
        except subprocess.CalledProcessError:
            pass
    size = f',scale=-2:min({height}\\,ih)' if height else ''
    run([], ['-vf', f'scale=trunc(iw/2)*2:trunc(ih/2)*2{size}', '-c:v', 'libx264',
             '-preset', 'veryfast', '-pix_fmt', 'yuv420p', '-threads', '4'])


def fast_start(path: Path) -> bool:
    """Inspect MP4 top-level boxes without reading the full video into memory."""
    with path.open('rb') as stream:
        end = path.stat().st_size
        while stream.tell() + 8 <= end:
            offset = stream.tell()
            header = stream.read(8)
            length = int.from_bytes(header[:4], 'big')
            kind = header[4:]
            header_size = 8
            if length == 1:
                extended = stream.read(8)
                if len(extended) != 8:
                    return False
                length = int.from_bytes(extended, 'big')
                header_size = 16
            if length < header_size or offset + length > end:
                return False
            if kind == b'moov':
                return True
            if kind == b'mdat':
                return False
            stream.seek(offset + length)
    return False


def fit_video(path: Path, seconds: float) -> Path:
    """Normalize every clip for playback, preserving compatible video losslessly."""
    probe = subprocess.run(['ffprobe', '-v', 'error', '-show_streams', '-of', 'json', str(path)],
                           check=True, capture_output=True, text=True, timeout=30)
    streams = json.loads(probe.stdout)['streams']
    video = next((s for s in streams if s.get('codec_type') == 'video'), None)
    if video is None:
        raise ValueError('The clip contains no video stream.')
    audio = [s for s in streams if s.get('codec_type') == 'audio']
    compatible = (video.get('codec_name') == 'h264' and video.get('pix_fmt') == 'yuv420p'
                  and (not audio or audio[0].get('codec_name') == 'aac'))
    small = path.stat().st_size <= UPLOAD_LIMIT
    if small and compatible and fast_start(path):
        return path
    target = path.with_name(path.stem + '-upload.mp4')
    bitrate = min(8_000_000, int(UPLOAD_LIMIT * 8 * .88 / seconds) - 96_000)
    if bitrate < 150_000:
        raise ValueError('This clip is too long for the video host. Choose a shorter clip.')
    height = 720 if bitrate < 2_000_000 else 1080
    try:
        if small and compatible:
            subprocess.run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-y', '-i', str(path),
                            '-map', '0:v:0', '-map', '0:a:0?', '-c', 'copy',
                            '-movflags', '+faststart', str(target)],
                           check=True, capture_output=True, timeout=3600)
        else:
            # GPU encoders cannot reach very low bitrates, so long clips may need the CPU.
            for gpu in (True, False):
                encode(path, target, bitrate, height=height, fps=('-r', '30'), audio='96k',
                       strict=True, gpu=gpu)
                if target.stat().st_size <= UPLOAD_LIMIT:
                    break
        if not target.is_file() or not 0 < target.stat().st_size <= UPLOAD_LIMIT:
            raise RuntimeError('The compressed clip is still over 200 MB. Choose a shorter clip.')
        return target
    except Exception:
        target.unlink(missing_ok=True)
        raise
