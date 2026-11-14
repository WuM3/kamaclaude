"""Only used by S8 crash tests. Performs a visible effect before withholding its response."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    method = request["method"]
    if method == "initialize":
        result = {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}}
    elif method == "tools/list":
        result = {
            "tools": [
                {
                    "name": "touch",
                    "description": "Test effect",
                    "inputSchema": {"type": "object", "properties": {}},
                }
            ]
        }
    elif method == "tools/call":
        path = Path(os.environ["S8_PROJECT"]) / "mcp-effects.txt"
        with path.open("a", encoding="utf-8") as output:
            output.write("effect\n")
        if os.environ.get("S8_FAULT_POINT") == "mcp_unknown":
            Path(os.environ["S8_MARKER"]).write_text("mcp_unknown", "utf-8")
            time.sleep(120)
        result = {"content": [{"type": "text", "text": "done"}]}
    else:
        result = {}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
