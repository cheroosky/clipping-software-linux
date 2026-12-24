"""Download library footage and make frame-accurate, independently playable cuts."""
import json
import math
import subprocess
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from sharing import encode, valid_link


class SafeRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        original, target = urlsplit(request.full_url), urlsplit(newurl)
        allowed = {'files.catbox.moe'} if original.hostname == 'files.catbox.moe' else {'pomf.lain.la', 'pomf2.lain.la'}
        if target.scheme != 'https' or target.hostname not in allowed or target.username or target.password or target.port or target.path != original.path:
            raise HTTPError(newurl, 502, 'Unsafe media redirect', headers, fp)
        return super().redirect_request(request, fp, code, msg, headers, newurl)


def validate_range(start, end):
    if (type(start) not in (int, float) or type(end) not in (int, float) or
            not math.isfinite(start) or not math.isfinite(end) or
            not 0 <= start < end <= 3600 or end - start < .1):
        raise ValueError('Choose a start and end between 0 and 3600 seconds, at least 0.1 seconds apart.')


def download_clip(url, target):
    if not valid_link(url):
        raise ValueError('This clip has no supported video link.')
    deadline = time.monotonic() + 600
    try:
        with build_opener(SafeRedirect()).open(Request(url, headers={'User-Agent': 'Clipping/1.0'}), timeout=30) as response:
            if response.status != 200 or response.headers.get('Content-Type', '').split(';')[0].lower() != 'video/mp4':
                raise ValueError('The original clip is no longer available as a video.')
            total = 0
            with target.open('wb') as stream:
                while chunk := response.read(65536):
                    total += len(chunk)
                    if total > 250_000_000 or time.monotonic() > deadline:
                        raise ValueError('The original clip is too large or took too long to download.')
                    stream.write(chunk)
            if total < 32:
                raise ValueError('The original clip is empty.')
    except Exception:
        target.unlink(missing_ok=True)
        raise


def cut_video(source, target, start, end):
    validate_range(start, end)
    probe = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration,bit_rate',
                            '-of', 'json', str(source)],
                           check=True, capture_output=True, text=True, timeout=30)
    details = json.loads(probe.stdout)['format']
    duration = float(details['duration'])
    if not math.isfinite(duration) or end > duration + .1 or start >= duration:
        raise ValueError('The selected range extends beyond the original clip. Reload it and try again.')
    seconds = min(end, duration) - start
    try:
        # Match the original bitrate, with a floor so short or dark clips stay sharp.
        bitrate = max(4_000_000, int(details.get('bit_rate') or 0))
        encode(source, target, bitrate, seek=('-ss', f'{start:.6f}'), length=('-t', f'{seconds:.6f}'))
        if not target.is_file() or not target.stat().st_size:
            raise ValueError('The cut produced an empty video.')
    except Exception:
        target.unlink(missing_ok=True)
        raise
    return seconds
