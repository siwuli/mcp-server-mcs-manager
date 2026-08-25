# -*- coding: utf-8 -*-
"""http（streamable-http）传输冒烟测试。

运行（在 servers/mcs-manager 目录下）：
    .venv/Scripts/python tests/test_http.py
"""
import asyncio
import os
import sys

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

HOST, PORT = "127.0.0.1", 8765


async def main() -> None:
    server = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "mcsm_mcp",
        "--transport",
        "http",
        "--host",
        HOST,
        "--port",
        str(PORT),
        env={**os.environ, "MCSM_ALLOW_WRITE": "0"},
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        ready = False
        for _ in range(50):
            try:
                r, w = await asyncio.open_connection(HOST, PORT)
                w.close()
                await w.wait_closed()
                ready = True
                break
            except OSError:
                await asyncio.sleep(0.2)
        assert ready, "HTTP server 未在预期端口启动"

        url = f"http://{HOST}:{PORT}/mcp"
        async with streamable_http_client(url) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = await session.list_tools()
                names = {t.name for t in tools.tools}
                assert "mcs_list_instances" in names, names
                print(f"[OK] streamable-http 握手成功，工具数: {len(names)}")

                res = await session.call_tool("mcs_list_instances", {})
                is_err = getattr(res, "is_error", None) or getattr(res, "isError", False)
                text = res.content[0].text if res.content else ""
                assert is_err and "凭据" in text, text
                print("[OK] http 下工具调用错误路径正常")
    finally:
        server.terminate()
        try:
            await asyncio.wait_for(server.wait(), timeout=5)
        except (asyncio.TimeoutError, ProcessLookupError):
            server.kill()


if __name__ == "__main__":
    asyncio.run(main())
