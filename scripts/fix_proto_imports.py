"""Apply the standard ``python -m grpc_tools.protoc`` fixup.

protoc generates ``import orderflow.v1.orders_pb2`` inside the *_pb2_grpc file,
which breaks whenever the package is not installed at the top level (and also
trips ruff's import sorter). Rewrite to the absolute package path.
"""

from __future__ import annotations

import pathlib
import sys

REPLACEMENTS = {
    "import orderflow.v1.orders_pb2 as orderflow_dot_v1_dot_orders__pb2": (
        "from orderflow.grpc_api import orders_pb2 as orderflow_dot_v1_dot_orders__pb2"
    ),
    "from orderflow.v1 import orders_pb2 as orderflow_dot_v1_dot_orders__pb2": (
        "from orderflow.grpc_api import orders_pb2 as orderflow_dot_v1_dot_orders__pb2"
    ),
}


def main(root: str = "src") -> int:
    target = pathlib.Path(root) / "orderflow" / "grpc_api" / "orders_pb2_grpc.py"
    if not target.exists():
        print(f"not found: {target}", file=sys.stderr)
        return 1
    text = target.read_text()
    for old, new in REPLACEMENTS.items():
        text = text.replace(old, new)
    target.write_text(text)
    print(f"rewrote imports in {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:]))
