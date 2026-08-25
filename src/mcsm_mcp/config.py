# -*- coding: utf-8 -*-
"""MCP Server 配置（环境变量 / .env）+ 权限与指令策略。

对应原 AstrBot 插件的 _conf_schema.json；原 QQ 群权限（admin_ids/role）在 MCP 场景
由发起调用的客户端负责，此处保留更通用的写操作开关与指令白/黑名单。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import List, Optional

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None

# SDK 的 ToolError：工具内抛出会被 MCP 协议序列化为 isError 结果，中文消息直达客户端
from mcp.server.mcpserver.exceptions import ToolError  # noqa: F401
__all__ = ["ToolError"]


def load_env_file(env_file: Optional[str] = None, override: bool = False) -> None:
    if load_dotenv is None:
        return
    path = env_file or os.environ.get("MCSM_ENV_FILE") or ".env"
    if path:
        load_dotenv(path, override=override)


def _env_bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None or v.strip() == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on", "y")


def _env_csv(name: str, default: List[str]) -> List[str]:
    v = os.environ.get(name)
    if v is None or v.strip() == "":
        return list(default)
    return [x.strip() for x in v.split(",") if x.strip()]


@dataclass
class Settings:
    base_url: str = "http://127.0.0.1:23333"
    api_key: str = ""
    username: str = ""
    password: str = ""
    timeout: float = 15.0
    allow_write: bool = False
    command_whitelist: List[str] = field(default_factory=list)
    blocked_commands: List[str] = field(default_factory=lambda: ["stop", "restart"])
    operation_wait: int = 600
    transport: str = "stdio"
    host: str = "127.0.0.1"
    port: int = 8000
    server_name: str = "mcs-manager"
    env_file: Optional[str] = None

    @classmethod
    def load(
        cls, env_file: Optional[str] = None, override: bool = False
    ) -> "Settings":
        load_env_file(env_file, override=override)
        env_path = env_file or os.environ.get("MCSM_ENV_FILE") or ".env"
        settings = cls(
            base_url=(os.environ.get("MCSM_BASE_URL") or "http://127.0.0.1:23333").rstrip("/"),
            api_key=os.environ.get("MCSM_API_KEY", "").strip(),
            username=os.environ.get("MCSM_USERNAME", "").strip(),
            password=os.environ.get("MCSM_PASSWORD", ""),
            timeout=float(os.environ.get("MCSM_TIMEOUT", "15") or 15),
            allow_write=_env_bool("MCSM_ALLOW_WRITE", False),
            command_whitelist=_env_csv("MCSM_COMMAND_WHITELIST", []),
            blocked_commands=_env_csv("MCSM_BLOCKED_COMMANDS", ["stop", "restart"]),
            operation_wait=int(os.environ.get("MCSM_OPERATION_WAIT", "600") or 600),
            transport=(os.environ.get("MCSM_TRANSPORT", "stdio").strip().lower() or "stdio"),
            host=(os.environ.get("MCSM_HOST", "127.0.0.1").strip() or "127.0.0.1"),
            port=int(os.environ.get("MCSM_PORT", "8000") or 8000),
            server_name=(os.environ.get("MCSM_SERVER_NAME", "mcs-manager").strip() or "mcs-manager"),
        )
        settings.env_file = os.path.abspath(env_path) if env_path else None
        return settings

    def new_api(self):
        from .api import MCSManagerAPI

        return MCSManagerAPI(
            base_url=self.base_url,
            api_key=self.api_key,
            username=self.username,
            password=self.password,
            timeout=self.timeout,
        )

    # ------------------------------------------------------------------ 视图
    def redacted_dict(self) -> dict:
        """当前配置的公开视图，API Key / 密码脱敏（供 mcs_get_config 等工具使用）。"""
        return {
            "base_url": self.base_url,
            "api_key": "***" if self.api_key else "",
            "username": self.username,
            "password": "***" if self.password else "",
            "timeout": self.timeout,
            "allow_write": self.allow_write,
            "command_whitelist": list(self.command_whitelist),
            "blocked_commands": list(self.blocked_commands),
            "operation_wait": self.operation_wait,
            "transport": self.transport,
            "host": self.host,
            "port": self.port,
            "server_name": self.server_name,
        }

    # ------------------------------------------------------------------ 权限
    def require_write(self) -> None:
        if not self.allow_write:
            raise ToolError(
                "当前 MCP Server 未开启写操作（只读模式）。如需 启动/停止/重启/强停/发指令，"
                "请在 .env 中设置 MCSM_ALLOW_WRITE=1 后重启 Server。"
            )

    def check_command_allowed(self, command: str) -> Optional[str]:
        """按白名单校验指令；未配置白名单（空）则允许全部。返回拒绝原因或 None。"""
        whitelist = self.command_whitelist
        if not whitelist:
            return None
        cmd = (command or "").strip().lower()
        for prefix in whitelist:
            p = prefix.strip().rstrip("*").lower()
            if p and (cmd == p or cmd.startswith(p + " ")):
                return None
        return (
            f"指令「{command}」不在允许列表中。当前允许的指令前缀："
            f"{'、'.join(whitelist)}。如需放行请调整 MCSM_COMMAND_WHITELIST 配置。"
        )

    def check_command_blocked(self, command: str) -> Optional[str]:
        """按黑名单校验指令（首个单词匹配）；未配置（空）则不拦截。"""
        blocked = [b.strip().lower() for b in self.blocked_commands if b.strip()]
        if not blocked:
            return None
        head = (command or "").strip().lower().split(" ", 1)[0]
        if head in blocked:
            return (
                f"指令「{command}」属于危险指令（{head}），已被拦截。"
                "如需使用请调整 MCSM_BLOCKED_COMMANDS 配置。"
            )
        return None
