# Clipping Software Linux

Lightweight instant replay for KDE Plasma on Wayland. The app is called
**Serana**. It keeps the last few minutes of your screen in memory. Press
**Ctrl+9**, choose a length, and get a video link you can paste into Discord.

> Clips are uploaded to a public host (Catbox, or Pomf if that fails). Anyone with the link can
> watch, and you may not be able to delete a clip. Don't share private footage.

## Install

You need Python 3, `ffmpeg`, `curl` and
[`gpu-screen-recorder`](https://git.dec05eba.com/gpu-screen-recorder/about/).

```bash
git clone https://github.com/cheroosky/clipping-software-linux.git
cd clipping-software-linux
bash install.sh
systemctl --user daemon-reload
systemctl --user enable --now cliploop.service
```

Approve the KDE screen sharing prompt the first time. If Ctrl+9 is already
taken, assign **Serana Save Replay** under System Settings → Shortcuts.

## Use

- `clipping open` opens the library, `clipping save` captures a replay, and
  `clipping status` prints the recorder state.
- Captures you don't choose expire after 15 minutes. A failed upload keeps the
  video so you can retry or download it.
- Open a clip in the library to rename it or cut a new clip from it.
- Say **"Serana"** to save the last two minutes hands-free. Speech is recognised
  on your computer with Vosk, and microphone audio is never stored by the
  listener. This part is optional and needs `uv` during installation.

## Settings

Edit `~/.config/cliploop/config.json`, then restart the service.

| Setting | Default | Meaning |
|---|---|---|
| `buffer_seconds` | 600 | How far back a replay can go. 10 minutes uses about 600 MB of memory |
| `buffer_gb` | 20 | Limit for temporary files |
| `bitrate_kbps` | 8000 | Recording quality |
| `resolution` | `1920x1080` | Largest recording size. `0x0` keeps the original |
| `fps` | 60 | Frames per second |
| `capture` | `portal` | Capture source for gpu-screen-recorder |
| `audio` | `default_output\|default_input` | System sound and microphone |
| `port` | 18764 | Port of the local page |
| `watch_base_url` | empty | Optional site that wraps clip links |
| `wake_enabled` | true | Listen for "Serana" |
| `wake_seconds` | 120 | Length of a voice clip |
| `wake_cooldown_seconds` | 30 | Pause between voice clips |
| `wake_source` | empty | Specific microphone, otherwise the default |

Logs and link history are in `~/.local/state/cliploop/`.

## Tests

```bash
python3 -m unittest
node test_capture_focus.cjs
```

## License

MIT. See [LICENSE](LICENSE).
