# streaming-host

Native messaging hosts for the `chrome-explorer` extension suite. Each extension
streams captured data to its own host process via the Chrome native messaging
protocol; each host writes NDJSON to a local directory. Output never leaves
the machine.

## Architecture

```
+----------------------+        +---------------------------+        +------------------+
| network-recorder ext | <----> | network_recorder_host.py  | -----> | ~/LocalNetwork…  |
+----------------------+ stdio  +---------------------------+ files  +------------------+
                                                                       *.ndjson

+----------------------+        +---------------------------+        +------------------+
| source-recorder ext  | <----> | source_recorder_host.py   | -----> | ~/LocalSource…   |
+----------------------+ stdio  +---------------------------+ files  +------------------+
                                                                       *.ndjson
```

Chrome's native messaging spawns **one OS process per extension's
`connectNative()` call** — the two hosts above run as fully independent
processes with no shared file handles, no shared sockets, and no coordination.
A third extension added later behaves the same way. Simultaneous captures from
multiple extensions just work.

All hosts share one tiny library (`common/`) for the wire format, the NDJSON
output file with rotation, and the message dispatch loop. Each host's
entrypoint in `hosts/` is ~20 lines: just defaults + a `BaseHost` constructor.

## Layout

```
streaming-host/
├── common/                 # shared library (do not modify per-host)
│   ├── native_messaging.py # 4-byte-prefix + UTF-8 JSON wire format
│   ├── session_file.py     # NDJSON output file with size-based rotation
│   └── host_base.py        # BaseHost: PING / GET_CONFIG / SESSION_* / RECORD
├── hosts/                  # one entrypoint per extension
│   ├── network_recorder_host.py
│   └── source_recorder_host.py
├── configs/                # one config + schema per host (hot-reloaded)
│   ├── network_recorder.config.json
│   ├── network_recorder.config.schema.json
│   ├── source_recorder.config.json
│   └── source_recorder.config.schema.json
└── manifests/              # native messaging manifest templates
    ├── com.localnetworkrecorder.recorder.json
    └── com.localsourcerecorder.recorder.json
```

Output safety: hosts only ever write `.ndjson`. Captured HTML / response bodies
live inside JSON-escaped strings, so the output directory cannot accidentally
render hostile content when browsed.

## Manual installation

Pick the host you want to install (`network_recorder` or `source_recorder`).
Substitute `<name>` accordingly below.

### 1. Get the extension ID

Load the matching extension as unpacked at `chrome://extensions` (Developer
mode on) and copy its 32-character ID.

### 2. Copy and edit the manifest

Copy `manifests/com.local<name>.recorder.json` to Chrome's NativeMessagingHosts
directory:

| OS      | Destination |
|---------|-------------|
| Windows | `%APPDATA%\Google\Chrome\NativeMessagingHosts\com.local<name>.recorder.json` |
| macOS   | `~/Library/Application Support/Google/Chrome/NativeMessagingHosts/com.local<name>.recorder.json` |
| Linux   | `~/.config/google-chrome/NativeMessagingHosts/com.local<name>.recorder.json` |

Edit the copied file:

- Replace `PLACEHOLDER_EXTENSION_ID` with the ID from step 1.
- Replace `PLACEHOLDER_HOST_PATH` with the absolute path to a launcher that
  invokes `python <repo>/streaming-host/hosts/<name>_host.py`.

**Windows launcher** — create a `.bat` next to the host script:

```bat
@echo off
python "C:\path\to\streaming-host\hosts\<name>_host.py" %*
```

Set `path` in the manifest to that `.bat`.

**macOS / Linux launcher** — make the script itself executable
(`chmod +x streaming-host/hosts/<name>_host.py`) and set `path` directly to
the script.

### 3. Windows only — registry entry

```bat
reg add "HKCU\Software\Google\Chrome\NativeMessagingHosts\com.local<name>.recorder" /ve /t REG_SZ /d "%APPDATA%\Google\Chrome\NativeMessagingHosts\com.local<name>.recorder.json" /f
```

### 4. Reload the extension

Open `chrome://extensions` and reload. The extension's popup should report
the host as connected.

## Configuration

Each host reads `configs/<name>.config.json` on startup and on every file
modification (`mtime`-watched, no restart needed). See the matching
`*.config.schema.json` for the full list of fields. Anything missing falls
back to the in-code `DEFAULTS` in the host entrypoint.

## Adding a new extension + host

Three files and you're done — no install scripts to maintain.

1. **`hosts/<name>_host.py`** — ~20 lines. Copy `hosts/source_recorder_host.py`,
   change `DEFAULTS`, the config filename, `file_prefix`, and `host_name`.
2. **`configs/<name>.config.json`** (+ `.schema.json`) — your defaults serialised
   to disk so users can edit at runtime.
3. **`manifests/com.local<name>.recorder.json`** — copy
   `manifests/com.localsourcerecorder.recorder.json` and change the `name`
   and `description`.

Then follow the manual installation steps above with the new `<name>`.

### Naming conventions

| Thing                | Convention                              | Example                                  |
|----------------------|-----------------------------------------|------------------------------------------|
| Extension folder     | `<kebab-name>/`                         | `source-recorder/`                       |
| Host entrypoint      | `<snake_name>_host.py`                  | `source_recorder_host.py`                |
| Config file          | `<snake_name>.config.json`              | `source_recorder.config.json`            |
| Native messaging key | `com.local<flat-name>.recorder`         | `com.localsourcerecorder.recorder`       |
| Output prefix        | `<short>` (passed as `file_prefix`)     | `source`                                 |
| Default output dir   | `~/Local<TitleName>`                    | `~/LocalSourceRecorder`                  |

## Wire protocol (for reference)

All messages are JSON, framed by a 4-byte little-endian length prefix.

| Direction         | Type             | Payload                                         | Response               |
|-------------------|------------------|-------------------------------------------------|------------------------|
| extension → host  | `PING`           | —                                               | `PONG`                 |
| extension → host  | `GET_CONFIG`     | —                                               | `CONFIG` + merged config |
| extension → host  | `SESSION_START`  | `sessionId`                                     | `SESSION_STARTED` + `outputFile` |
| extension → host  | `SESSION_RESUME` | `sessionId`                                     | `SESSION_RESUMED` + `outputFile` |
| extension → host  | `SESSION_END`    | —                                               | `SESSION_ENDED`        |
| extension → host  | `RECORD`         | arbitrary `payload` dict                        | `{ok: true, _seq}`     |

Every message has a `_seq` that the host echoes back for client-side correlation.
