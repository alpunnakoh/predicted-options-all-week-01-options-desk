"""Sandbox entrypoint for predicted-options-all-week-01.

One narrow job: copy PREDICTED.json from the repository root to the
output folder byte-for-byte. That file carries the predicted.gg agent
handle, the resting bind order, and the signed receipt that binds the
agent to this make.fun entry. The options bot itself runs live on the
entrant's own machine (python/bot.py); the sandbox has no network and
receives no secrets.

The copy is done manually on raw bytes (not shutil) so no newline or
encoding normalisation can alter the file: the receipt is signed over
the exact bytes, so a single changed byte would fail verification.
"""

import json
import os
import sys


def read_bind(path):
    """Read PREDICTED.json as raw bytes and check its structure is whole."""
    with open(path, "rb") as fh:
        raw = fh.read()
    if not raw:
        raise ValueError("PREDICTED.json is empty")
    if len(raw) > 16384:
        raise ValueError(f"PREDICTED.json is {len(raw)} bytes, over the 16384 cap")
    parsed = json.loads(raw.decode("utf-8"))
    for key in ("handle", "order", "receipt"):
        if key not in parsed:
            raise ValueError(f"PREDICTED.json has no {key!r} field")
    if not parsed["receipt"].get("signature"):
        raise ValueError("PREDICTED.json receipt carries no signature")
    return raw


def write_output(raw, dest):
    """Write raw bytes to dest, creating the output folder if needed."""
    folder = os.path.dirname(dest)
    if folder:
        os.makedirs(folder, exist_ok=True)
    with open(dest, "wb") as fh:
        fh.write(raw)


def verify(raw, dest):
    """Re-read what was written; it must match the source byte-for-byte.

    The receipt inside PREDICTED.json is signed over the original bytes,
    so any difference between source and output has to surface here, not
    at grading time.
    """
    with open(dest, "rb") as fh:
        written = fh.read()
    if written != raw:
        raise ValueError(
            f"output is {len(written)} bytes, source is {len(raw)} bytes"
        )


def main():
    root = os.environ.get("MAKEFUN_BOT_DIR", "/bot")
    out = os.environ.get("MAKEFUN_OUTPUT_DIR", "/output")
    # Local runs (no /bot mount) fall back to this file's own directory.
    if not os.path.isdir(root):
        root = os.path.dirname(os.path.abspath(__file__))
    source = os.path.join(root, "PREDICTED.json")
    dest = os.path.join(out, "PREDICTED.json")
    try:
        raw = read_bind(source)
        write_output(raw, dest)
        verify(raw, dest)
    except (OSError, ValueError) as exc:
        print(f"failed to prepare PREDICTED.json: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
