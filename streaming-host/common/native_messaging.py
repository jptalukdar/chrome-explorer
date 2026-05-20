"""
Chrome native messaging wire format.

Each message is a 4-byte little-endian length prefix followed by UTF-8 JSON.
Reads and writes go through the underlying buffer of sys.stdin / sys.stdout so
the bytes aren't mangled by Python's text-mode handling.
"""

import json
import struct


def read_message(stream):
    """Read one Chrome native messaging message. Returns dict, or None on EOF."""
    raw_len = stream.buffer.read(4)
    if len(raw_len) < 4:
        return None
    msg_len = struct.unpack("<I", raw_len)[0]
    raw_msg = stream.buffer.read(msg_len)
    if len(raw_msg) < msg_len:
        return None
    return json.loads(raw_msg.decode("utf-8"))


def write_message(stream, obj):
    """Write one Chrome native messaging message."""
    encoded = json.dumps(obj, separators=(",", ":")).encode("utf-8")
    stream.buffer.write(struct.pack("<I", len(encoded)))
    stream.buffer.write(encoded)
    stream.buffer.flush()
