"""Live-race entrypoint for Zynth Momentum (predicted-stocks-week-01).

The grading sandbox runs this file with no network and no secrets. Its only
job is to hand the signed bind receipt to the grader: read PREDICTED.json
out of the bot directory and place an identical copy at
/output/PREDICTED.json, where the grader reads it. The trading bot itself
(python/main.py) runs on our own machine, not in the sandbox.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

BOT_DIR = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
OUTPUT_DIR = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
RECEIPT_NAME = "PREDICTED.json"


def main() -> int:
    receipt_path = BOT_DIR / RECEIPT_NAME
    try:
        raw = receipt_path.read_bytes()
    except OSError as exc:
        print(f"cannot read {receipt_path}: {exc}", file=sys.stderr)
        return 1
    receipt = json.loads(raw.decode("utf-8"))
    if not isinstance(receipt, dict) or not receipt:
        print(f"{receipt_path} does not look like a bind receipt", file=sys.stderr)
        return 1
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    target = OUTPUT_DIR / RECEIPT_NAME
    try:
        shutil.copyfile(receipt_path, target)
    except OSError as exc:
        print(f"cannot copy the receipt to {target}: {exc}", file=sys.stderr)
        return 1
    copied = target.read_bytes()
    if copied != raw:
        print(f"{target} does not match {receipt_path} after copy", file=sys.stderr)
        return 1
    print(f"wrote {target} ({len(raw)} bytes, verified)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
