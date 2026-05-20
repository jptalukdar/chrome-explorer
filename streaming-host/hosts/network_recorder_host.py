"""
Native messaging host for the network-recorder extension.

Thin entrypoint: holds network-recorder-specific defaults, points BaseHost at
configs/network_recorder.config.json, and runs the stdio loop.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from common.host_base import BaseHost  # noqa: E402

DEFAULTS = {
    "outputDir": "~/LocalNetworkRecorder",
    "maxFileSizeMb": 100,
    "flushIntervalMs": 500,
    "captureResponseBodies": True,
    "captureWebSocketFrames": True,
    "maxWebSocketFrameBytes": 4096,
    "captureTlsCerts": True,
    "captureCookies": True,
    "captureCookieValues": False,
    "capturePermissions": True,
    "captureSiteDataDomains": True,
    "captureConsole": False,
    "screenshotOnNavigation": False,
}

CONFIG_PATH = Path(__file__).parent.parent / "configs" / "network_recorder.config.json"


if __name__ == "__main__":
    BaseHost(
        default_config=DEFAULTS,
        config_path=CONFIG_PATH,
        file_prefix="recorder",
        host_name="network-recorder",
    ).run()
