#!/usr/bin/env bash
# Usage: ./install.sh <EXTENSION_ID>
# Example: ./install.sh abcdefghijklmnopqrstuvwxyz012345
#
# Find your extension ID at chrome://extensions (enable Developer mode)

set -euo pipefail

EXT_ID="${1:-}"
if [[ -z "$EXT_ID" ]]; then
  echo "Usage: $0 <EXTENSION_ID>"
  echo
  echo "Find your extension ID at chrome://extensions (enable Developer mode)"
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HOST_SCRIPT="$SCRIPT_DIR/recorder_host.py"

if ! command -v python3 &>/dev/null; then
  echo "ERROR: python3 not found in PATH. Install Python 3 and try again."
  exit 1
fi

# Determine NativeMessagingHosts directory
if [[ "$(uname)" == "Darwin" ]]; then
  NM_DIR="$HOME/Library/Application Support/Google/Chrome/NativeMessagingHosts"
else
  NM_DIR="$HOME/.config/google-chrome/NativeMessagingHosts"
fi

mkdir -p "$NM_DIR"

MANIFEST_DEST="$NM_DIR/com.localnetworkrecorder.recorder.json"

cat > "$MANIFEST_DEST" <<EOF
{
  "name": "com.localnetworkrecorder.recorder",
  "description": "Local Network Recorder file streaming host",
  "path": "$HOST_SCRIPT",
  "type": "stdio",
  "allowed_origins": ["chrome-extension://$EXT_ID/"]
}
EOF

chmod +x "$HOST_SCRIPT"

echo
echo "Installation complete!"
echo "  Extension ID : $EXT_ID"
echo "  Host manifest: $MANIFEST_DEST"
echo
echo "Reload the extension at chrome://extensions, then open the popup."
echo "You should see 'Host connected' in the Streaming section."
echo
