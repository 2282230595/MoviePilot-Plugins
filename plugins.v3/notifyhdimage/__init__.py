"""通知高清封面：在通知发送阶段把 TMDB 封面从 w500 升级为高清尺寸。"""

import re
import shutil
from copy import deepcopy
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app.sdk.config import settings
from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase

# TMDB 图片地址中的尺寸片段，例如 /t/p/w500/xxx.jpg 或 /t/p/original/xxx.jpg
_TMDB_SIZE_PATTERN = re.compile(r"/t/p/(?P<size>w\d+|h\d+|original)/")

# 支持的高清尺寸别名到 TMDB 尺寸的映射，留空或未知时回退到 fallback_size
_SIZE_ALIASES: Dict[str, str] = {
    "w1920": "w1920",
    "w1280": "w1280",
    "original": "original",
    "w780": "w780",
    "w342": "w342",
}

# TMDB 图片服务器实测可用的尺寸（其它尺寸返回 400）：w92 w154 w185 w300 w342 w400 w500 w780 w1280 w1920 h632 original
TMDB_VALID_SIZES = frozenset({
    "w92", "w154", "w185", "w300", "w342", "w400", "w500", "w780", "w1280", "w1920",
    "h632", "original",
})

DEFAULT_CONFIG: Dict[str, Any] = {
    "enabled": False,
    "size": "w1280",
    "fallback_size": "original",
    "mtypes": [],
    "notify": False,
}


class NotifyHDImage(_PluginBase):
    """通知高清封面插件。"""

    plugin_name = "通知高清封面"
    plugin_desc = "发送通知前把 TMDB 封面从 w500 升级为高清尺寸，提升推送渠道的封面清晰度。"
    plugin_icon = "notifyhdimage.png"
    plugin_version = "1.2.0"
    plugin_label = "消息通知"
    plugin_author = "local"
    plugin_config_prefix = "notifyhdimage_"
    plugin_order = 2
    auth_level = 1

    def __init__(self) -> None:
        """初始化插件运行状态与配置缓存。"""
        super().__init__()
        self._enabled: bool = False
        self._size: str = DEFAULT_CONFIG["size"]
        self._fallback_size: str = DEFAULT_CONFIG["fallback_size"]
        self._mtypes: List[str] = []
        self._notify: bool = False
        self._upgraded: int = 0

    def init_plugin(self, config: dict = None) -> None:
        """根据插件配置初始化运行状态。

        :param config: 插件表单保存的配置字典
        """
        self.stop_service()
        self._enabled = False
        self._size = DEFAULT_CONFIG["size"]
        self._fallback_size = DEFAULT_CONFIG["fallback_size"]
        self._mtypes = []
        self._notify = False
        if not config:
            return
        self._enabled = bool(config.get("enabled"))
        self._size = self._normalize_size(config.get("size")) or DEFAULT_CONFIG["size"]
        self._fallback_size = self._normalize_size(config.get("fallback_size")) or DEFAULT_CONFIG["fallback_size"]
        self._mtypes = self._normalize_mtypes(config.get("mtypes"))
        self._notify = bool(config.get("notify"))
        self._ensure_icon()
        if self._enabled:
            logger.info(
                f"{self.plugin_name}: 已启用，封面尺寸 {self._size}，回退尺寸 {self._fallback_size}，"
                f"消息类型 {'全部' if not self._mtypes else '、'.join(self._mtypes)}"
            )

    def get_state(self) -> bool:
        """返回插件是否启用。"""
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """返回插件远程命令列表，本插件不提供命令。"""
        return []

    def get_api(self) -> List[Dict[str, Any]]:
        """返回插件 API 列表，本插件不提供接口。"""
        return []

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """返回插件配置表单与默认配置。"""
        # 状态摘要并入配置页，替代原来的详情页
        status_text = (
            f"插件{'已启用' if self._enabled else '未启用'}，"
            f"目标尺寸 {self._size}，回退尺寸 {self._fallback_size}，"
            f"本次运行已升级 {self._upgraded} 张封面。"
        )
        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": "success" if self._enabled else "warning",
                                            "variant": "tonal",
                                            "class": "mb-2",
                                            "text": status_text,
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {"model": "enabled", "label": "启用插件"},
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {"model": "notify", "label": "升级后发送调试通知"},
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VSelect",
                                        "props": {
                                            "model": "size",
                                            "label": "目标封面尺寸",
                                            "items": [
                                                {"title": "w1280（默认，高清）", "value": "w1280"},
                                                {"title": "w1920（超高清）", "value": "w1920"},
                                                {"title": "original（原图，最大）", "value": "original"},
                                                {"title": "w780（中等）", "value": "w780"},
                                            ],
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VSelect",
                                        "props": {
                                            "model": "fallback_size",
                                            "label": "未知尺寸的回退尺寸",
                                            "items": [
                                                {"title": "original（原图）", "value": "original"},
                                                {"title": "w1920（超高清）", "value": "w1920"},
                                                {"title": "w1280（高清）", "value": "w1280"},
                                            ],
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VSelect",
                                        "props": {
                                            "model": "mtypes",
                                            "label": "生效的消息类型（留空表示全部类型）",
                                            "multiple": True,
                                            "chips": True,
                                            "clearable": True,
                                            "items": [
                                                {"title": "资源下载", "value": "资源下载"},
                                                {"title": "整理入库", "value": "整理入库"},
                                                {"title": "订阅", "value": "订阅"},
                                                {"title": "站点", "value": "站点"},
                                                {"title": "媒体服务器", "value": "媒体服务器"},
                                                {"title": "插件", "value": "插件"},
                                                {"title": "其它", "value": "其它"},
                                                {"title": "智能体", "value": "智能体"},
                                            ],
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": "info",
                                            "variant": "tonal",
                                            "text": (
                                                "本插件在发送前把 TMDB 封面地址的 w500 替换为所选尺寸，其它来源的图片保持原样。"
                                                "请勿与原「通知高清图片」插件同时启用，两者会重复改写。"
                                            ),
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                ],
            }
        ], deepcopy(DEFAULT_CONFIG)

    # 不提供详情页：函数体保持占位，框架判定 has_page=False，点击插件卡片直接进入配置页。
    # 启用状态、尺寸与本次运行统计已展示在配置表单顶部。
    def get_page(self) -> Optional[List[dict]]:
        """不提供详情页，使框架判定 has_page=False，点击插件卡片直接进入配置页。"""
        pass

    def stop_service(self) -> None:
        """停止插件后台服务，本插件不持有常驻资源。"""
        return None

    def get_module(self) -> Dict[str, Any]:
        """声明通知发送阶段的改写入口。"""
        return {"post_message": self.post_message}

    def post_message(self, message: Any = None, **kwargs: Any) -> None:
        """在通知发送阶段把封面地址替换为高清尺寸。

        :param message: 宿主传入的待发送通知消息
        :param kwargs: 宿主附加的渲染参数，本插件不使用
        :return: 固定返回 None，交由宿主渠道模块继续投递
        """
        if not self._enabled or message is None:
            logger.info(f"{self.plugin_name} 服务未启用")
            return None
        if not self._matches_mtype(message):
            logger.info(f"{self.plugin_name}: 消息类型 {getattr(message.mtype, 'value', message.mtype)} 不在生效范围，跳过封面升级")
            return None
        image = getattr(message, "image", None)
        upgraded = self._upgrade_url(image)
        if not upgraded:
            logger.info(f"{self.plugin_name}: 封面无需升级（{image or '无封面'}）")
            return None
        setattr(message, "image", upgraded)
        self._upgraded += 1
        logger.info(f"{self.plugin_name}: 封面已升级为高清 -> {upgraded}")
        if self._notify:
            self._send_debug_notice(upgraded)
        return None

    def _ensure_icon(self) -> None:
        """把插件图标同步到前端静态图标目录，保证容器重建后界面图标仍然可用。"""
        icon_name = "notifyhdimage.png"
        source = Path(__file__).resolve().parent / icon_name
        if not source.is_file():
            return
        # 前端静态资源根目录在不同镜像中位置不同，按真实存在的位置依次探测
        candidates = [Path("/public/plugin_icon")]
        root_path = str(getattr(settings, "ROOT_PATH", "") or "")
        if root_path:
            candidates.append(Path(root_path) / "public" / "plugin_icon")
        for target_dir in candidates:
            try:
                if not target_dir.parent.is_dir():
                    continue
                target = target_dir / icon_name
                if target.is_file() and target.stat().st_size == source.stat().st_size:
                    return
                target_dir.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
                logger.info(f"{self.plugin_name}: 插件图标已同步到前端目录 {target}")
                return
            except Exception as err:  # pylint: disable=broad-except
                logger.debug(f"{self.plugin_name}: 同步插件图标到 {target_dir} 失败：{err}")

    def _matches_mtype(self, message: Any) -> bool:
        """判断消息类型是否在生效范围内。

        :param message: 待发送的通知消息
        :return: 是否需要处理该消息
        """
        if not self._mtypes:
            return True
        mtype = getattr(message, "mtype", None)
        name = getattr(mtype, "value", mtype)
        return str(name) in self._mtypes

    def _upgrade_url(self, url: Any) -> Optional[str]:
        """把 TMDB 图片地址中的尺寸片段替换为目标尺寸。

        :param url: 原始图片地址
        :return: 升级后的地址；无需或无法升级时返回 None
        """
        if not isinstance(url, str) or not url.strip():
            return None
        text = url.strip()
        match = _TMDB_SIZE_PATTERN.search(text)
        if match is None:
            return None
        current = match.group("size")
        if current == self._size:
            return None
        target = self._size if current in {"w500", ""} else self._fallback_size
        if not target or current == target:
            return None
        return _TMDB_SIZE_PATTERN.sub(f"/t/p/{target}/", text)

    @staticmethod
    def _normalize_size(value: Any) -> Optional[str]:
        """把配置值规范为 TMDB 实际支持的尺寸。

        只接受 TMDB 图片服务器实测可用的尺寸，避免写入错误尺寸后批量返回 400。

        :param value: 表单中的尺寸配置
        :return: 受支持的尺寸；无效时返回 None
        """
        text = str(value or "").strip().lower()
        if not text:
            return None
        if text in _SIZE_ALIASES:
            return _SIZE_ALIASES[text]
        if text in TMDB_VALID_SIZES:
            return text
        if text.startswith(("w", "h")) and text[1:].isdigit():
            logger.warning(f"{NotifyHDImage.plugin_name}: 不支持的封面尺寸 {text}，已忽略")
        return None

    @staticmethod
    def _normalize_mtypes(value: Any) -> List[str]:
        """把配置值规范为消息类型列表。

        :param value: 表单中的消息类型配置
        :return: 去重后的消息类型列表
        """
        if isinstance(value, str):
            items = [item.strip() for item in value.split(",")]
        elif isinstance(value, (list, tuple)):
            items = [str(item).strip() for item in value]
        else:
            return []
        return [item for item in dict.fromkeys(items) if item]

    def _send_debug_notice(self, image_url: str) -> None:
        """发送一条调试通知，便于确认升级结果。

        :param image_url: 升级后的封面地址
        """
        try:
            self.post_message(
                mtype=self._message_type("其它"),
                title="通知高清封面 · 自检",
                text=f"已把封面升级为：{image_url}",
                image=image_url,
            )
        except Exception as err:  # pylint: disable=broad-except
            logger.warning(f"{self.plugin_name}: 发送调试通知失败：{err}")

    @staticmethod
    def _message_type(name: str) -> Any:
        """按名称解析消息类型枚举，解析失败时回退到原始名称。

        :param name: 消息类型的中文名称
        :return: 消息类型枚举或原始字符串
        """
        try:
            from app.schemas.types import MessageType  # pylint: disable=import-outside-toplevel

            for item in MessageType:
                if item.value == name:
                    return item
        except Exception:  # pylint: disable=broad-except
            pass
        return name
