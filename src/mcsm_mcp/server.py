# -*- coding: utf-8 -*-
"""MCSManager MCP Server（由 AstrBot 插件 siwu-mcs-manager-1_0 转换）。

工具返回结构化 JSON（列表/状态/操作结果），由调用方 LLM 组织回复。
原插件的 QQ 群权限与后台状态轮询推送无法在 MCP 场景原样保留，替换为：
  - 读写开关 MCSM_ALLOW_WRITE（写操作默认关闭）
  - 指令白/黑名单（env 配置）
  - mcs_wait_for_status 工具（轮询等待达到目标状态，替代“后台推送通知”）
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import time
from typing import Any, Optional

from mcp.server.mcpserver import MCPServer

from .api import MCSApiError, MCSAuthError, MCSManagerAPI
from .config import Settings, ToolError

logger = logging.getLogger("mcsm_mcp")

# MCSM 实例状态 → 中文（v9 字符串 / v10 数字两种）
STATUS_TEXT = {
    "running": "运行中",
    "stop": "已停止",
    "starting": "启动中",
    "stopping": "停止中",
    "restarting": "重启中",
    "killing": "强停中",
    "unknown": "未知",
}
STATUS_NUM_TEXT = {-1: "忙碌", 0: "已停止", 1: "停止中", 2: "启动中", 3: "运行中"}

# 操作类型 → (MCSM 接口动词, 目标状态中文, 中文动词)
OPERATIONS = {
    "start": ("open", "运行中", "启动"),
    "stop": ("close", "已停止", "停止"),
    "restart": ("restart", "运行中", "重启"),
    "kill": ("kill", "已停止", "强制停止"),
}

# mcs_wait_for_status 的目标状态归一化表
WAIT_TARGETS = {
    "running": "运行中",
    "started": "运行中",
    "运行中": "运行中",
    "stop": "已停止",
    "stopped": "已停止",
    "停止": "已停止",
    "已停止": "已停止",
}

_settings: Optional[Settings] = None


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = Settings.load()
    return _settings


def _status_text(inst: Optional[dict]) -> str:
    """实例状态中文文本。v10 顶层 status 为数字（0/1/2/3），兼容字符串。"""
    inst = inst or {}
    status = inst.get("status")
    if isinstance(status, (int, float)):
        return STATUS_NUM_TEXT.get(int(status), STATUS_TEXT["unknown"])
    status = str(status or "").lower()
    if status in STATUS_TEXT:
        return STATUS_TEXT[status]
    # 兼容旧格式：status 在 info 下
    status = str((inst.get("info") or {}).get("status") or "").lower()
    return STATUS_TEXT.get(status, status)


def _instance_brief(inst: dict) -> str:
    cfg = inst.get("config") or {}
    info = inst.get("info") or {}
    nickname = cfg.get("nickname") or (inst.get("instanceUuid") or "?")[:8]
    status = _status_text(inst)
    players = f"{info.get('currentPlayers', 0)}/{info.get('maxPlayers', '?')}"
    port = (cfg.get("pingConfig") or {}).get("port") or cfg.get("port") or "-"
    return f"{nickname}｜{status}｜在线 {players}｜端口 {port}"


async def _resolve_instance(api: MCSManagerAPI, name_or_uuid: str):
    """按名称/UUID 定位实例。

    Returns:
        (instance, None) 命中唯一实例；
        (None, 提示文本) 未命中或命中多个（文本含候选列表）。
    """
    key = (name_or_uuid or "").strip()
    instances = await api.list_instances()
    if not instances:
        return None, "面板上没有任何服务器实例，请先在 MCSManager 中创建实例。"

    # 1) 精确匹配：UUID / 昵称
    for inst in instances:
        if inst.get("instanceUuid") == key:
            return inst, None
    for inst in instances:
        if (inst.get("config") or {}).get("nickname") == key:
            return inst, None

    # 2) 包含匹配
    matched = [
        inst
        for inst in instances
        if key
        and (
            key.lower()
            in str((inst.get("config") or {}).get("nickname") or "").lower()
            or key.lower() in str(inst.get("instanceUuid") or "").lower()
        )
    ]
    if len(matched) == 1:
        return matched[0], None
    if len(matched) > 1:
        lines = ["找到多个匹配的服务器实例，请提供更精确的名称："]
        for idx, inst in enumerate(matched):
            lines.append(f"[{idx + 1}] {_instance_brief(inst)}")
        return None, "\n".join(lines)
    return None, (
        f"没有找到服务器「{name_or_uuid}」。可先调用 mcs_list_instances 查看全部实例，"
        "或提供实例 UUID。"
    )


async def _close(api: MCSManagerAPI) -> None:
    try:
        await api.close()
    except Exception:
        pass


mcp = MCPServer(
    name="mcs-manager",
    instructions=(
        "MCSManager Minecraft 服务器管理 MCP Server。"
        "提供：实例列表、状态查询、启动/停止/重启/强制停止、发送控制台指令、等待状态。"
        "所有工具返回结构化 JSON。写操作受 MCSM_ALLOW_WRITE 开关控制（未开启时相关工具报错）。"
    ),
)


# --- 工具暴露白名单 -------------------------------------------------------
# MCSM_EXPOSE_TOOLS：逗号分隔的工具名。留空 = 全部注册。
# 用途：同一个镜像跑多个容器，按宿主（AstrBot / MaiBot / DSH）只暴露需要的工具，
# 缩短对端提示词里的延迟工具清单（deferred tools）。
def _expose_allowlist() -> Optional[set[str]]:
    raw = os.environ.get("MCSM_EXPOSE_TOOLS", "").strip()
    if not raw:
        return None
    return {item.strip() for item in raw.split(",") if item.strip()}


EXPOSE_TOOLS = _expose_allowlist()


def tool(name: str):
    """按 MCSM_EXPOSE_TOOLS 白名单注册工具；未设置时注册全部。"""

    def decorator(fn):
        if EXPOSE_TOOLS is None or name in EXPOSE_TOOLS:
            return mcp.tool(name=name)(fn)
        logger.info("工具 %s 不在 MCSM_EXPOSE_TOOLS 内，跳过注册", name)
        return fn

    return decorator


@tool("mcs_list_instances")
async def mcs_list_instances() -> dict[str, Any]:
    """列出 MCSManager 面板上的所有 Minecraft 服务器实例，包括名称、运行状态、在线玩家数、端口。用于回答「有哪些服务器」「服务器列表」「各服务器现在什么状态」等问题。返回结构化列表 JSON。
    """
    settings = get_settings()
    api = settings.new_api()
    try:
        instances = await api.list_instances()
    except (MCSAuthError, MCSApiError) as exc:
        raise ToolError(str(exc)) from exc
    finally:
        await _close(api)

    rows = []
    for inst in instances:
        cfg = inst.get("config") or {}
        info = inst.get("info") or {}
        rows.append(
            {
                "instance_uuid": inst.get("instanceUuid"),
                "daemon_id": inst.get("daemon_id"),
                "nickname": cfg.get("nickname") or (inst.get("instanceUuid") or "")[:8],
                "status_code": inst.get("status"),
                "status_text": _status_text(inst),
                "current_players": info.get("currentPlayers", 0),
                "max_players": info.get("maxPlayers"),
                "port": (cfg.get("pingConfig") or {}).get("port") or cfg.get("port"),
            }
        )
    running = sum(1 for r in rows if r["status_text"] == "运行中")
    return {"ok": True, "total": len(rows), "running": running, "instances": rows}


@tool("mcs_instance_status")
async def mcs_instance_status(instance_name: str) -> dict[str, Any]:
    """查询指定 Minecraft 服务器实例的运行状态与详情，包括运行状态、在线玩家数、端口、启动命令。用于回答「XX服务器状态怎么样」「XX服在线多少人」「XX服开没开」等问题。

    Args:
        instance_name: 服务器实例名称（MCSManager 中配置的昵称）或实例 UUID，如 生存服、SMP、我的世界主服
    """
    settings = get_settings()
    api = settings.new_api()
    try:
        inst, hint = await _resolve_instance(api, instance_name)
        if inst is None:
            raise ToolError(hint or "未找到服务器实例")
        detail = await api.get_instance(inst["daemon_id"], inst["instanceUuid"])
    except (MCSAuthError, MCSApiError) as exc:
        raise ToolError(str(exc)) from exc
    finally:
        await _close(api)

    cfg = inst.get("config") or {}
    info = (detail or {}).get("info") or inst.get("info") or {}
    merged = detail or inst
    return {
        "ok": True,
        "instance_uuid": inst.get("instanceUuid"),
        "daemon_id": inst.get("daemon_id"),
        "nickname": cfg.get("nickname") or inst.get("instanceUuid"),
        "status_code": merged.get("status"),
        "status_text": _status_text(merged),
        "current_players": info.get("currentPlayers", 0),
        "max_players": info.get("maxPlayers"),
        "port": (cfg.get("pingConfig") or {}).get("port")
        or info.get("port")
        or cfg.get("port"),
        "start_command": cfg.get("startCommand") or cfg.get("start_command"),
        "raw_info": info,
    }


async def _operation(instance_name: str, op: str) -> dict[str, Any]:
    """启动/停止/重启/强停公共实现。"""
    settings = get_settings()
    settings.require_write()
    verb, target_status, op_label = OPERATIONS[op]
    api = settings.new_api()
    try:
        inst, hint = await _resolve_instance(api, instance_name)
        if inst is None:
            raise ToolError(hint or "未找到服务器实例")
        nickname = (inst.get("config") or {}).get("nickname") or inst.get(
            "instanceUuid"
        )
        current = _status_text(inst)

        if op in ("start", "restart") and current in ("运行中", "启动中"):
            return {
                "ok": True,
                "submitted": False,
                "operation": op,
                "instance_uuid": inst.get("instanceUuid"),
                "nickname": nickname,
                "message": f"服务器【{nickname}】当前{current}，无需重复{op_label}。",
            }
        if op in ("stop", "kill") and current in ("已停止", "停止中"):
            return {
                "ok": True,
                "submitted": False,
                "operation": op,
                "instance_uuid": inst.get("instanceUuid"),
                "nickname": nickname,
                "message": f"服务器【{nickname}】当前{current}，无需重复{op_label}。",
            }

        await getattr(api, f"{verb}_instance")(inst["daemon_id"], inst["instanceUuid"])
    except (MCSAuthError, MCSApiError) as exc:
        raise ToolError(str(exc)) from exc
    finally:
        await _close(api)

    return {
        "ok": True,
        "submitted": True,
        "operation": op,
        "instance_uuid": inst.get("instanceUuid"),
        "nickname": nickname,
        "message": (
            f"已向服务器【{nickname}】下发{op_label}指令，操作在 MCS 后台异步执行；"
            "可调用 mcs_wait_for_status 等待达到目标状态。"
        ),
    }


@tool("mcs_start_instance")
async def mcs_start_instance(instance_name: str) -> dict[str, Any]:
    """启动指定的 Minecraft 服务器实例。启动在 MCS 后台异步执行，指令下发后立即返回；如需确认启动完成，可随后调用 mcs_wait_for_status(instance_name, "running")。用于「启动XX服务器」「把XX服开起来」等请求。

    Args:
        instance_name: 服务器实例名称（MCSManager 中配置的昵称）或实例 UUID，如 生存服、SMP、我的世界主服
    """
    return await _operation(instance_name, "start")


@tool("mcs_stop_instance")
async def mcs_stop_instance(instance_name: str) -> dict[str, Any]:
    """正常停止指定的 Minecraft 服务器实例（向服务端发送停止指令，可安全存档）。停止为后台异步执行；如需确认完成，可随后调用 mcs_wait_for_status(instance_name, "stopped")。用于「关掉XX服」「把XX服务器停下来」等请求。

    Args:
        instance_name: 服务器实例名称或实例 UUID，如 生存服、SMP
    """
    return await _operation(instance_name, "stop")


@tool("mcs_restart_instance")
async def mcs_restart_instance(instance_name: str) -> dict[str, Any]:
    """重启指定的 Minecraft 服务器实例。重启为后台异步执行；如需确认完成，可随后调用 mcs_wait_for_status(instance_name, "running")。用于「重启一下XX服」「XX服务器卡了，重启一下」等请求。

    Args:
        instance_name: 服务器实例名称或实例 UUID，如 生存服、SMP
    """
    return await _operation(instance_name, "restart")


@tool("mcs_kill_instance")
async def mcs_kill_instance(instance_name: str) -> dict[str, Any]:
    """强制停止指定的 Minecraft 服务器实例（直接杀进程，可能丢失未保存数据，仅建议在正常停止无效时使用）。用于「强制关掉XX服」「XX服卡死了，强停一下」等请求。

    Args:
        instance_name: 服务器实例名称或实例 UUID，如 生存服、SMP
    """
    return await _operation(instance_name, "kill")


@tool("mcs_exec_command")
async def mcs_exec_command(instance_name: str, command: str) -> dict[str, Any]:
    """向指定的 Minecraft 服务器实例发送控制台指令，如 say 发送公告、list 查看在线玩家、op 设置管理员、whitelist 管理白名单、give 发放物品、tp 传送、kick/ban 管理玩家、time/weather/gamemode/difficulty 等。指令在服务端控制台执行。用于「给XX服发个公告」「在XX服执行 op Steve」「把某人加进XX服白名单」「XX服有多少人在线」等请求。

    Args:
        instance_name: 服务器实例名称或实例 UUID，如 生存服、SMP
        command: 控制台指令（不含 / 前缀），如 say 大家好、list、op Steve、whitelist add Steve
    """
    settings = get_settings()
    settings.require_write()
    cmd = (command or "").strip()
    if not cmd:
        raise ToolError("请提供要发送的控制台指令，例如：say 大家好、list、op Steve。")

    denied = settings.check_command_allowed(cmd)
    if denied:
        raise ToolError(denied)
    blocked = settings.check_command_blocked(cmd)
    if blocked:
        raise ToolError(blocked)

    api = settings.new_api()
    try:
        inst, hint = await _resolve_instance(api, instance_name)
        if inst is None:
            raise ToolError(hint or "未找到服务器实例")
        nickname = (inst.get("config") or {}).get("nickname") or inst.get(
            "instanceUuid"
        )
        await api.send_command(inst["daemon_id"], inst["instanceUuid"], cmd)
    except (MCSAuthError, MCSApiError) as exc:
        raise ToolError(str(exc)) from exc
    finally:
        await _close(api)

    return {
        "ok": True,
        "submitted": True,
        "operation": "command",
        "instance_uuid": inst.get("instanceUuid"),
        "nickname": nickname,
        "command": cmd,
        "message": (
            f"已向服务器【{nickname}】发送指令：{cmd}。"
            "面板不返回服务端输出，可在 MCS 控制台查看执行结果。"
        ),
    }


@tool("mcs_wait_for_status")
async def mcs_wait_for_status(
    instance_name: str, target_status: str, timeout_seconds: int = 300
) -> dict[str, Any]:
    """等待指定服务器实例达到目标状态（每 5 秒轮询一次），用于启动/停止/重启后确认操作完成——替代原插件“后台推送通知”能力。达到目标状态返回 reached=true，超时返回 reached=false 并附当前状态。

    Args:
        instance_name: 服务器实例名称或实例 UUID，如 生存服、SMP
        target_status: 目标状态：running（运行中）或 stopped（已停止），也接受中文 运行中/已停止
        timeout_seconds: 最长等待秒数（默认 300，范围 5~1800）
    """
    settings = get_settings()
    target = WAIT_TARGETS.get((target_status or "").strip().lower())
    if not target:
        raise ToolError(
            "target_status 必须是 running（运行中）或 stopped（已停止）。"
        )
    deadline = min(max(int(timeout_seconds or 300), 5), 1800)

    api = settings.new_api()
    start = time.monotonic()
    elapsed = 0.0
    last = ""
    inst_uuid = None
    nickname = None
    last_code = None
    try:
        inst, hint = await _resolve_instance(api, instance_name)
        if inst is None:
            raise ToolError(hint or "未找到服务器实例")
        inst_uuid = inst.get("instanceUuid")
        nickname = (inst.get("config") or {}).get("nickname") or inst_uuid
        while elapsed < deadline:
            detail = await api.get_instance(inst["daemon_id"], inst_uuid)
            last_code = (detail or {}).get("status")
            last = _status_text(detail or inst)
            if last == target:
                return {
                    "ok": True,
                    "reached": True,
                    "instance_uuid": inst_uuid,
                    "nickname": nickname,
                    "status_text": last,
                    "status_code": last_code,
                    "wait_seconds": round(elapsed, 1),
                    "message": f"服务器【{nickname}】已达目标状态：{last}。",
                }
            await asyncio.sleep(5)
            elapsed = time.monotonic() - start
    except (MCSAuthError, MCSApiError) as exc:
        raise ToolError(str(exc)) from exc
    finally:
        await _close(api)

    return {
        "ok": False,
        "reached": False,
        "instance_uuid": inst_uuid,
        "nickname": nickname,
        "status_text": last or "未知",
        "status_code": last_code,
        "wait_seconds": round(time.monotonic() - start, 1),
        "message": (
            f"等待 {deadline} 秒后仍未达到「{target}」（当前：{last or '未知'}）。"
            "可能启动较慢或操作失败，可调用 mcs_instance_status 查看最新状态。"
        ),
    }


@tool("mcs_get_config")
async def mcs_get_config() -> dict[str, Any]:
    """查看当前 MCP Server 生效的配置：面板地址、读写开关、指令白/黑名单、传输方式等（API Key 与密码已脱敏为 ***）。用于确认 Server 当前配置状态，或修改 .env 后核对是否生效。

    """
    settings = get_settings()
    cfg = settings.redacted_dict()
    cfg["env_file"] = settings.env_file
    cfg["env_file_exists"] = bool(settings.env_file) and os.path.isfile(
        settings.env_file
    )
    cfg["expose_tools"] = sorted(EXPOSE_TOOLS) if EXPOSE_TOOLS else "全部"
    return {"ok": True, "config": cfg}


@tool("mcs_reload_config")
async def mcs_reload_config(env_file: str = "") -> dict[str, Any]:
    """重新加载配置（.env 文件或环境变量），不需要重启 Server 即可生效。修改 .env 后调用本工具立即热更新；也可传 env_file 切换到另一个配置文件。

    Args:
        env_file: 可选的 .env 文件路径（留空则沿用启动时使用的路径；纯环境变量模式则重读当前环境变量）
    """
    global _settings
    current = get_settings()
    path = env_file.strip() or current.env_file or None
    loaded = Settings.load(path, override=True)
    _settings = loaded
    cfg = loaded.redacted_dict()
    cfg["env_file"] = loaded.env_file
    cfg["env_file_exists"] = bool(loaded.env_file) and os.path.isfile(
        loaded.env_file
    )
    return {
        "ok": True,
        "message": f"配置已重新加载：{loaded.env_file or '（环境变量）'}",
        "config": cfg,
    }


def main(argv: Optional[list[str]] = None) -> None:
    global _settings
    parser = argparse.ArgumentParser(
        prog="mcsm-mcp",
        description="MCSManager Minecraft 服务器管理 MCP Server",
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "http", "streamable-http"],
        default=None,
        help="传输方式（默认取 MCSM_TRANSPORT 环境变量，默认 stdio）",
    )
    parser.add_argument("--host", default=None, help="http 传输监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=None, help="http 传输监听端口（默认 8000）")
    parser.add_argument("--env-file", default=None, help=".env 配置文件路径")
    args = parser.parse_args(argv)

    settings = Settings.load(args.env_file)
    _settings = settings
    transport = args.transport or settings.transport or "stdio"
    host = args.host or settings.host
    port = args.port or settings.port

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    logger.info(
        "mcsm-mcp starting: transport=%s base_url=%s allow_write=%s",
        transport,
        settings.base_url,
        settings.allow_write,
    )
    if transport in ("http", "streamable-http"):
        logger.info("监听 %s:%s", host, port)
        mcp.run(transport="streamable-http", host=host, port=port)
    else:
        mcp.run(transport="stdio")
