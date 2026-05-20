"""
Native messaging host for the source-recorder extension.

Captures page source (rendered DOM + served HTML) one record at a time. Each
record is one line of NDJSON in the host's output directory. The extension
streams whole pages with no truncation; rotation handled by BaseHost.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from common.host_base import BaseHost  # noqa: E402

DEFAULTS = {
    "outputDir": "~/LocalSourceRecorder",
    "captureRenderedDom": True,
    "captureServedHtml": True,
}

CONFIG_PATH = Path(__file__).parent.parent / "configs" / "source_recorder.config.json"


if __name__ == "__main__":
    BaseHost(
        default_config=DEFAULTS,
        config_path=CONFIG_PATH,
        file_prefix="source",
        host_name="source-recorder",
    ).run()
