#!/usr/bin/env bash
set -euo pipefail

project_dir="$(cd "$(dirname "$0")" && pwd)"
install -d "$HOME/.local/bin" "$HOME/.config/systemd/user" "$HOME/.local/share/applications" "$HOME/.local/share/kglobalaccel"

cat > "$HOME/.local/bin/clipping" <<EOF
#!/usr/bin/env bash
exec "$(command -v python3)" "$project_dir/cliploop.py" "\$@"
EOF
chmod +x "$HOME/.local/bin/clipping"

cat > "$HOME/.config/systemd/user/cliploop.service" <<EOF
[Unit]
Description=Clipping rolling replay recorder
After=graphical-session.target
PartOf=graphical-session.target

[Service]
Type=simple
ExecStart=$HOME/.local/bin/clipping start
Restart=always
RestartSec=5

[Install]
WantedBy=graphical-session.target
EOF

cat > "$HOME/.local/share/applications/cliploop.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Serana
Comment=Capture a replay and share a playable video link
Exec=$HOME/.local/bin/clipping open
Icon=$project_dir/clipping.svg
Categories=AudioVideo;Recorder;
Terminal=false
EOF

cat > "$HOME/.local/share/applications/cliploop-save.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Serana Save Replay
Comment=Capture the last moments and choose a clip length
Exec=$HOME/.local/bin/clipping save
Icon=$project_dir/clipping.svg
Categories=AudioVideo;Recorder;
Terminal=false
X-KDE-GlobalAccel-CommandShortcut=true
EOF
cp "$HOME/.local/share/applications/cliploop-save.desktop" "$HOME/.local/share/kglobalaccel/cliploop-save.desktop"

# Ctrl+9 in Qt key notation. KDE refuses occupied shortcuts.
if command -v busctl >/dev/null && busctl --user --quiet status org.kde.kglobalaccel >/dev/null 2>&1; then
  if busctl --user call org.kde.kglobalaccel /kglobalaccel org.kde.KGlobalAccel isGlobalShortcutAvailable is 67108921 cliploop-save.desktop | grep -q '^b true$'; then
    busctl --user call org.kde.kglobalaccel /kglobalaccel org.kde.KGlobalAccel doRegister as 4 cliploop-save.desktop _launch Clipping 'Launch Clipping Save Replay'
    busctl --user call org.kde.kglobalaccel /kglobalaccel org.kde.KGlobalAccel setShortcut asaiu 4 cliploop-save.desktop _launch Clipping 'Launch Clipping Save Replay' 1 67108921 0
  fi
fi

# Optional local wake phrase ("Serana"). Failure here never blocks recording.
if command -v uv >/dev/null 2>&1; then
  if [ ! -x "$project_dir/.voice-venv/bin/python" ]; then
    uv venv "$project_dir/.voice-venv" >/dev/null || true
  fi
  if [ -x "$project_dir/.voice-venv/bin/python" ] && ! "$project_dir/.voice-venv/bin/python" -c 'import vosk' >/dev/null 2>&1; then
    uv pip install --python "$project_dir/.voice-venv/bin/python" 'vosk==0.3.45' >/dev/null \
      && echo "Installed the offline speech engine for Serana's wake phrase." \
      || echo "Voice wake setup skipped: could not install vosk."
  fi
fi

model_dir="$project_dir/voice-models/vosk-model-small-en-us-0.15"
if [ ! -d "$model_dir" ] && command -v curl >/dev/null 2>&1; then
  archive="$(mktemp -d)/vosk-model-small-en-us-0.15.zip"
  if curl -fsSL https://alphacephei.com/vosk/models/vosk-model-small-en-us-0.15.zip -o "$archive"; then
    python3 - "$archive" "$project_dir/voice-models" <<'PY' || echo "Voice model extraction failed."
import sys, zipfile
from pathlib import Path
archive, root = Path(sys.argv[1]), Path(sys.argv[2]).resolve()
root.mkdir(parents=True, exist_ok=True)
with zipfile.ZipFile(archive) as bundle:
    for name in bundle.namelist():
        if not (root / name).resolve().is_relative_to(root):
            raise SystemExit("unsafe archive path")
    bundle.extractall(root)
PY
    echo "Installed the offline English voice model."
  else
    echo "Voice wake setup skipped: could not download the offline voice model."
  fi
fi

echo "Installed Clipping launchers, save action, and user service."
echo "Run: systemctl --user daemon-reload && systemctl --user enable --now cliploop.service"
echo "KDE shortcut: Ctrl+9 (if available). Check System Settings → Shortcuts."
