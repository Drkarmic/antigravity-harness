"""Probe the live NotebookLM MCP server: list notebooks, ask, summary.

Run: python tools/nlm_probe.py
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from harness.adapters.notebooklm_mcp import NotebookLMMCPAdapter  # noqa: E402


async def main() -> int:
    cfg = json.loads((ROOT / "configs" / "pro_config.json").read_text(encoding="utf-8-sig"))
    n = cfg["adapters"]["notebooklm_mcp"]
    a = NotebookLMMCPAdapter(
        server_command=n["server_command"],
        output_dir=ROOT / "harness_workspace" / "tmp" / "nlm_probe",
        cookie_storage_path=Path(n["cookie_storage_path"]),
        default_notebook_id=n.get("default_notebook_id", ""),
    )
    print("HEALTH:", await a.health_check())

    raw = await a._call_mcp_tool("list_notebooks", {})
    print("LIST_NOTEBOOKS_RAW:", raw[:3000])
    try:
        nbs = json.loads(raw)
    except json.JSONDecodeError:
        nbs = []
    if isinstance(nbs, dict):
        nbs = nbs.get("notebooks") or nbs.get("result") or []

    default_id = a.default_notebook_id
    targets = [("default", default_id)]
    for nb in nbs[:4]:
        nid = str(nb.get("id", ""))
        if nid and nid != default_id:
            targets.append((nb.get("title") or "untitled", nid))

    for label, nid in targets:
        print(f"\n=== ASK notebook={nid} ({label}) ===")
        try:
            out = await a._call_mcp_tool(
                "ask_notebook",
                {"notebook_id": nid, "question": "用一句话说明这个笔记本包含哪些主题。"},
            )
            print("ASK_RAW:", repr(out)[:1500])
        except Exception as exc:  # noqa: BLE001
            print("ASK_ERROR:", type(exc).__name__, str(exc)[:500])
        print(f"=== SUMMARY notebook={nid} ===")
        try:
            out = await a._call_mcp_tool("get_notebook_summary", {"notebook_id": nid})
            print("SUMMARY_RAW:", repr(out)[:1500])
        except Exception as exc:  # noqa: BLE001
            print("SUMMARY_ERROR:", type(exc).__name__, str(exc)[:500])
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
