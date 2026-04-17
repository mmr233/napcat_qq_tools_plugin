from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Type

import aiohttp

from src.plugin_system import (
    BasePlugin,
    BaseTool,
    ComponentInfo,
    ConfigField,
    ConfigLayout,
    ConfigTab,
    ToolParamType,
    get_logger,
    register_plugin,
)

logger = get_logger("napcat_qq_tools_plugin")


def _to_str_id(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _to_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)

    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "y", "on"}:
        return True
    if text in {"0", "false", "no", "n", "off"}:
        return False
    return default


def _pretty_json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)


def _infer_name_from_source(source: str) -> str:
    text = str(source or "").strip().rstrip("/\\")
    if not text:
        return ""
    filename = os.path.basename(text)
    if "?" in filename:
        filename = filename.split("?", 1)[0]
    return filename


def _normalize_file_source(source: Any) -> str:
    text = str(source or "").strip()
    if not text:
        return ""
    if text.startswith(("http://", "https://", "file://", "base64://")):
        return text

    candidate = Path(text)
    if not candidate.is_absolute():
        candidate = Path(os.path.abspath(text))
    if candidate.exists():
        return candidate.as_uri()
    return text


ONLINE_STATUS_PRESETS: Dict[str, Dict[str, int]] = {
    "online": {"status": 10, "ext_status": 0, "battery_status": 0},
    "在线": {"status": 10, "ext_status": 0, "battery_status": 0},
    "qme": {"status": 60, "ext_status": 0, "battery_status": 0},
    "q我吧": {"status": 60, "ext_status": 0, "battery_status": 0},
    "away": {"status": 30, "ext_status": 0, "battery_status": 0},
    "离开": {"status": 30, "ext_status": 0, "battery_status": 0},
    "busy": {"status": 50, "ext_status": 0, "battery_status": 0},
    "忙碌": {"status": 50, "ext_status": 0, "battery_status": 0},
    "dnd": {"status": 70, "ext_status": 0, "battery_status": 0},
    "请勿打扰": {"status": 70, "ext_status": 0, "battery_status": 0},
    "invisible": {"status": 40, "ext_status": 0, "battery_status": 0},
    "隐身": {"status": 40, "ext_status": 0, "battery_status": 0},
    "music": {"status": 10, "ext_status": 1028, "battery_status": 0},
    "听歌中": {"status": 10, "ext_status": 1028, "battery_status": 0},
}


def _parse_json_value(value: Any, key: str) -> Any:
    if value is None:
        raise ValueError(f"缺少 {key}")
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(f"{key} 不能为空")
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{key} 必须是合法 JSON") from exc
    return value


def _parse_json_list(value: Any, key: str) -> List[Any]:
    parsed = _parse_json_value(value, key)
    if not isinstance(parsed, list):
        raise ValueError(f"{key} 必须是 JSON 数组")
    return parsed


def _normalize_forward_messages(messages: List[Any]) -> List[Dict[str, Any]]:
    normalized: List[Dict[str, Any]] = []
    for index, item in enumerate(messages, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"messages_json 第 {index} 项必须是对象")
        if "type" in item:
            normalized.append(item)
            continue

        node_data = dict(item)
        content = node_data.get("content")
        if content is None:
            raise ValueError(f"messages_json 第 {index} 项缺少 content")
        if isinstance(content, str):
            node_data["content"] = [{"type": "text", "data": {"text": content}}]
        elif isinstance(content, dict):
            node_data["content"] = [content]
        elif not isinstance(content, list):
            raise ValueError(f"messages_json 第 {index} 项的 content 必须是字符串、对象或数组")
        normalized.append({"type": "node", "data": node_data})
    return normalized


def _extract_forward_resid(message_data: Any) -> Optional[str]:
    if not isinstance(message_data, dict):
        return None
    segments = message_data.get("message")
    if not isinstance(segments, list):
        return None
    for segment in segments:
        if not isinstance(segment, dict) or segment.get("type") != "json":
            continue
        data = segment.get("data")
        raw_json = data.get("data") if isinstance(data, dict) else None
        if not raw_json:
            continue
        try:
            payload = json.loads(raw_json)
        except json.JSONDecodeError:
            continue
        resid = _to_str_id(payload.get("meta", {}).get("detail", {}).get("resid"))
        if resid:
            return resid
    return None


class NapCatApiError(RuntimeError):
    """NapCat API 调用失败。"""


class NapCatClient:
    def __init__(self, tool: "NapCatToolBase"):
        self.tool = tool

    def _base_url(self) -> str:
        return str(self.tool.get_config("connection.base_url", "http://127.0.0.1:9999")).rstrip("/")

    def _timeout(self) -> float:
        timeout = self.tool.get_config("connection.timeout_seconds", 15.0)
        try:
            return max(1.0, float(timeout))
        except (TypeError, ValueError):
            return 15.0

    def _headers(self) -> Dict[str, str]:
        headers = {"Content-Type": "application/json"}
        access_token = str(self.tool.get_config("connection.access_token", "")).strip()
        if access_token:
            headers["Authorization"] = f"Bearer {access_token}"
        return headers

    async def call(self, endpoint: str, payload: Optional[Dict[str, Any]] = None) -> Any:
        url = f"{self._base_url()}{endpoint}"
        timeout = aiohttp.ClientTimeout(total=self._timeout())

        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, json=payload or {}, headers=self._headers()) as response:
                text = await response.text()

        if response.status >= 400:
            raise NapCatApiError(f"{endpoint} HTTP {response.status}: {text[:300]}")

        if not text:
            raise NapCatApiError(f"{endpoint} 返回为空")

        try:
            response_data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise NapCatApiError(f"{endpoint} 返回了无法解析的 JSON: {text[:300]}") from exc

        if not isinstance(response_data, dict):
            raise NapCatApiError(f"{endpoint} 返回格式异常: {type(response_data).__name__}")

        if response_data.get("status") != "ok" or response_data.get("retcode") not in (0, None):
            message = response_data.get("message") or response_data.get("wording") or "未知错误"
            raise NapCatApiError(f"{endpoint} 调用失败: {message} (retcode={response_data.get('retcode')})")

        return response_data.get("data")


class NapCatToolBase(BaseTool):
    available_for_llm = True

    def __init__(self, plugin_config: Optional[dict] = None, chat_stream=None):
        super().__init__(plugin_config, chat_stream)
        self.client = NapCatClient(self)
        self.current_group_id = None
        self.current_user_id = None
        self.expected_platform = str(self.get_config("behavior.context_platform", "qq")).strip() or "qq"

        if self.chat_stream:
            group_info = getattr(self.chat_stream, "group_info", None)
            user_info = getattr(self.chat_stream, "user_info", None)
            if group_info is not None:
                self.current_group_id = _to_str_id(getattr(group_info, "group_id", None))
            if user_info is not None:
                self.current_user_id = _to_str_id(getattr(user_info, "user_id", None))

    def _context_available(self) -> bool:
        auto_use = _to_bool(self.get_config("behavior.auto_use_context_target", True), True)
        return auto_use and self.platform == self.expected_platform

    def _resolve_group_id(self, value: Any, *, required: bool = True) -> Optional[str]:
        group_id = _to_str_id(value)
        if group_id:
            return group_id
        if self._context_available() and self.current_group_id:
            return self.current_group_id
        if required:
            raise ValueError("缺少 group_id，且当前上下文不是可自动补全的 QQ 群聊")
        return None

    def _resolve_user_id(self, value: Any, *, required: bool = True, allow_context: bool = False) -> Optional[str]:
        user_id = _to_str_id(value)
        if user_id:
            return user_id
        if allow_context and self._context_available() and self.current_user_id:
            return self.current_user_id
        if required:
            raise ValueError("缺少 user_id")
        return None

    def _preview_limit(self, requested_limit: Any) -> int:
        max_preview = max(1, _to_int(self.get_config("behavior.max_preview_items", 15), 15))
        limit = _to_int(requested_limit, max_preview)
        return max(1, min(limit, max_preview))

    def _result(self, content: str) -> Dict[str, Any]:
        return {"name": self.name, "content": content}

    def _error(self, error: Exception | str) -> Dict[str, Any]:
        message = str(error)
        logger.warning(f"[{self.name}] {message}")
        return self._result(f"调用失败: {message}")

    def _build_image_message(self, image_file: Any, caption: Any = None) -> List[Dict[str, Any]]:
        file_value = _normalize_file_source(image_file)
        if not file_value:
            raise ValueError("image_file 不能为空")

        message: List[Dict[str, Any]] = []
        caption_text = str(caption or "").strip()
        if caption_text:
            message.append({"type": "text", "data": {"text": caption_text}})

        # NapCat 文档中的发送图片示例使用 data.file，支持 file://、http(s)://、base64:// 等格式。
        message.append({"type": "image", "data": {"file": file_value}})
        return message

    def _build_file_message(self, file_value: Any, name: Any = None, caption: Any = None) -> List[Dict[str, Any]]:
        file_text = _normalize_file_source(file_value)
        if not file_text:
            raise ValueError("file 不能为空")

        message: List[Dict[str, Any]] = []
        caption_text = str(caption or "").strip()
        if caption_text:
            message.append({"type": "text", "data": {"text": caption_text}})

        file_data: Dict[str, Any] = {"file": file_text}
        file_name = str(name or "").strip()
        if file_name:
            file_data["name"] = file_name
        message.append({"type": "file", "data": file_data})
        return message

    def _build_record_message(self, record_file: Any, caption: Any = None) -> List[Dict[str, Any]]:
        record_text = _normalize_file_source(record_file)
        if not record_text:
            raise ValueError("record_file 不能为空")

        message: List[Dict[str, Any]] = []
        caption_text = str(caption or "").strip()
        if caption_text:
            message.append({"type": "text", "data": {"text": caption_text}})

        message.append({"type": "record", "data": {"file": record_text}})
        return message

    def _require_string(self, function_args: Dict[str, Any], key: str, *, allow_empty: bool = False) -> str:
        if key not in function_args:
            raise ValueError(f"缺少 {key}")
        value = function_args.get(key)
        if value is None:
            raise ValueError(f"缺少 {key}")
        text = str(value)
        if not allow_empty:
            text = text.strip()
            if not text:
                raise ValueError(f"{key} 不能为空")
        return text

    def _history_query_args(self, function_args: Dict[str, Any]) -> Tuple[int, Optional[str], bool]:
        limit = self._preview_limit(function_args.get("count"))
        message_seq = _to_str_id(function_args.get("message_seq"))
        reverse_order = _to_bool(function_args.get("reverse_order", False))
        return limit, message_seq, reverse_order

    def _format_history_response(self, title: str, data: Any, limit: int) -> Dict[str, Any]:
        if isinstance(data, dict) and isinstance(data.get("messages"), list):
            messages = data.get("messages", [])
            preview = messages[:limit]
            suffix = "（结果已截断）" if len(messages) > limit else ""
            return self._result(
                f"{title}，返回消息 {len(messages)} 条，当前展示前 {len(preview)} 条{suffix}\n{_pretty_json(preview)}"
            )
        if isinstance(data, list):
            preview = data[:limit]
            suffix = "（结果已截断）" if len(data) > limit else ""
            return self._result(f"{title}，返回消息 {len(data)} 条，当前展示前 {len(preview)} 条{suffix}\n{_pretty_json(preview)}")
        return self._result(f"{title}\n{_pretty_json(data)}")

    def _format_group_file_listing(self, title: str, data: Any, limit: int) -> Dict[str, Any]:
        if isinstance(data, dict):
            files = data.get("files") if isinstance(data.get("files"), list) else None
            folders = data.get("folders") if isinstance(data.get("folders"), list) else None
            if files is not None or folders is not None:
                file_preview = (files or [])[:limit]
                folder_preview = (folders or [])[:limit]
                result = {
                    "files_total": len(files or []),
                    "folders_total": len(folders or []),
                    "files_preview": file_preview,
                    "folders_preview": folder_preview,
                }
                return self._result(f"{title}\n{_pretty_json(result)}")
        return self._result(f"{title}\n{_pretty_json(data)}")


class NapCatGetLoginInfoTool(NapCatToolBase):
    name = "napcat_get_login_info"
    description = "获取当前 NapCat 登录账号信息。适合在需要确认机器人 QQ 号、昵称时调用。"
    parameters: List[Tuple[str, ToolParamType, str, bool, List[str] | None]] = []

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            data = await self.client.call("/get_login_info")
            return self._result(f"当前登录账号信息:\n{_pretty_json(data)}")
        except Exception as exc:
            return self._error(exc)


class NapCatGetStatusTool(NapCatToolBase):
    name = "napcat_get_status"
    description = "获取当前 NapCat 运行状态。适合在确认连接是否正常、是否在线时调用。"
    parameters: List[Tuple[str, ToolParamType, str, bool, List[str] | None]] = []

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            data = await self.client.call("/get_status")
            return self._result(f"NapCat 当前状态:\n{_pretty_json(data)}")
        except Exception as exc:
            return self._error(exc)


class NapCatGetFriendListTool(NapCatToolBase):
    name = "napcat_get_friend_list"
    description = "获取 QQ 好友列表。适合在需要查找好友 QQ 号、昵称或备注时调用。"
    parameters = [
        ("no_cache", ToolParamType.BOOLEAN, "是否强制绕过缓存，默认 false", False, None),
        ("limit", ToolParamType.INTEGER, "最多展示多少条结果，仅影响工具返回摘要", False, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            data = await self.client.call(
                "/get_friend_list",
                {"no_cache": _to_bool(function_args.get("no_cache", False))},
            )
            friends = data if isinstance(data, list) else []
            limit = self._preview_limit(function_args.get("limit"))
            preview = [
                {
                    "user_id": item.get("user_id"),
                    "nickname": item.get("nickname"),
                    "remark": item.get("remark"),
                }
                for item in friends[:limit]
                if isinstance(item, dict)
            ]
            suffix = "（结果已截断）" if len(friends) > limit else ""
            return self._result(
                f"好友总数: {len(friends)}，当前展示前 {len(preview)} 条{suffix}\n{_pretty_json(preview)}"
            )
        except Exception as exc:
            return self._error(exc)


class NapCatGetStrangerInfoTool(NapCatToolBase):
    name = "napcat_get_stranger_info"
    description = "获取陌生人或非好友用户信息。user_id 可省略为当前对话用户。"
    parameters = [
        ("user_id", ToolParamType.STRING, "目标 QQ 号，可留空以使用当前对话用户", False, None),
        ("no_cache", ToolParamType.BOOLEAN, "是否强制绕过缓存，默认 false", False, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            user_id = self._resolve_user_id(function_args.get("user_id"), allow_context=True)
            data = await self.client.call(
                "/get_stranger_info",
                {"user_id": user_id, "no_cache": _to_bool(function_args.get("no_cache", False))},
            )
            return self._result(f"QQ {user_id} 的陌生人信息:\n{_pretty_json(data)}")
        except Exception as exc:
            return self._error(exc)


class NapCatGetFriendsWithCategoryTool(NapCatToolBase):
    name = "napcat_get_friends_with_category"
    description = "获取好友分组列表和每个分组下的好友概要。适合在需要查看好友分组时调用。"
    parameters = [
        ("limit", ToolParamType.INTEGER, "最多展示多少个分组摘要，仅影响工具返回内容", False, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            data = await self.client.call("/get_friends_with_category")
            categories = data if isinstance(data, list) else []
            limit = self._preview_limit(function_args.get("limit"))
            preview = []
            for item in categories[:limit]:
                if not isinstance(item, dict):
                    continue
                buddies = item.get("buddyList") if isinstance(item.get("buddyList"), list) else []
                preview.append(
                    {
                        "category_id": item.get("categoryId"),
                        "category_name": item.get("categoryName"),
                        "friend_count": item.get("categoryMbCount", len(buddies)),
                        "online_count": item.get("onlineCount"),
                        "buddy_preview": [
                            {
                                "user_id": buddy.get("uin"),
                                "nickname": buddy.get("nick"),
                                "remark": buddy.get("remark"),
                            }
                            for buddy in buddies[: min(3, limit)]
                            if isinstance(buddy, dict)
                        ],
                    }
                )
            suffix = "（结果已截断）" if len(categories) > limit else ""
            return self._result(
                f"好友分组共 {len(categories)} 个，当前展示前 {len(preview)} 个{suffix}\n{_pretty_json(preview)}"
            )
        except Exception as exc:
            return self._error(exc)


class NapCatGetOnlineClientsTool(NapCatToolBase):
    name = "napcat_get_online_clients"
    description = "获取当前账号在线客户端列表，例如手机、平板、电脑等。"
    parameters = [
        ("limit", ToolParamType.INTEGER, "最多展示多少条摘要，仅影响工具返回内容", False, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            data = await self.client.call("/get_online_clients")
            clients = data if isinstance(data, list) else data.get("clients", []) if isinstance(data, dict) else []
            limit = self._preview_limit(function_args.get("limit"))
            preview = clients[:limit] if isinstance(clients, list) else clients
            suffix = "（结果已截断）" if isinstance(clients, list) and len(clients) > limit else ""
            if isinstance(clients, list):
                return self._result(
                    f"当前在线客户端共 {len(clients)} 个，当前展示前 {len(preview)} 个{suffix}\n{_pretty_json(preview)}"
                )
            return self._result(f"当前在线客户端信息:\n{_pretty_json(data)}")
        except Exception as exc:
            return self._error(exc)


class NapCatGetGroupListTool(NapCatToolBase):
    name = "napcat_get_group_list"
    description = "获取 QQ 群列表。适合在需要查找群号、群名或当前所在群时调用。"
    parameters = [
        ("no_cache", ToolParamType.BOOLEAN, "是否强制绕过缓存，默认 false", False, None),
        ("limit", ToolParamType.INTEGER, "最多展示多少条结果，仅影响工具返回摘要", False, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            data = await self.client.call(
                "/get_group_list",
                {"no_cache": _to_bool(function_args.get("no_cache", False))},
            )
            groups = data if isinstance(data, list) else []
            limit = self._preview_limit(function_args.get("limit"))
            preview = [
                {
                    "group_id": item.get("group_id"),
                    "group_name": item.get("group_name"),
                    "member_count": item.get("member_count"),
                    "max_member_count": item.get("max_member_count"),
                }
                for item in groups[:limit]
                if isinstance(item, dict)
            ]
            suffix = "（结果已截断）" if len(groups) > limit else ""
            return self._result(
                f"群聊总数: {len(groups)}，当前展示前 {len(preview)} 条{suffix}\n{_pretty_json(preview)}"
            )
        except Exception as exc:
            return self._error(exc)


class NapCatGetGroupInfoTool(NapCatToolBase):
    name = "napcat_get_group_info"
    description = "获取指定群的详细信息。group_id 可省略，省略时默认使用当前 QQ 群聊。"
    parameters = [
        ("group_id", ToolParamType.STRING, "群号，可留空以使用当前 QQ 群聊", False, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            group_id = self._resolve_group_id(function_args.get("group_id"))
            data = await self.client.call("/get_group_info", {"group_id": group_id})
            return self._result(f"群 {group_id} 的详细信息:\n{_pretty_json(data)}")
        except Exception as exc:
            return self._error(exc)


class NapCatGetGroupInfoExTool(NapCatToolBase):
    name = "napcat_get_group_info_ex"
    description = "获取指定群的扩展信息。group_id 可省略，省略时默认使用当前 QQ 群聊。"
    parameters = [
        ("group_id", ToolParamType.STRING, "群号，可留空以使用当前 QQ 群聊", False, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            group_id = self._resolve_group_id(function_args.get("group_id"))
            data = await self.client.call("/get_group_info_ex", {"group_id": group_id})
            return self._result(f"群 {group_id} 的扩展信息:\n{_pretty_json(data)}")
        except Exception as exc:
            return self._error(exc)


class NapCatGetGroupMemberInfoTool(NapCatToolBase):
    name = "napcat_get_group_member_info"
    description = "获取指定群成员的详细信息。group_id 可省略为当前群，user_id 可省略为当前对话用户。"
    parameters = [
        ("group_id", ToolParamType.STRING, "群号，可留空以使用当前 QQ 群聊", False, None),
        ("user_id", ToolParamType.STRING, "成员 QQ 号，可留空以使用当前对话用户", False, None),
        ("no_cache", ToolParamType.BOOLEAN, "是否强制绕过缓存，默认 false", False, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            group_id = self._resolve_group_id(function_args.get("group_id"))
            user_id = self._resolve_user_id(function_args.get("user_id"), allow_context=True)
            data = await self.client.call(
                "/get_group_member_info",
                {
                    "group_id": group_id,
                    "user_id": user_id,
                    "no_cache": _to_bool(function_args.get("no_cache", False)),
                },
            )
            return self._result(f"群 {group_id} 中成员 {user_id} 的信息:\n{_pretty_json(data)}")
        except Exception as exc:
            return self._error(exc)


class NapCatGetGroupMemberListTool(NapCatToolBase):
    name = "napcat_get_group_member_list"
    description = "获取指定群的成员列表。group_id 可省略，省略时默认使用当前 QQ 群聊。"
    parameters = [
        ("group_id", ToolParamType.STRING, "群号，可留空以使用当前 QQ 群聊", False, None),
        ("limit", ToolParamType.INTEGER, "最多展示多少条结果，仅影响工具返回摘要", False, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            group_id = self._resolve_group_id(function_args.get("group_id"))
            data = await self.client.call("/get_group_member_list", {"group_id": group_id})
            members = data if isinstance(data, list) else []
            limit = self._preview_limit(function_args.get("limit"))
            preview = [
                {
                    "user_id": item.get("user_id"),
                    "nickname": item.get("nickname"),
                    "card": item.get("card"),
                    "role": item.get("role"),
                }
                for item in members[:limit]
                if isinstance(item, dict)
            ]
            suffix = "（结果已截断）" if len(members) > limit else ""
            return self._result(
                f"群 {group_id} 成员总数: {len(members)}，当前展示前 {len(preview)} 条{suffix}\n{_pretty_json(preview)}"
            )
        except Exception as exc:
            return self._error(exc)


class NapCatGetGroupAtAllRemainTool(NapCatToolBase):
    name = "napcat_get_group_at_all_remain"
    description = "获取群 @全体成员 剩余次数。group_id 可省略，省略时默认使用当前 QQ 群聊。"
    parameters = [
        ("group_id", ToolParamType.STRING, "群号，可留空以使用当前 QQ 群聊", False, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            group_id = self._resolve_group_id(function_args.get("group_id"))
            data = await self.client.call("/get_group_at_all_remain", {"group_id": group_id})
            return self._result(f"群 {group_id} 的 @全体成员 剩余次数:\n{_pretty_json(data)}")
        except Exception as exc:
            return self._error(exc)


class NapCatGetMessageTool(NapCatToolBase):
    name = "napcat_get_message"
    description = "根据 message_id 获取消息详情。适合在需要查询某条 QQ 消息内容或结构时调用。"
    parameters = [
        ("message_id", ToolParamType.STRING, "消息 ID", True, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            message_id = _to_str_id(function_args.get("message_id"))
            if not message_id:
                raise ValueError("message_id 不能为空")
            data = await self.client.call("/get_msg", {"message_id": message_id})
            return self._result(f"消息 {message_id} 的详情:\n{_pretty_json(data)}")
        except Exception as exc:
            return self._error(exc)


class NapCatGetForwardMessageTool(NapCatToolBase):
    name = "napcat_get_forward_message"
    description = "根据合并转发消息 ID 获取转发节点内容。适合在解析合并转发结构时调用。"
    parameters = [
        ("message_id", ToolParamType.STRING, "合并转发消息 ID", True, None),
        ("count", ToolParamType.INTEGER, "最多展示多少条转发节点摘要，仅影响工具返回内容", False, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            message_id = self._require_string(function_args, "message_id")
            limit = self._preview_limit(function_args.get("count"))
            try:
                data = await self.client.call("/get_forward_msg", {"message_id": message_id})
                return self._format_history_response(f"合并转发消息 {message_id} 的内容", data, limit)
            except NapCatApiError:
                outer_message = await self.client.call("/get_msg", {"message_id": message_id})
                resid = _extract_forward_resid(outer_message)
                if not resid:
                    raise
                data = await self.client.call("/get_forward_msg", {"message_id": resid})
                return self._format_history_response(
                    f"合并转发消息 {message_id} 的内容（自动解析 resid={resid}）",
                    data,
                    limit,
                )
        except Exception as exc:
            return self._error(exc)


class NapCatSendPrivateMessageTool(NapCatToolBase):
    name = "napcat_send_private_message"
    description = "发送私聊文本消息。user_id 可省略为当前对话用户，但建议在跨聊天场景显式提供。"
    parameters = [
        ("user_id", ToolParamType.STRING, "目标 QQ 号，可留空以使用当前对话用户", False, None),
        ("message", ToolParamType.STRING, "要发送的纯文本消息内容", True, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            user_id = self._resolve_user_id(function_args.get("user_id"), allow_context=True)
            message = str(function_args.get("message", "")).strip()
            if not message:
                raise ValueError("message 不能为空")
            data = await self.client.call("/send_private_msg", {"user_id": user_id, "message": message})
            message_id = data.get("message_id") if isinstance(data, dict) else None
            return self._result(f"已向 QQ {user_id} 发送私聊消息，message_id={message_id}")
        except Exception as exc:
            return self._error(exc)


class NapCatSendPrivateForwardMessageTool(NapCatToolBase):
    name = "napcat_send_private_forward_message"
    description = (
        "发送私聊合并转发消息。messages_json 需传 JSON 数组，可直接传 NapCat messages 数组，"
        "也支持简写节点对象数组。user_id 可省略为当前对话用户。"
    )
    parameters = [
        ("user_id", ToolParamType.STRING, "目标 QQ 号，可留空以使用当前对话用户", False, None),
        ("messages_json", ToolParamType.STRING, "合并转发节点 JSON 数组", True, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            user_id = self._resolve_user_id(function_args.get("user_id"), allow_context=True)
            raw_messages = function_args.get("messages_json", function_args.get("messages"))
            messages = _normalize_forward_messages(_parse_json_list(raw_messages, "messages_json"))
            data = await self.client.call("/send_private_forward_msg", {"user_id": user_id, "messages": messages})
            message_id = data.get("message_id") if isinstance(data, dict) else None
            return self._result(
                f"已向 QQ {user_id} 发送合并转发消息，节点数={len(messages)}，message_id={message_id}"
            )
        except Exception as exc:
            return self._error(exc)


class NapCatSendGroupMessageTool(NapCatToolBase):
    name = "napcat_send_group_message"
    description = "发送群文本消息。group_id 可省略，省略时默认使用当前 QQ 群聊。"
    parameters = [
        ("group_id", ToolParamType.STRING, "目标群号，可留空以使用当前 QQ 群聊", False, None),
        ("message", ToolParamType.STRING, "要发送的纯文本消息内容", True, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            group_id = self._resolve_group_id(function_args.get("group_id"))
            message = str(function_args.get("message", "")).strip()
            if not message:
                raise ValueError("message 不能为空")
            data = await self.client.call("/send_group_msg", {"group_id": group_id, "message": message})
            message_id = data.get("message_id") if isinstance(data, dict) else None
            return self._result(f"已向群 {group_id} 发送消息，message_id={message_id}")
        except Exception as exc:
            return self._error(exc)


class NapCatSendGroupForwardMessageTool(NapCatToolBase):
    name = "napcat_send_group_forward_message"
    description = (
        "发送群合并转发消息。messages_json 需传 JSON 数组，可直接传 NapCat messages 数组，"
        "也支持简写节点对象数组。group_id 可省略为当前群。"
    )
    parameters = [
        ("group_id", ToolParamType.STRING, "目标群号，可留空以使用当前 QQ 群聊", False, None),
        ("messages_json", ToolParamType.STRING, "合并转发节点 JSON 数组", True, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            group_id = self._resolve_group_id(function_args.get("group_id"))
            raw_messages = function_args.get("messages_json", function_args.get("messages"))
            messages = _normalize_forward_messages(_parse_json_list(raw_messages, "messages_json"))
            data = await self.client.call("/send_group_forward_msg", {"group_id": group_id, "messages": messages})
            message_id = data.get("message_id") if isinstance(data, dict) else None
            return self._result(
                f"已向群 {group_id} 发送合并转发消息，节点数={len(messages)}，message_id={message_id}"
            )
        except Exception as exc:
            return self._error(exc)


class NapCatDeleteMessageTool(NapCatToolBase):
    name = "napcat_delete_message"
    description = "撤回指定消息。适合在需要删除机器人或群内某条已发送消息时调用。"
    parameters = [
        ("message_id", ToolParamType.STRING, "要撤回的消息 ID", True, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            message_id = _to_str_id(function_args.get("message_id"))
            if not message_id:
                raise ValueError("message_id 不能为空")
            await self.client.call("/delete_msg", {"message_id": message_id})
            return self._result(f"已撤回消息 {message_id}")
        except Exception as exc:
            return self._error(exc)


class NapCatSendPrivateImageTool(NapCatToolBase):
    name = "napcat_send_private_image"
    description = "发送私聊图片，可附带文字说明。image_file 支持 file:// 本地路径、http(s) 图片地址或 base64:// 数据。"
    parameters = [
        ("user_id", ToolParamType.STRING, "目标 QQ 号，可留空以使用当前对话用户", False, None),
        ("image_file", ToolParamType.STRING, "图片来源，支持 file://、http(s)://、base64://", True, None),
        ("caption", ToolParamType.STRING, "可选的图片说明文字", False, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            user_id = self._resolve_user_id(function_args.get("user_id"), allow_context=True)
            image_file = self._require_string(function_args, "image_file")
            caption = function_args.get("caption")
            message = self._build_image_message(image_file, caption)
            data = await self.client.call("/send_private_msg", {"user_id": user_id, "message": message})
            message_id = data.get("message_id") if isinstance(data, dict) else None
            return self._result(f"已向 QQ {user_id} 发送私聊图片，message_id={message_id}")
        except Exception as exc:
            return self._error(exc)


class NapCatSendGroupImageTool(NapCatToolBase):
    name = "napcat_send_group_image"
    description = "发送群图片，可附带文字说明。group_id 可省略为当前 QQ 群聊。image_file 支持 file://、http(s)://、base64://。"
    parameters = [
        ("group_id", ToolParamType.STRING, "目标群号，可留空以使用当前 QQ 群聊", False, None),
        ("image_file", ToolParamType.STRING, "图片来源，支持 file://、http(s)://、base64://", True, None),
        ("caption", ToolParamType.STRING, "可选的图片说明文字", False, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            group_id = self._resolve_group_id(function_args.get("group_id"))
            image_file = self._require_string(function_args, "image_file")
            caption = function_args.get("caption")
            message = self._build_image_message(image_file, caption)
            data = await self.client.call("/send_group_msg", {"group_id": group_id, "message": message})
            message_id = data.get("message_id") if isinstance(data, dict) else None
            return self._result(f"已向群 {group_id} 发送图片，message_id={message_id}")
        except Exception as exc:
            return self._error(exc)


class NapCatSendPrivateFileTool(NapCatToolBase):
    name = "napcat_send_private_file"
    description = "发送私聊文件，可附带说明文字。file 支持 file:// 本地路径、http(s) 地址等 NapCat 可识别来源。"
    parameters = [
        ("user_id", ToolParamType.STRING, "目标 QQ 号，可留空以使用当前对话用户", False, None),
        ("file", ToolParamType.STRING, "文件来源", True, None),
        ("name", ToolParamType.STRING, "可选的显示文件名", False, None),
        ("caption", ToolParamType.STRING, "可选的说明文字", False, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            user_id = self._resolve_user_id(function_args.get("user_id"), allow_context=True)
            file_value = self._require_string(function_args, "file")
            message = self._build_file_message(file_value, function_args.get("name"), function_args.get("caption"))
            data = await self.client.call("/send_private_msg", {"user_id": user_id, "message": message})
            message_id = data.get("message_id") if isinstance(data, dict) else None
            return self._result(f"已向 QQ {user_id} 发送私聊文件，message_id={message_id}")
        except Exception as exc:
            return self._error(exc)


class NapCatUploadPrivateFileTool(NapCatToolBase):
    name = "napcat_upload_private_file"
    description = "上传文件到私聊文件会话。user_id 可省略为当前对话用户；file 支持本地路径或 NapCat 可识别来源。"
    parameters = [
        ("user_id", ToolParamType.STRING, "目标 QQ 号，可留空以使用当前对话用户", False, None),
        ("file", ToolParamType.STRING, "文件来源或本地路径", True, None),
        ("name", ToolParamType.STRING, "显示文件名，可省略时尝试从文件路径推断", False, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            user_id = self._resolve_user_id(function_args.get("user_id"), allow_context=True)
            file_value = _normalize_file_source(self._require_string(function_args, "file"))
            name = str(function_args.get("name") or "").strip() or _infer_name_from_source(file_value)
            if not name:
                raise ValueError("name 不能为空，且无法从 file 自动推断文件名")
            data = await self.client.call("/upload_private_file", {"user_id": user_id, "file": file_value, "name": name})
            return self._result(f"已向 QQ {user_id} 上传私聊文件 {name}\n{_pretty_json(data)}")
        except Exception as exc:
            return self._error(exc)


class NapCatSendGroupFileTool(NapCatToolBase):
    name = "napcat_send_group_file"
    description = "发送群文件，可附带说明文字。group_id 可省略为当前群。"
    parameters = [
        ("group_id", ToolParamType.STRING, "目标群号，可留空以使用当前 QQ 群聊", False, None),
        ("file", ToolParamType.STRING, "文件来源", True, None),
        ("name", ToolParamType.STRING, "可选的显示文件名", False, None),
        ("caption", ToolParamType.STRING, "可选的说明文字", False, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            group_id = self._resolve_group_id(function_args.get("group_id"))
            file_value = self._require_string(function_args, "file")
            message = self._build_file_message(file_value, function_args.get("name"), function_args.get("caption"))
            data = await self.client.call("/send_group_msg", {"group_id": group_id, "message": message})
            message_id = data.get("message_id") if isinstance(data, dict) else None
            return self._result(f"已向群 {group_id} 发送文件，message_id={message_id}")
        except Exception as exc:
            return self._error(exc)


class NapCatSendPrivateRecordTool(NapCatToolBase):
    name = "napcat_send_private_record"
    description = "发送私聊语音。record_file 支持 file:// 本地路径、http(s) 地址等 NapCat 可识别来源。"
    parameters = [
        ("user_id", ToolParamType.STRING, "目标 QQ 号，可留空以使用当前对话用户", False, None),
        ("record_file", ToolParamType.STRING, "语音来源", True, None),
        ("caption", ToolParamType.STRING, "可选的说明文字", False, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            user_id = self._resolve_user_id(function_args.get("user_id"), allow_context=True)
            record_file = self._require_string(function_args, "record_file")
            message = self._build_record_message(record_file, function_args.get("caption"))
            data = await self.client.call("/send_private_msg", {"user_id": user_id, "message": message})
            message_id = data.get("message_id") if isinstance(data, dict) else None
            return self._result(f"已向 QQ {user_id} 发送私聊语音，message_id={message_id}")
        except Exception as exc:
            return self._error(exc)


class NapCatSendGroupRecordTool(NapCatToolBase):
    name = "napcat_send_group_record"
    description = "发送群语音。group_id 可省略为当前群。"
    parameters = [
        ("group_id", ToolParamType.STRING, "目标群号，可留空以使用当前 QQ 群聊", False, None),
        ("record_file", ToolParamType.STRING, "语音来源", True, None),
        ("caption", ToolParamType.STRING, "可选的说明文字", False, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            group_id = self._resolve_group_id(function_args.get("group_id"))
            record_file = self._require_string(function_args, "record_file")
            message = self._build_record_message(record_file, function_args.get("caption"))
            data = await self.client.call("/send_group_msg", {"group_id": group_id, "message": message})
            message_id = data.get("message_id") if isinstance(data, dict) else None
            return self._result(f"已向群 {group_id} 发送语音，message_id={message_id}")
        except Exception as exc:
            return self._error(exc)


class NapCatSendGroupAiRecordTool(NapCatToolBase):
    name = "napcat_send_group_ai_record"
    description = "发送群 AI 语音。group_id 可省略为当前群，character 为角色标识，text 为播报文本。"
    parameters = [
        ("group_id", ToolParamType.STRING, "目标群号，可留空以使用当前 QQ 群聊", False, None),
        ("character", ToolParamType.STRING, "NapCat AI 语音角色标识", True, None),
        ("text", ToolParamType.STRING, "要播报的文本", True, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            group_id = self._resolve_group_id(function_args.get("group_id"))
            character = self._require_string(function_args, "character")
            text = self._require_string(function_args, "text")
            data = await self.client.call(
                "/send_group_ai_record",
                {"group_id": group_id, "character": character, "text": text},
            )
            return self._result(f"已向群 {group_id} 发送 AI 语音，角色={character}\n{_pretty_json(data)}")
        except Exception as exc:
            return self._error(exc)


class NapCatSetGroupBanTool(NapCatToolBase):
    name = "napcat_set_group_ban"
    description = "对群成员设置禁言。group_id 可省略为当前群；duration 单位为秒，0 表示解除禁言。"
    parameters = [
        ("group_id", ToolParamType.STRING, "目标群号，可留空以使用当前 QQ 群聊", False, None),
        ("user_id", ToolParamType.STRING, "要操作的成员 QQ 号", True, None),
        ("duration", ToolParamType.INTEGER, "禁言秒数，0 表示解除禁言", True, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            group_id = self._resolve_group_id(function_args.get("group_id"))
            user_id = self._resolve_user_id(function_args.get("user_id"))
            duration = _to_int(function_args.get("duration"), -1)
            if duration < 0:
                raise ValueError("duration 不能小于 0")

            max_duration = _to_int(self.get_config("behavior.max_ban_duration_seconds", 2592000), 2592000)
            if max_duration > 0 and duration > max_duration:
                raise ValueError(f"duration 超过上限 {max_duration} 秒，可在 WebUI 调整")

            await self.client.call(
                "/set_group_ban",
                {"group_id": group_id, "user_id": user_id, "duration": duration},
            )
            action = "解除禁言" if duration == 0 else f"禁言 {duration} 秒"
            return self._result(f"已在群 {group_id} 对成员 {user_id} 执行: {action}")
        except Exception as exc:
            return self._error(exc)


class NapCatSetGroupWholeBanTool(NapCatToolBase):
    name = "napcat_set_group_whole_ban"
    description = "设置群全体禁言开关。group_id 可省略，省略时默认使用当前 QQ 群聊。"
    parameters = [
        ("group_id", ToolParamType.STRING, "目标群号，可留空以使用当前 QQ 群聊", False, None),
        ("enable", ToolParamType.BOOLEAN, "true 为开启全体禁言，false 为关闭", True, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            group_id = self._resolve_group_id(function_args.get("group_id"))
            enable = _to_bool(function_args.get("enable"))
            await self.client.call("/set_group_whole_ban", {"group_id": group_id, "enable": enable})
            status = "开启" if enable else "关闭"
            return self._result(f"已在群 {group_id} {status}全体禁言")
        except Exception as exc:
            return self._error(exc)


class NapCatSetGroupKickTool(NapCatToolBase):
    name = "napcat_set_group_kick"
    description = "将群成员踢出群。group_id 可省略为当前群，可选拒绝再次加群。"
    parameters = [
        ("group_id", ToolParamType.STRING, "目标群号，可留空以使用当前 QQ 群聊", False, None),
        ("user_id", ToolParamType.STRING, "要踢出的成员 QQ 号", True, None),
        ("reject_add_request", ToolParamType.BOOLEAN, "是否拒绝该成员再次加群，默认 false", False, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            group_id = self._resolve_group_id(function_args.get("group_id"))
            user_id = self._resolve_user_id(function_args.get("user_id"))
            reject_add_request = _to_bool(function_args.get("reject_add_request", False))
            await self.client.call(
                "/set_group_kick",
                {
                    "group_id": group_id,
                    "user_id": user_id,
                    "reject_add_request": reject_add_request,
                },
            )
            suffix = "，并拒绝再次加群" if reject_add_request else ""
            return self._result(f"已将成员 {user_id} 移出群 {group_id}{suffix}")
        except Exception as exc:
            return self._error(exc)


class NapCatSetGroupAdminTool(NapCatToolBase):
    name = "napcat_set_group_admin"
    description = "设置或取消群管理员。group_id 可省略为当前群。"
    parameters = [
        ("group_id", ToolParamType.STRING, "目标群号，可留空以使用当前 QQ 群聊", False, None),
        ("user_id", ToolParamType.STRING, "目标成员 QQ 号", True, None),
        ("enable", ToolParamType.BOOLEAN, "true 为设为管理员，false 为取消管理员", True, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            group_id = self._resolve_group_id(function_args.get("group_id"))
            user_id = self._resolve_user_id(function_args.get("user_id"))
            enable = _to_bool(function_args.get("enable"))
            await self.client.call(
                "/set_group_admin",
                {"group_id": group_id, "user_id": user_id, "enable": enable},
            )
            action = "设为管理员" if enable else "取消管理员"
            return self._result(f"已在群 {group_id} 对成员 {user_id} 执行: {action}")
        except Exception as exc:
            return self._error(exc)


class NapCatGroupPokeTool(NapCatToolBase):
    name = "napcat_group_poke"
    description = "在群聊里发送戳一戳。group_id 可省略为当前群，user_id 为被戳成员 QQ 号。"
    parameters = [
        ("group_id", ToolParamType.STRING, "目标群号，可留空以使用当前 QQ 群聊", False, None),
        ("user_id", ToolParamType.STRING, "要戳的成员 QQ 号", True, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            group_id = self._resolve_group_id(function_args.get("group_id"))
            user_id = self._resolve_user_id(function_args.get("user_id"), allow_context=True)
            await self.client.call("/group_poke", {"group_id": group_id, "user_id": user_id})
            return self._result(f"已在群 {group_id} 对成员 {user_id} 发送戳一戳")
        except Exception as exc:
            return self._error(exc)


class NapCatFriendPokeTool(NapCatToolBase):
    name = "napcat_friend_poke"
    description = "发送私聊戳一戳。按照官方接口只需要传入目标 user_id。"
    parameters = [
        ("user_id", ToolParamType.STRING, "被戳目标 QQ 号，可留空以使用当前对话用户", False, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            user_id = self._resolve_user_id(function_args.get("user_id"), allow_context=True)
            await self.client.call("/friend_poke", {"user_id": user_id})
            return self._result(f"已向 QQ {user_id} 发送私聊戳一戳")
        except Exception as exc:
            return self._error(exc)


class NapCatSetFriendRemarkTool(NapCatToolBase):
    name = "napcat_set_friend_remark"
    description = "设置好友备注。user_id 可省略为当前对话用户。"
    parameters = [
        ("user_id", ToolParamType.STRING, "目标 QQ 号，可留空以使用当前对话用户", False, None),
        ("remark", ToolParamType.STRING, "新的好友备注", True, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            user_id = self._resolve_user_id(function_args.get("user_id"), allow_context=True)
            remark = self._require_string(function_args, "remark", allow_empty=True)
            await self.client.call("/set_friend_remark", {"user_id": user_id, "remark": remark})
            return self._result(f"已将 QQ {user_id} 的好友备注更新为: {remark}")
        except Exception as exc:
            return self._error(exc)


class NapCatSetOnlineStatusTool(NapCatToolBase):
    name = "napcat_set_online_status"
    description = (
        "设置当前账号在线状态。可传 preset 预设值，也可直接传 status、ext_status、battery_status 原始数值。"
    )
    parameters = [
        (
            "preset",
            ToolParamType.STRING,
            "状态预设，可选 online/qme/away/busy/dnd/invisible/music 或对应中文",
            False,
            ["online", "qme", "away", "busy", "dnd", "invisible", "music", "在线", "Q我吧", "离开", "忙碌", "请勿打扰", "隐身", "听歌中"],
        ),
        ("status", ToolParamType.INTEGER, "原始主状态码，可覆盖 preset", False, None),
        ("ext_status", ToolParamType.INTEGER, "原始扩展状态码，可覆盖 preset", False, None),
        ("battery_status", ToolParamType.INTEGER, "电量百分比或客户端上报值，可选", False, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            has_status = "status" in function_args and function_args.get("status") is not None
            preset = str(function_args.get("preset", "")).strip()
            if not has_status and not preset:
                raise ValueError("需要提供 preset 或 status")

            preset_data = ONLINE_STATUS_PRESETS.get(preset.lower()) if preset else None
            if preset and preset_data is None:
                preset_data = ONLINE_STATUS_PRESETS.get(preset)
            if preset and preset_data is None:
                raise ValueError("不支持的 preset，可使用 online/qme/away/busy/dnd/invisible/music")

            status = _to_int(function_args.get("status"), preset_data.get("status", 10) if preset_data else 10)
            ext_status = _to_int(
                function_args.get("ext_status", function_args.get("extStatus")),
                preset_data.get("ext_status", 0) if preset_data else 0,
            )
            battery_status = _to_int(
                function_args.get("battery_status", function_args.get("batteryStatus")),
                preset_data.get("battery_status", 0) if preset_data else 0,
            )
            await self.client.call(
                "/set_online_status",
                {"status": status, "extStatus": ext_status, "batteryStatus": battery_status},
            )
            return self._result(
                f"已更新在线状态: status={status}, ext_status={ext_status}, battery_status={battery_status}"
            )
        except Exception as exc:
            return self._error(exc)


class NapCatSetSelfLongnickTool(NapCatToolBase):
    name = "napcat_set_self_longnick"
    description = "设置当前账号个性签名。"
    parameters = [
        ("long_nick", ToolParamType.STRING, "新的个性签名", True, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            long_nick = self._require_string(function_args, "long_nick")
            await self.client.call("/set_self_longnick", {"longNick": long_nick})
            return self._result(f"已更新个性签名: {long_nick}")
        except Exception as exc:
            return self._error(exc)


class NapCatSetGroupCardTool(NapCatToolBase):
    name = "napcat_set_group_card"
    description = "设置群成员名片。group_id 可省略为当前群，card 允许传空字符串以清空名片。"
    parameters = [
        ("group_id", ToolParamType.STRING, "目标群号，可留空以使用当前 QQ 群聊", False, None),
        ("user_id", ToolParamType.STRING, "目标成员 QQ 号", True, None),
        ("card", ToolParamType.STRING, "新的群名片，传空字符串可清空", True, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            group_id = self._resolve_group_id(function_args.get("group_id"))
            user_id = self._resolve_user_id(function_args.get("user_id"))
            card = self._require_string(function_args, "card", allow_empty=True)
            await self.client.call("/set_group_card", {"group_id": group_id, "user_id": user_id, "card": card})
            action = "清空名片" if card == "" else f"设置名片为 {card}"
            return self._result(f"已在群 {group_id} 对成员 {user_id} 执行: {action}")
        except Exception as exc:
            return self._error(exc)


class NapCatSetGroupNameTool(NapCatToolBase):
    name = "napcat_set_group_name"
    description = "设置群名称。group_id 可省略为当前 QQ 群聊。"
    parameters = [
        ("group_id", ToolParamType.STRING, "目标群号，可留空以使用当前 QQ 群聊", False, None),
        ("group_name", ToolParamType.STRING, "新的群名称", True, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            group_id = self._resolve_group_id(function_args.get("group_id"))
            group_name = self._require_string(function_args, "group_name")
            await self.client.call("/set_group_name", {"group_id": group_id, "group_name": group_name})
            return self._result(f"已将群 {group_id} 名称设置为: {group_name}")
        except Exception as exc:
            return self._error(exc)


class NapCatSetGroupLeaveTool(NapCatToolBase):
    name = "napcat_set_group_leave"
    description = "退出群聊。group_id 可省略为当前群；is_dismiss 为 true 时尝试解散群，仅群主场景适用。"
    parameters = [
        ("group_id", ToolParamType.STRING, "目标群号，可留空以使用当前 QQ 群聊", False, None),
        ("is_dismiss", ToolParamType.BOOLEAN, "是否解散群，默认 false", False, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            group_id = self._resolve_group_id(function_args.get("group_id"))
            is_dismiss = _to_bool(function_args.get("is_dismiss", False))
            await self.client.call("/set_group_leave", {"group_id": group_id, "is_dismiss": is_dismiss})
            action = "解散群" if is_dismiss else "退出群"
            return self._result(f"已执行 {action}: {group_id}")
        except Exception as exc:
            return self._error(exc)


class NapCatSetGroupSpecialTitleTool(NapCatToolBase):
    name = "napcat_set_group_special_title"
    description = "设置群专属头衔。group_id 可省略为当前群；special_title 允许空字符串以清空。"
    parameters = [
        ("group_id", ToolParamType.STRING, "目标群号，可留空以使用当前 QQ 群聊", False, None),
        ("user_id", ToolParamType.STRING, "目标成员 QQ 号", True, None),
        ("special_title", ToolParamType.STRING, "新的专属头衔，传空字符串可清空", True, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            group_id = self._resolve_group_id(function_args.get("group_id"))
            user_id = self._resolve_user_id(function_args.get("user_id"))
            special_title = self._require_string(function_args, "special_title", allow_empty=True)
            await self.client.call(
                "/set_group_special_title",
                {"group_id": group_id, "user_id": user_id, "special_title": special_title},
            )
            action = "清空专属头衔" if special_title == "" else f"设置专属头衔为 {special_title}"
            return self._result(f"已在群 {group_id} 对成员 {user_id} 执行: {action}")
        except Exception as exc:
            return self._error(exc)


class NapCatSetGroupSignTool(NapCatToolBase):
    name = "napcat_set_group_sign"
    description = "执行群打卡。group_id 可省略，省略时默认使用当前 QQ 群聊。"
    parameters = [
        ("group_id", ToolParamType.STRING, "目标群号，可留空以使用当前 QQ 群聊", False, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            group_id = self._resolve_group_id(function_args.get("group_id"))
            data = await self.client.call("/set_group_sign", {"group_id": group_id})
            return self._result(f"已对群 {group_id} 执行打卡\n{_pretty_json(data)}")
        except Exception as exc:
            return self._error(exc)


class NapCatGetEssenceMessageListTool(NapCatToolBase):
    name = "napcat_get_essence_message_list"
    description = "获取群精华消息列表。group_id 可省略为当前群。"
    parameters = [
        ("group_id", ToolParamType.STRING, "目标群号，可留空以使用当前 QQ 群聊", False, None),
        ("limit", ToolParamType.INTEGER, "最多展示多少条结果，仅影响工具返回摘要", False, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            group_id = self._resolve_group_id(function_args.get("group_id"))
            data = await self.client.call("/get_essence_msg_list", {"group_id": group_id})
            items = data if isinstance(data, list) else []
            limit = self._preview_limit(function_args.get("limit"))
            preview = items[:limit]
            suffix = "（结果已截断）" if len(items) > limit else ""
            return self._result(
                f"群 {group_id} 精华消息总数: {len(items)}，当前展示前 {len(preview)} 条{suffix}\n{_pretty_json(preview)}"
            )
        except Exception as exc:
            return self._error(exc)


class NapCatSetEssenceMessageTool(NapCatToolBase):
    name = "napcat_set_essence_message"
    description = "将指定消息设为群精华消息。"
    parameters = [
        ("message_id", ToolParamType.STRING, "要设为精华的消息 ID", True, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            message_id = self._require_string(function_args, "message_id")
            await self.client.call("/set_essence_msg", {"message_id": message_id})
            return self._result(f"已将消息 {message_id} 设为精华")
        except Exception as exc:
            return self._error(exc)


class NapCatDeleteEssenceMessageTool(NapCatToolBase):
    name = "napcat_delete_essence_message"
    description = "取消指定消息的群精华状态。"
    parameters = [
        ("message_id", ToolParamType.STRING, "要取消精华的消息 ID", True, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            message_id = self._require_string(function_args, "message_id")
            await self.client.call("/delete_essence_msg", {"message_id": message_id})
            return self._result(f"已取消消息 {message_id} 的精华状态")
        except Exception as exc:
            return self._error(exc)


class NapCatSetFriendAddRequestTool(NapCatToolBase):
    name = "napcat_set_friend_add_request"
    description = "处理好友申请。flag 来自好友申请事件；approve 为 true 同意，false 拒绝。"
    parameters = [
        ("flag", ToolParamType.STRING, "好友申请事件的 flag", True, None),
        ("approve", ToolParamType.BOOLEAN, "是否同意申请", True, None),
        ("remark", ToolParamType.STRING, "可选备注名，仅同意时通常有意义", False, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            flag = self._require_string(function_args, "flag")
            approve = _to_bool(function_args.get("approve"))
            payload = {"flag": flag, "approve": approve}
            remark = function_args.get("remark")
            if remark is not None and str(remark) != "":
                payload["remark"] = str(remark)
            await self.client.call("/set_friend_add_request", payload)
            action = "同意" if approve else "拒绝"
            return self._result(f"已处理好友申请 {flag}: {action}")
        except Exception as exc:
            return self._error(exc)


class NapCatSetGroupAddRequestTool(NapCatToolBase):
    name = "napcat_set_group_add_request"
    description = "处理加群申请或群邀请。sub_type 传 add 或 invite；approve 为 true 同意，false 拒绝。"
    parameters = [
        ("flag", ToolParamType.STRING, "加群请求或邀请事件的 flag", True, None),
        ("sub_type", ToolParamType.STRING, "请求类型：add 或 invite", True, ["add", "invite"]),
        ("approve", ToolParamType.BOOLEAN, "是否同意请求或邀请", True, None),
        ("reason", ToolParamType.STRING, "拒绝时的原因，可选", False, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            flag = self._require_string(function_args, "flag")
            sub_type = self._require_string(function_args, "sub_type").lower()
            if sub_type not in {"add", "invite"}:
                raise ValueError("sub_type 只能是 add 或 invite")
            approve = _to_bool(function_args.get("approve"))
            payload = {"flag": flag, "sub_type": sub_type, "approve": approve}
            reason = function_args.get("reason")
            if reason is not None and str(reason) != "":
                payload["reason"] = str(reason)
            await self.client.call("/set_group_add_request", payload)
            action = "同意" if approve else "拒绝"
            return self._result(f"已处理群请求 {flag} ({sub_type}): {action}")
        except Exception as exc:
            return self._error(exc)


class NapCatGetGroupMessageHistoryTool(NapCatToolBase):
    name = "napcat_get_group_message_history"
    description = "获取群历史消息。group_id 可省略为当前群；message_seq 用于分页锚点；reverse_order 控制返回顺序。"
    parameters = [
        ("group_id", ToolParamType.STRING, "目标群号，可留空以使用当前 QQ 群聊", False, None),
        ("count", ToolParamType.INTEGER, "获取条数，受插件预览上限限制", False, None),
        ("message_seq", ToolParamType.STRING, "历史消息游标或消息序号，可选", False, None),
        ("reverse_order", ToolParamType.BOOLEAN, "是否按倒序返回，默认 false", False, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            group_id = self._resolve_group_id(function_args.get("group_id"))
            limit, message_seq, reverse_order = self._history_query_args(function_args)
            payload: Dict[str, Any] = {"group_id": group_id, "count": limit, "reverseOrder": reverse_order}
            if message_seq:
                payload["message_seq"] = message_seq
            data = await self.client.call("/get_group_msg_history", payload)
            return self._format_history_response(f"群 {group_id} 历史消息查询完成", data, limit)
        except Exception as exc:
            return self._error(exc)


class NapCatGetFriendMessageHistoryTool(NapCatToolBase):
    name = "napcat_get_friend_message_history"
    description = "获取好友私聊历史消息。user_id 可省略为当前对话用户；message_seq 用于分页锚点。"
    parameters = [
        ("user_id", ToolParamType.STRING, "目标 QQ 号，可留空以使用当前对话用户", False, None),
        ("count", ToolParamType.INTEGER, "获取条数，受插件预览上限限制", False, None),
        ("message_seq", ToolParamType.STRING, "历史消息游标或消息序号，可选", False, None),
        ("reverse_order", ToolParamType.BOOLEAN, "是否按倒序返回，默认 false", False, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            user_id = self._resolve_user_id(function_args.get("user_id"), allow_context=True)
            limit, message_seq, reverse_order = self._history_query_args(function_args)
            payload: Dict[str, Any] = {"user_id": user_id, "count": limit, "reverseOrder": reverse_order}
            if message_seq:
                payload["message_seq"] = message_seq
            data = await self.client.call("/get_friend_msg_history", payload)
            return self._format_history_response(f"好友 {user_id} 历史消息查询完成", data, limit)
        except Exception as exc:
            return self._error(exc)


class NapCatGetGroupFileSystemInfoTool(NapCatToolBase):
    name = "napcat_get_group_file_system_info"
    description = "获取群文件系统信息，例如容量和已用空间。group_id 可省略为当前群。"
    parameters = [
        ("group_id", ToolParamType.STRING, "目标群号，可留空以使用当前 QQ 群聊", False, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            group_id = self._resolve_group_id(function_args.get("group_id"))
            data = await self.client.call("/get_group_file_system_info", {"group_id": group_id})
            return self._result(f"群 {group_id} 文件系统信息:\n{_pretty_json(data)}")
        except Exception as exc:
            return self._error(exc)


class NapCatGetGroupRootFilesTool(NapCatToolBase):
    name = "napcat_get_group_root_files"
    description = "获取群文件根目录下的文件和文件夹。group_id 可省略为当前群。"
    parameters = [
        ("group_id", ToolParamType.STRING, "目标群号，可留空以使用当前 QQ 群聊", False, None),
        ("count", ToolParamType.INTEGER, "最多展示多少条摘要，仅影响工具返回内容", False, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            group_id = self._resolve_group_id(function_args.get("group_id"))
            limit = self._preview_limit(function_args.get("count"))
            data = await self.client.call("/get_group_root_files", {"group_id": group_id})
            return self._format_group_file_listing(f"群 {group_id} 根目录文件列表", data, limit)
        except Exception as exc:
            return self._error(exc)


class NapCatGetGroupFilesByFolderTool(NapCatToolBase):
    name = "napcat_get_group_files_by_folder"
    description = "获取群文件某个文件夹下的文件和子文件夹。group_id 可省略为当前群。"
    parameters = [
        ("group_id", ToolParamType.STRING, "目标群号，可留空以使用当前 QQ 群聊", False, None),
        ("folder_id", ToolParamType.STRING, "目标文件夹 ID", True, None),
        ("count", ToolParamType.INTEGER, "最多展示多少条摘要，仅影响工具返回内容", False, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            group_id = self._resolve_group_id(function_args.get("group_id"))
            folder_id = self._require_string(function_args, "folder_id")
            limit = self._preview_limit(function_args.get("count"))
            data = await self.client.call("/get_group_files_by_folder", {"group_id": group_id, "folder_id": folder_id})
            return self._format_group_file_listing(f"群 {group_id} 文件夹 {folder_id} 的文件列表", data, limit)
        except Exception as exc:
            return self._error(exc)


class NapCatUploadGroupFileTool(NapCatToolBase):
    name = "napcat_upload_group_file"
    description = "上传文件到群文件。group_id 可省略为当前群；file 支持本地路径或 NapCat 可识别来源。"
    parameters = [
        ("group_id", ToolParamType.STRING, "目标群号，可留空以使用当前 QQ 群聊", False, None),
        ("file", ToolParamType.STRING, "文件来源或本地路径", True, None),
        ("name", ToolParamType.STRING, "显示文件名，可省略时尝试从文件路径推断", False, None),
        ("folder", ToolParamType.STRING, "目标文件夹标识，可选", False, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            group_id = self._resolve_group_id(function_args.get("group_id"))
            file_value = _normalize_file_source(self._require_string(function_args, "file"))
            name = str(function_args.get("name") or "").strip() or _infer_name_from_source(file_value)
            if not name:
                raise ValueError("name 不能为空，且无法从 file 自动推断文件名")
            payload: Dict[str, Any] = {"group_id": group_id, "file": file_value, "name": name}
            folder = _to_str_id(function_args.get("folder")) or _to_str_id(function_args.get("folder_id"))
            if folder:
                payload["folder"] = folder
            data = await self.client.call("/upload_group_file", payload)
            location = f"文件夹 {folder}" if folder else "根目录"
            return self._result(f"已向群 {group_id} 的{location}上传文件 {name}\n{_pretty_json(data)}")
        except Exception as exc:
            return self._error(exc)


class NapCatCreateGroupFileFolderTool(NapCatToolBase):
    name = "napcat_create_group_file_folder"
    description = "在群文件中创建文件夹。group_id 可省略为当前群。"
    parameters = [
        ("group_id", ToolParamType.STRING, "目标群号，可留空以使用当前 QQ 群聊", False, None),
        ("name", ToolParamType.STRING, "要创建的文件夹名称", True, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            group_id = self._resolve_group_id(function_args.get("group_id"))
            name = self._require_string(function_args, "name")
            data = await self.client.call("/create_group_file_folder", {"group_id": group_id, "name": name})
            return self._result(f"已在群 {group_id} 创建文件夹 {name}\n{_pretty_json(data)}")
        except Exception as exc:
            return self._error(exc)


class NapCatDeleteGroupFileTool(NapCatToolBase):
    name = "napcat_delete_group_file"
    description = "删除群文件。需要 file_id 和 busid；group_id 可省略为当前群。"
    parameters = [
        ("group_id", ToolParamType.STRING, "目标群号，可留空以使用当前 QQ 群聊", False, None),
        ("file_id", ToolParamType.STRING, "群文件 ID", True, None),
        ("busid", ToolParamType.INTEGER, "群文件 busid", True, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            group_id = self._resolve_group_id(function_args.get("group_id"))
            file_id = self._require_string(function_args, "file_id")
            if "busid" not in function_args:
                raise ValueError("缺少 busid")
            busid = _to_int(function_args.get("busid"), -1)
            if busid < 0:
                raise ValueError("busid 必须是非负整数")
            await self.client.call("/delete_group_file", {"group_id": group_id, "file_id": file_id, "busid": busid})
            return self._result(f"已删除群 {group_id} 文件 {file_id} (busid={busid})")
        except Exception as exc:
            return self._error(exc)


class NapCatDeleteGroupFolderTool(NapCatToolBase):
    name = "napcat_delete_group_folder"
    description = "删除群文件文件夹。group_id 可省略为当前群。"
    parameters = [
        ("group_id", ToolParamType.STRING, "目标群号，可留空以使用当前 QQ 群聊", False, None),
        ("folder_id", ToolParamType.STRING, "要删除的文件夹 ID", True, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            group_id = self._resolve_group_id(function_args.get("group_id"))
            folder_id = self._require_string(function_args, "folder_id")
            await self.client.call("/delete_group_folder", {"group_id": group_id, "folder_id": folder_id})
            return self._result(f"已删除群 {group_id} 文件夹 {folder_id}")
        except Exception as exc:
            return self._error(exc)


class NapCatGetGroupFileUrlTool(NapCatToolBase):
    name = "napcat_get_group_file_url"
    description = "获取群文件下载链接。需要 file_id 和 busid；group_id 可省略为当前群。"
    parameters = [
        ("group_id", ToolParamType.STRING, "目标群号，可留空以使用当前 QQ 群聊", False, None),
        ("file_id", ToolParamType.STRING, "群文件 ID", True, None),
        ("busid", ToolParamType.INTEGER, "群文件 busid", True, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            group_id = self._resolve_group_id(function_args.get("group_id"))
            file_id = self._require_string(function_args, "file_id")
            if "busid" not in function_args:
                raise ValueError("缺少 busid")
            busid = _to_int(function_args.get("busid"), -1)
            if busid < 0:
                raise ValueError("busid 必须是非负整数")
            data = await self.client.call("/get_group_file_url", {"group_id": group_id, "file_id": file_id, "busid": busid})
            return self._result(f"群 {group_id} 文件 {file_id} 的下载信息:\n{_pretty_json(data)}")
        except Exception as exc:
            return self._error(exc)


class NapCatGetPrivateFileUrlTool(NapCatToolBase):
    name = "napcat_get_private_file_url"
    description = "获取私聊文件下载链接。user_id 可省略为当前对话用户；需要 file_id。"
    parameters = [
        ("user_id", ToolParamType.STRING, "目标 QQ 号，可留空以使用当前对话用户", False, None),
        ("file_id", ToolParamType.STRING, "私聊文件 ID", True, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            user_id = self._resolve_user_id(function_args.get("user_id"), allow_context=True)
            file_id = self._require_string(function_args, "file_id")
            data = await self.client.call("/get_private_file_url", {"user_id": user_id, "file_id": file_id})
            return self._result(f"QQ {user_id} 私聊文件 {file_id} 的下载信息:\n{_pretty_json(data)}")
        except Exception as exc:
            return self._error(exc)


class NapCatGetRecentContactTool(NapCatToolBase):
    name = "napcat_get_recent_contact"
    description = "获取最近联系人列表，每个会话仅返回最近一条消息。"
    parameters = [
        ("count", ToolParamType.INTEGER, "返回多少个最近联系人，默认 10，受插件预览上限限制", False, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            limit = self._preview_limit(function_args.get("count"))
            data = await self.client.call("/get_recent_contact", {"count": limit})
            contacts = data if isinstance(data, list) else []
            preview = contacts[:limit]
            suffix = "（结果已截断）" if len(contacts) > limit else ""
            return self._result(f"最近联系人共 {len(contacts)} 项，当前展示前 {len(preview)} 项{suffix}\n{_pretty_json(preview)}")
        except Exception as exc:
            return self._error(exc)


class NapCatMarkPrivateMessageAsReadTool(NapCatToolBase):
    name = "napcat_mark_private_message_as_read"
    description = "将指定私聊会话标记为已读。user_id 可省略为当前对话用户。"
    parameters = [
        ("user_id", ToolParamType.STRING, "目标 QQ 号，可留空以使用当前对话用户", False, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            user_id = self._resolve_user_id(function_args.get("user_id"), allow_context=True)
            await self.client.call("/mark_private_msg_as_read", {"user_id": user_id})
            return self._result(f"已将私聊 {user_id} 标记为已读")
        except Exception as exc:
            return self._error(exc)


class NapCatMarkGroupMessageAsReadTool(NapCatToolBase):
    name = "napcat_mark_group_message_as_read"
    description = "将指定群聊标记为已读。group_id 可省略为当前 QQ 群聊。"
    parameters = [
        ("group_id", ToolParamType.STRING, "目标群号，可留空以使用当前 QQ 群聊", False, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            group_id = self._resolve_group_id(function_args.get("group_id"))
            await self.client.call("/mark_group_msg_as_read", {"group_id": group_id})
            return self._result(f"已将群聊 {group_id} 标记为已读")
        except Exception as exc:
            return self._error(exc)


class NapCatMarkAllMessagesAsReadTool(NapCatToolBase):
    name = "napcat_mark_all_messages_as_read"
    description = "将所有消息标记为已读。"
    parameters: List[Tuple[str, ToolParamType, str, bool, List[str] | None]] = []

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            await self.client.call("/_mark_all_as_read")
            return self._result("已将所有消息标记为已读")
        except Exception as exc:
            return self._error(exc)


class NapCatGetGroupNoticeTool(NapCatToolBase):
    name = "napcat_get_group_notice"
    description = "获取群公告列表。group_id 可省略为当前 QQ 群聊。"
    parameters = [
        ("group_id", ToolParamType.STRING, "目标群号，可留空以使用当前 QQ 群聊", False, None),
        ("count", ToolParamType.INTEGER, "最多展示多少条结果，仅影响工具返回摘要", False, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            group_id = self._resolve_group_id(function_args.get("group_id"))
            limit = self._preview_limit(function_args.get("count"))
            data = await self.client.call("/_get_group_notice", {"group_id": group_id})
            notices = data if isinstance(data, list) else []
            preview = notices[:limit]
            suffix = "（结果已截断）" if len(notices) > limit else ""
            return self._result(f"群 {group_id} 公告共 {len(notices)} 条，当前展示前 {len(preview)} 条{suffix}\n{_pretty_json(preview)}")
        except Exception as exc:
            return self._error(exc)


class NapCatSendGroupNoticeTool(NapCatToolBase):
    name = "napcat_send_group_notice"
    description = "发送群公告。group_id 可省略为当前 QQ 群聊；image 为可选图片路径或链接。"
    parameters = [
        ("group_id", ToolParamType.STRING, "目标群号，可留空以使用当前 QQ 群聊", False, None),
        ("content", ToolParamType.STRING, "公告内容", True, None),
        ("image", ToolParamType.STRING, "可选公告图片路径或链接", False, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            group_id = self._resolve_group_id(function_args.get("group_id"))
            content = self._require_string(function_args, "content")
            payload: Dict[str, Any] = {"group_id": group_id, "content": content}
            image = _to_str_id(function_args.get("image"))
            if image:
                payload["image"] = image
            await self.client.call("/_send_group_notice", payload)
            return self._result(f"已向群 {group_id} 发送公告")
        except Exception as exc:
            return self._error(exc)


class NapCatDeleteGroupNoticeTool(NapCatToolBase):
    name = "napcat_delete_group_notice"
    description = "删除群公告。group_id 可省略为当前 QQ 群聊。notice_id 可从获取群公告结果中取得。"
    parameters = [
        ("group_id", ToolParamType.STRING, "目标群号，可留空以使用当前 QQ 群聊", False, None),
        ("notice_id", ToolParamType.STRING, "公告 ID", True, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            group_id = self._resolve_group_id(function_args.get("group_id"))
            notice_id = self._require_string(function_args, "notice_id")
            await self.client.call("/_del_group_notice", {"group_id": group_id, "notice_id": notice_id})
            return self._result(f"已删除群 {group_id} 公告 {notice_id}")
        except Exception as exc:
            return self._error(exc)


class NapCatMoveGroupFileTool(NapCatToolBase):
    name = "napcat_move_group_file"
    description = "移动群文件到其他目录。group_id 可省略为当前群。"
    parameters = [
        ("group_id", ToolParamType.STRING, "目标群号，可留空以使用当前 QQ 群聊", False, None),
        ("file_id", ToolParamType.STRING, "群文件 ID", True, None),
        ("target_dir", ToolParamType.STRING, "目标目录标识或路径", True, None),
        ("current_parent_directory", ToolParamType.STRING, "当前父目录，可选；部分版本可用来增强兼容性", False, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            group_id = self._resolve_group_id(function_args.get("group_id"))
            file_id = self._require_string(function_args, "file_id")
            target_dir = self._require_string(function_args, "target_dir")
            payload: Dict[str, Any] = {"group_id": group_id, "file_id": file_id, "target_dir": target_dir}
            current_parent_directory = _to_str_id(function_args.get("current_parent_directory"))
            if current_parent_directory:
                payload["current_parent_directory"] = current_parent_directory
                payload["target_parent_directory"] = target_dir
            data = await self.client.call("/move_group_file", payload)
            return self._result(f"已移动群 {group_id} 文件 {file_id} 到 {target_dir}\n{_pretty_json(data)}")
        except Exception as exc:
            return self._error(exc)


class NapCatRenameGroupFileTool(NapCatToolBase):
    name = "napcat_rename_group_file"
    description = "重命名群文件。group_id 可省略为当前群。"
    parameters = [
        ("group_id", ToolParamType.STRING, "目标群号，可留空以使用当前 QQ 群聊", False, None),
        ("file_id", ToolParamType.STRING, "群文件 ID", True, None),
        ("new_name", ToolParamType.STRING, "新的文件名", True, None),
        ("current_parent_directory", ToolParamType.STRING, "当前父目录标识或路径", True, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            group_id = self._resolve_group_id(function_args.get("group_id"))
            file_id = self._require_string(function_args, "file_id")
            new_name = self._require_string(function_args, "new_name")
            current_parent_directory = self._require_string(function_args, "current_parent_directory")
            data = await self.client.call(
                "/rename_group_file",
                {
                    "group_id": group_id,
                    "file_id": file_id,
                    "new_name": new_name,
                    "current_parent_directory": current_parent_directory,
                },
            )
            return self._result(f"已将群 {group_id} 文件 {file_id} 重命名为 {new_name}\n{_pretty_json(data)}")
        except Exception as exc:
            return self._error(exc)


class NapCatTransGroupFileTool(NapCatToolBase):
    name = "napcat_trans_group_file"
    description = "将群文件转存到另一个群。当前群 group_id 可省略为当前 QQ 群聊。"
    parameters = [
        ("group_id", ToolParamType.STRING, "源群号，可留空以使用当前 QQ 群聊", False, None),
        ("file_id", ToolParamType.STRING, "源群文件 ID", True, None),
        ("target_group_id", ToolParamType.STRING, "目标群号", True, None),
    ]

    async def execute(self, function_args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            group_id = self._resolve_group_id(function_args.get("group_id"))
            file_id = self._require_string(function_args, "file_id")
            target_group_id = self._require_string(function_args, "target_group_id")
            data = await self.client.call(
                "/trans_group_file",
                {"group_id": group_id, "file_id": file_id, "target_group_id": target_group_id},
            )
            return self._result(f"已将群 {group_id} 文件 {file_id} 转存到群 {target_group_id}\n{_pretty_json(data)}")
        except Exception as exc:
            return self._error(exc)


@register_plugin
class NapCatQQToolsPlugin(BasePlugin):
    plugin_name = "napcat_qq_tools_plugin"
    enable_plugin = False
    dependencies: List[str] = []
    python_dependencies: List[str] = []
    config_file_name = "config.toml"

    config_section_descriptions = {
        "guide": "使用说明",
        "plugin": "插件开关",
        "connection": "NapCat 连接配置",
        "behavior": "工具行为配置",
        "tools_account": "账号与好友工具开关",
        "tools_query": "查询类工具开关",
        "tools_message": "消息类工具开关",
        "tools_media": "媒体与互动工具开关",
        "tools_admin": "群管理工具开关",
        "tools_request": "请求处理工具开关",
        "tools_group_advanced": "高级群工具开关",
        "tools_history": "历史消息工具开关",
        "tools_group_files": "文件工具开关",
    }

    config_layout = ConfigLayout(
        type="tabs",
        tabs=[
            ConfigTab(id="basic", title="基础", sections=["guide", "plugin", "connection", "behavior"], order=1),
            ConfigTab(
                id="tools",
                title="工具开关",
                sections=[
                    "tools_account",
                    "tools_query",
                    "tools_history",
                    "tools_message",
                    "tools_media",
                    "tools_admin",
                    "tools_request",
                    "tools_group_files",
                    "tools_group_advanced",
                ],
                order=2,
            ),
        ],
    )

    config_schema: dict = {
        "guide": {
            "intro": ConfigField(
                type=str,
                default="将 NapCat HTTP API 封装为 MaiBot 工具。启用或修改开关后，需要重载插件才会生效。",
                description="插件说明",
                label="插件说明",
                disabled=True,
                rows=4,
                input_type="textarea",
                order=1,
            ),
            "docs_url": ConfigField(
                type=str,
                default="https://napcat.apifox.cn/",
                description="NapCat 文档首页",
                label="NapCat 文档",
                disabled=True,
                order=2,
            ),
            "docs_tip": ConfigField(
                type=str,
                default="NapCat 文档页面路径后追加 .md，可以直接查看该页面的 Markdown 内容。",
                description="文档查看提示",
                label="文档查看提示",
                disabled=True,
                rows=3,
                input_type="textarea",
                order=3,
            ),
        },
        "plugin": {
            "config_version": ConfigField(type=str, default="1.5.0", description="配置文件版本", hidden=True),
            "enabled": ConfigField(
                type=bool,
                default=False,
                description="是否启用插件",
                label="启用插件",
                order=1,
            ),
        },
        "connection": {
            "base_url": ConfigField(
                type=str,
                default="http://127.0.0.1:9999",
                description="NapCat HTTP API 地址",
                label="NapCat 地址",
                placeholder="http://127.0.0.1:9999",
                order=1,
            ),
            "access_token": ConfigField(
                type=str,
                default="",
                description="NapCat Access Token，没有可留空",
                label="Access Token",
                input_type="password",
                order=2,
            ),
            "timeout_seconds": ConfigField(
                type=float,
                default=15.0,
                description="单次 HTTP 调用超时时间（秒）",
                label="超时时间（秒）",
                min=1.0,
                max=120.0,
                step=1.0,
                order=3,
            ),
        },
        "behavior": {
            "auto_use_context_target": ConfigField(
                type=bool,
                default=True,
                description="允许工具在当前 QQ 上下文中自动补全群号或用户号",
                label="自动使用当前上下文目标",
                order=1,
            ),
            "context_platform": ConfigField(
                type=str,
                default="qq",
                description="允许自动补全上下文的聊天平台名称",
                label="上下文平台名",
                order=2,
            ),
            "max_preview_items": ConfigField(
                type=int,
                default=15,
                description="列表类工具最多展示多少条摘要",
                label="列表摘要上限",
                min=1,
                max=100,
                order=3,
            ),
            "max_ban_duration_seconds": ConfigField(
                type=int,
                default=2592000,
                description="禁言工具允许的最大秒数，0 表示不限制",
                label="禁言秒数上限",
                min=0,
                max=2592000,
                order=4,
            ),
        },
        "tools_account": {
            "enable_get_status": ConfigField(type=bool, default=True, description="启用获取 NapCat 状态", label="获取运行状态", order=1),
            "enable_get_stranger_info": ConfigField(type=bool, default=True, description="启用获取陌生人信息", label="获取陌生人信息", order=2),
            "enable_get_friends_with_category": ConfigField(type=bool, default=True, description="启用获取好友分组列表", label="获取好友分组列表", order=3),
            "enable_get_online_clients": ConfigField(type=bool, default=True, description="启用获取当前在线客户端", label="获取在线客户端", order=4),
            "enable_set_friend_remark": ConfigField(type=bool, default=True, description="启用设置好友备注", label="设置好友备注", order=5),
            "enable_set_online_status": ConfigField(type=bool, default=True, description="启用设置在线状态", label="设置在线状态", order=6),
            "enable_set_self_longnick": ConfigField(type=bool, default=True, description="启用设置个性签名", label="设置个性签名", order=7),
        },
        "tools_query": {
            "enable_get_login_info": ConfigField(type=bool, default=True, description="启用获取登录账号信息", label="获取登录账号信息", order=1),
            "enable_get_friend_list": ConfigField(type=bool, default=True, description="启用获取好友列表", label="获取好友列表", order=2),
            "enable_get_group_list": ConfigField(type=bool, default=True, description="启用获取群列表", label="获取群列表", order=3),
            "enable_get_group_info": ConfigField(type=bool, default=True, description="启用获取群信息", label="获取群信息", order=4),
            "enable_get_group_info_ex": ConfigField(type=bool, default=True, description="启用获取群扩展信息", label="获取群扩展信息", order=5),
            "enable_get_group_member_info": ConfigField(type=bool, default=True, description="启用获取群成员信息", label="获取群成员信息", order=6),
            "enable_get_group_member_list": ConfigField(type=bool, default=True, description="启用获取群成员列表", label="获取群成员列表", order=7),
            "enable_get_group_at_all_remain": ConfigField(type=bool, default=True, description="启用获取 @全体成员 剩余次数", label="获取@全体剩余次数", order=8),
            "enable_get_message": ConfigField(type=bool, default=True, description="启用获取消息详情", label="获取消息详情", order=9),
            "enable_get_forward_message": ConfigField(type=bool, default=True, description="启用获取合并转发消息内容", label="获取合并转发消息", order=10),
            "enable_get_essence_message_list": ConfigField(type=bool, default=True, description="启用获取精华消息列表", label="获取精华消息列表", order=11),
        },
        "tools_history": {
            "enable_get_group_message_history": ConfigField(type=bool, default=True, description="启用获取群历史消息", label="获取群历史消息", order=1),
            "enable_get_friend_message_history": ConfigField(type=bool, default=True, description="启用获取好友历史消息", label="获取好友历史消息", order=2),
            "enable_get_recent_contact": ConfigField(type=bool, default=True, description="启用获取最近联系人", label="获取最近联系人", order=3),
            "enable_mark_private_message_as_read": ConfigField(type=bool, default=True, description="启用标记私聊已读", label="标记私聊已读", order=4),
            "enable_mark_group_message_as_read": ConfigField(type=bool, default=True, description="启用标记群聊已读", label="标记群聊已读", order=5),
            "enable_mark_all_messages_as_read": ConfigField(type=bool, default=True, description="启用全部标记已读", label="全部标记已读", order=6),
        },
        "tools_message": {
            "enable_send_private_message": ConfigField(type=bool, default=True, description="启用发送私聊消息", label="发送私聊消息", order=1),
            "enable_send_group_message": ConfigField(type=bool, default=True, description="启用发送群消息", label="发送群消息", order=2),
            "enable_send_private_forward_message": ConfigField(type=bool, default=True, description="启用发送私聊合并转发", label="发送私聊合并转发", order=3),
            "enable_send_group_forward_message": ConfigField(type=bool, default=True, description="启用发送群合并转发", label="发送群合并转发", order=4),
            "enable_delete_message": ConfigField(type=bool, default=True, description="启用撤回消息", label="撤回消息", order=5),
        },
        "tools_media": {
            "enable_send_private_image": ConfigField(type=bool, default=True, description="启用发送私聊图片", label="发送私聊图片", order=1),
            "enable_send_group_image": ConfigField(type=bool, default=True, description="启用发送群图片", label="发送群图片", order=2),
            "enable_send_private_file": ConfigField(type=bool, default=True, description="启用发送私聊文件", label="发送私聊文件", order=3),
            "enable_send_group_file": ConfigField(type=bool, default=True, description="启用发送群文件", label="发送群文件", order=4),
            "enable_send_private_record": ConfigField(type=bool, default=True, description="启用发送私聊语音", label="发送私聊语音", order=5),
            "enable_send_group_record": ConfigField(type=bool, default=True, description="启用发送群语音", label="发送群语音", order=6),
            "enable_send_group_ai_record": ConfigField(type=bool, default=True, description="启用发送群 AI 语音", label="发送群 AI 语音", order=7),
            "enable_group_poke": ConfigField(type=bool, default=True, description="启用群聊戳一戳", label="群聊戳一戳", order=8),
            "enable_friend_poke": ConfigField(type=bool, default=True, description="启用私聊戳一戳", label="私聊戳一戳", order=9),
        },
        "tools_admin": {
            "enable_set_group_ban": ConfigField(type=bool, default=True, description="启用群成员禁言", label="群成员禁言", order=1),
            "enable_set_group_whole_ban": ConfigField(type=bool, default=True, description="启用全体禁言开关", label="全体禁言开关", order=2),
            "enable_set_group_kick": ConfigField(type=bool, default=True, description="启用移出群成员", label="移出群成员", order=3),
            "enable_set_group_admin": ConfigField(type=bool, default=True, description="启用设置群管理员", label="设置群管理员", order=4),
            "enable_set_group_card": ConfigField(type=bool, default=True, description="启用设置群名片", label="设置群名片", order=5),
            "enable_set_group_name": ConfigField(type=bool, default=True, description="启用设置群名", label="设置群名", order=6),
        },
        "tools_request": {
            "enable_set_friend_add_request": ConfigField(type=bool, default=True, description="启用处理好友请求", label="处理好友请求", order=1),
            "enable_set_group_add_request": ConfigField(type=bool, default=True, description="启用处理加群请求", label="处理加群请求", order=2),
        },
        "tools_group_files": {
            "enable_upload_private_file": ConfigField(type=bool, default=True, description="启用上传私聊文件", label="上传私聊文件", order=1),
            "enable_get_private_file_url": ConfigField(type=bool, default=True, description="启用获取私聊文件下载链接", label="获取私聊文件下载链接", order=2),
            "enable_get_group_file_system_info": ConfigField(type=bool, default=True, description="启用获取群文件系统信息", label="获取群文件系统信息", order=3),
            "enable_get_group_root_files": ConfigField(type=bool, default=True, description="启用获取群根目录文件", label="获取群根目录文件", order=4),
            "enable_get_group_files_by_folder": ConfigField(type=bool, default=True, description="启用获取群子目录文件", label="获取群子目录文件", order=5),
            "enable_upload_group_file": ConfigField(type=bool, default=True, description="启用上传群文件", label="上传群文件", order=6),
            "enable_create_group_file_folder": ConfigField(type=bool, default=True, description="启用创建群文件夹", label="创建群文件夹", order=7),
            "enable_delete_group_file": ConfigField(type=bool, default=True, description="启用删除群文件", label="删除群文件", order=8),
            "enable_delete_group_folder": ConfigField(type=bool, default=True, description="启用删除群文件夹", label="删除群文件夹", order=9),
            "enable_get_group_file_url": ConfigField(type=bool, default=True, description="启用获取群文件下载链接", label="获取群文件下载链接", order=10),
            "enable_move_group_file": ConfigField(type=bool, default=True, description="启用移动群文件", label="移动群文件", order=11),
            "enable_rename_group_file": ConfigField(type=bool, default=True, description="启用重命名群文件", label="重命名群文件", order=12),
            "enable_trans_group_file": ConfigField(type=bool, default=True, description="启用转存群文件", label="转存群文件", order=13),
        },
        "tools_group_advanced": {
            "enable_set_group_leave": ConfigField(type=bool, default=True, description="启用退群或解散群", label="退群/解散群", order=1),
            "enable_set_group_special_title": ConfigField(type=bool, default=True, description="启用设置专属头衔", label="设置专属头衔", order=2),
            "enable_set_group_sign": ConfigField(type=bool, default=True, description="启用群打卡", label="群打卡", order=3),
            "enable_set_essence_message": ConfigField(type=bool, default=True, description="启用设置精华消息", label="设置精华消息", order=4),
            "enable_delete_essence_message": ConfigField(type=bool, default=True, description="启用取消精华消息", label="取消精华消息", order=5),
            "enable_get_group_notice": ConfigField(type=bool, default=True, description="启用获取群公告", label="获取群公告", order=6),
            "enable_send_group_notice": ConfigField(type=bool, default=True, description="启用发送群公告", label="发送群公告", order=7),
            "enable_delete_group_notice": ConfigField(type=bool, default=True, description="启用删除群公告", label="删除群公告", order=8),
        },
    }

    def get_plugin_components(self) -> List[Tuple[ComponentInfo, Type]]:
        tool_switches: List[Tuple[str, Type[BaseTool]]] = [
            ("tools_account.enable_get_status", NapCatGetStatusTool),
            ("tools_account.enable_get_stranger_info", NapCatGetStrangerInfoTool),
            ("tools_account.enable_get_friends_with_category", NapCatGetFriendsWithCategoryTool),
            ("tools_account.enable_get_online_clients", NapCatGetOnlineClientsTool),
            ("tools_account.enable_set_friend_remark", NapCatSetFriendRemarkTool),
            ("tools_account.enable_set_online_status", NapCatSetOnlineStatusTool),
            ("tools_account.enable_set_self_longnick", NapCatSetSelfLongnickTool),
            ("tools_query.enable_get_login_info", NapCatGetLoginInfoTool),
            ("tools_query.enable_get_friend_list", NapCatGetFriendListTool),
            ("tools_query.enable_get_group_list", NapCatGetGroupListTool),
            ("tools_query.enable_get_group_info", NapCatGetGroupInfoTool),
            ("tools_query.enable_get_group_info_ex", NapCatGetGroupInfoExTool),
            ("tools_query.enable_get_group_member_info", NapCatGetGroupMemberInfoTool),
            ("tools_query.enable_get_group_member_list", NapCatGetGroupMemberListTool),
            ("tools_query.enable_get_group_at_all_remain", NapCatGetGroupAtAllRemainTool),
            ("tools_query.enable_get_message", NapCatGetMessageTool),
            ("tools_query.enable_get_forward_message", NapCatGetForwardMessageTool),
            ("tools_query.enable_get_essence_message_list", NapCatGetEssenceMessageListTool),
            ("tools_history.enable_get_group_message_history", NapCatGetGroupMessageHistoryTool),
            ("tools_history.enable_get_friend_message_history", NapCatGetFriendMessageHistoryTool),
            ("tools_history.enable_get_recent_contact", NapCatGetRecentContactTool),
            ("tools_history.enable_mark_private_message_as_read", NapCatMarkPrivateMessageAsReadTool),
            ("tools_history.enable_mark_group_message_as_read", NapCatMarkGroupMessageAsReadTool),
            ("tools_history.enable_mark_all_messages_as_read", NapCatMarkAllMessagesAsReadTool),
            ("tools_message.enable_send_private_message", NapCatSendPrivateMessageTool),
            ("tools_message.enable_send_group_message", NapCatSendGroupMessageTool),
            ("tools_message.enable_send_private_forward_message", NapCatSendPrivateForwardMessageTool),
            ("tools_message.enable_send_group_forward_message", NapCatSendGroupForwardMessageTool),
            ("tools_message.enable_delete_message", NapCatDeleteMessageTool),
            ("tools_media.enable_send_private_image", NapCatSendPrivateImageTool),
            ("tools_media.enable_send_group_image", NapCatSendGroupImageTool),
            ("tools_media.enable_send_private_file", NapCatSendPrivateFileTool),
            ("tools_media.enable_send_group_file", NapCatSendGroupFileTool),
            ("tools_media.enable_send_private_record", NapCatSendPrivateRecordTool),
            ("tools_media.enable_send_group_record", NapCatSendGroupRecordTool),
            ("tools_media.enable_send_group_ai_record", NapCatSendGroupAiRecordTool),
            ("tools_media.enable_group_poke", NapCatGroupPokeTool),
            ("tools_media.enable_friend_poke", NapCatFriendPokeTool),
            ("tools_admin.enable_set_group_ban", NapCatSetGroupBanTool),
            ("tools_admin.enable_set_group_whole_ban", NapCatSetGroupWholeBanTool),
            ("tools_admin.enable_set_group_kick", NapCatSetGroupKickTool),
            ("tools_admin.enable_set_group_admin", NapCatSetGroupAdminTool),
            ("tools_admin.enable_set_group_card", NapCatSetGroupCardTool),
            ("tools_admin.enable_set_group_name", NapCatSetGroupNameTool),
            ("tools_request.enable_set_friend_add_request", NapCatSetFriendAddRequestTool),
            ("tools_request.enable_set_group_add_request", NapCatSetGroupAddRequestTool),
            ("tools_group_files.enable_upload_private_file", NapCatUploadPrivateFileTool),
            ("tools_group_files.enable_get_private_file_url", NapCatGetPrivateFileUrlTool),
            ("tools_group_files.enable_get_group_file_system_info", NapCatGetGroupFileSystemInfoTool),
            ("tools_group_files.enable_get_group_root_files", NapCatGetGroupRootFilesTool),
            ("tools_group_files.enable_get_group_files_by_folder", NapCatGetGroupFilesByFolderTool),
            ("tools_group_files.enable_upload_group_file", NapCatUploadGroupFileTool),
            ("tools_group_files.enable_create_group_file_folder", NapCatCreateGroupFileFolderTool),
            ("tools_group_files.enable_delete_group_file", NapCatDeleteGroupFileTool),
            ("tools_group_files.enable_delete_group_folder", NapCatDeleteGroupFolderTool),
            ("tools_group_files.enable_get_group_file_url", NapCatGetGroupFileUrlTool),
            ("tools_group_files.enable_move_group_file", NapCatMoveGroupFileTool),
            ("tools_group_files.enable_rename_group_file", NapCatRenameGroupFileTool),
            ("tools_group_files.enable_trans_group_file", NapCatTransGroupFileTool),
            ("tools_group_advanced.enable_set_group_leave", NapCatSetGroupLeaveTool),
            ("tools_group_advanced.enable_set_group_special_title", NapCatSetGroupSpecialTitleTool),
            ("tools_group_advanced.enable_set_group_sign", NapCatSetGroupSignTool),
            ("tools_group_advanced.enable_set_essence_message", NapCatSetEssenceMessageTool),
            ("tools_group_advanced.enable_delete_essence_message", NapCatDeleteEssenceMessageTool),
            ("tools_group_advanced.enable_get_group_notice", NapCatGetGroupNoticeTool),
            ("tools_group_advanced.enable_send_group_notice", NapCatSendGroupNoticeTool),
            ("tools_group_advanced.enable_delete_group_notice", NapCatDeleteGroupNoticeTool),
        ]

        components: List[Tuple[ComponentInfo, Type]] = []
        for config_key, tool_class in tool_switches:
            if self.get_config(config_key, True):
                components.append((tool_class.get_tool_info(), tool_class))

        return components
