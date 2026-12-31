"""Regenerate the protobuf modules in src/hubctl/_proto from proto/*.proto.

Run with: uv run python tools/gen_proto.py
"""

from __future__ import annotations

import sys
from pathlib import Path

from grpc_tools import protoc

ROOT = Path(__file__).resolve().parent.parent
PROTO_DIR = ROOT / "proto"
OUT_DIR = ROOT / "src" / "hubctl" / "_proto"


def main() -> int:
    protos = sorted(p.name for p in PROTO_DIR.glob("*.proto"))
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    args = [
        "protoc",
        f"-I{PROTO_DIR}",
        f"--python_out={OUT_DIR}",
        f"--pyi_out={OUT_DIR}",
        *protos,
    ]
    rc = protoc.main(args)
    if rc == 0:
        # Bytes, so the file is the same on every system (write_text gives CRLF on Windows).
        (OUT_DIR / "__init__.py").write_bytes(
            b'"""Generated from the Broadband Forum USP 1.0 protobuf schemas. Do not edit."""\n'
        )
        print(f"generated {len(protos)} modules into {OUT_DIR.relative_to(ROOT)}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
