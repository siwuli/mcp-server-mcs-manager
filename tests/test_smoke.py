# -*- coding: utf-8 -*-
"""stdio 冒烟测试：tools/list + 无凭据错误路径。

运行（在 servers/mcs-manager 目录下）：
    .venv/Scripts/python tests/test_smoke.py
"""
import asyncio
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

EXPECTED = {
    "mcs_list_instances",
    "mcs_instance_status",
    "mcs_start_instance",
    "mcs_stop_instance",
    "mcs_restart_instance",
    "mcs_kill_instance",
    "mcs_exec_command",
    "mcs_wait_for_status",
    "mcs_get_config",
    "mcs_reload_config",
}


async def main() -> None:
    params = StdioServerParameters(command=sys.executable, args=["-m", "mcsm_mcp"])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            names = {t.name for t in tools.tools}
            missing = EXPECTED - names
            assert not missing, f"缺少工具: {missing}"
            print(f"[OK] tools/list: {len(names)} 个工具")
            for t in sorted(tools.tools, key=lambda x: x.name):
                schema = getattr(t, "input_schema", None) or getattr(t, "inputSchema", None) or {}
                props = list((schema or {}).get("properties", {}).keys())
                print(f"  - {t.name}  params={props}")

            # 无凭据调用读工具 → 应返回 ToolError 中文提示（isError=true）
            res = await session.call_tool("mcs_list_instances", {})
            is_err = getattr(res, "is_error", None) or getattr(res, "isError", False)
            text = res.content[0].text if res.content else ""
            print(f"[call] mcs_list_instances isError={is_err}")
            print(f"[call] 内容: {text}")
            assert is_err, f"预期未配置凭据时报错，实际: {text}"
            assert "凭据" in text, f"错误信息应提示凭据缺失: {text}"

            # 只读模式下调用写工具 → 应报“写操作未开启”
            res2 = await session.call_tool(
                "mcs_start_instance", {"instance_name": "生存服"}
            )
            is_err2 = getattr(res2, "is_error", None) or getattr(res2, "isError", False)
            text2 = res2.content[0].text if res2.content else ""
            print(f"[call] mcs_start_instance isError={is_err2}")
            print(f"[call] 内容: {text2}")
            assert is_err2, f"预期只读模式拦截写操作，实际: {text2}"
            assert "MCSM_ALLOW_WRITE" in text2, f"应提示写开关配置: {text2}"

            # 配置管理工具：读配置（脱敏）+ 热重载
            res3 = await session.call_tool("mcs_get_config", {})
            text3 = res3.content[0].text if res3.content else ""
            print(f"[call] mcs_get_config: {text3[:200]}")
            assert "allow_write" in text3 and "base_url" in text3, text3
            res4 = await session.call_tool("mcs_reload_config", {})
            text4 = res4.content[0].text if res4.content else ""
            print(f"[call] mcs_reload_config: {text4[:200]}")
            assert "配置已重新加载" in text4, text4
            assert '"allow_write"' in text4, f"重载后应返回生效配置: {text4}"

            print("[OK] 冒烟测试全部通过")


async def scenario_fake_panel() -> None:
    """写模式 + 不可达面板：连接错误应作为中文 ToolError 透传。"""
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "mcsm_mcp"],
        env={
            "MCSM_BASE_URL": "http://127.0.0.1:9",
            "MCSM_API_KEY": "test-key",
            "MCSM_ALLOW_WRITE": "1",
        },
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            res = await session.call_tool(
                "mcs_start_instance", {"instance_name": "生存服"}
            )
            text = res.content[0].text if res.content else ""
            is_err = getattr(res, "is_error", None) or getattr(res, "isError", False)
            print(f"[fake-panel] mcs_start_instance isError={is_err}")
            print(f"[fake-panel] 内容: {text}")
            assert is_err, f"预期连接失败报错，实际: {text}"
            assert "无法连接 MCS 面板" in text, f"应提示连接失败: {text}"

            # 假面板场景带 MCSM_API_KEY，读配置应脱敏显示 ***
            res_cfg = await session.call_tool("mcs_get_config", {})
            cfg_text = res_cfg.content[0].text if res_cfg.content else ""
            print(f"[fake-panel] mcs_get_config: {cfg_text[:300]}")
            assert '"api_key": "***"' in cfg_text, f"API Key 应脱敏: {cfg_text}"

            print("[OK] 假面板场景通过")


async def scenario_expose_subset() -> None:
    """MCSM_EXPOSE_TOOLS：只注册白名单内的工具。"""
    wanted = {"mcs_list_instances", "mcs_get_config"}
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "mcsm_mcp"],
        env={"MCSM_EXPOSE_TOOLS": ",".join(sorted(wanted))},
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            listed = await session.list_tools()
            names = {t.name for t in listed.tools}
            print(f"[expose] 实际注册工具: {sorted(names)}")
            assert names == wanted, f"白名单未生效: {sorted(names)}"

            res_cfg = await session.call_tool("mcs_get_config", {})
            cfg_text = res_cfg.content[0].text if res_cfg.content else ""
            assert "expose_tools" in cfg_text, f"配置应回显白名单: {cfg_text}"

            print("[OK] 白名单场景通过")


if __name__ == "__main__":
    asyncio.run(main())
    asyncio.run(scenario_fake_panel())
    asyncio.run(scenario_expose_subset())
