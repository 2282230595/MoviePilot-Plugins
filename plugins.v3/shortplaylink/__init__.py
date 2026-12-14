"""短剧硬链接入库：按目录结构重命名并硬链接入库，不做任何刮削。"""

import re
import shutil
import time
from fnmatch import fnmatch
from pathlib import Path
from threading import Lock
from typing import Any, Dict, List, Optional, Tuple

from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer
from watchdog.observers.polling import PollingObserver

from app.sdk import scheduler
from app.sdk.config import settings
from app.sdk.logging import logger
from app.sdk.media import WordsMatcher
from app.sdk.plugin import _PluginBase
from app.sdk.utilities import SystemUtils
from app.schemas.types import MessageType

DEFAULT_CONFIG: Dict[str, Any] = {
    "enabled": False,
    "onlyonce": False,
    "notify": False,
    "interval": 10,
    "transfer_type": "link",
    "monitor_confs": "",
    "exclude_keywords": "",
    "attachments": False,
    "attachment_rules": "poster.jpg,fanart*.jpg,nfo,srt,ass,ssa",
    "last_dirs": [],
}

# 默认同步的附属文件规则：带点号的按完整文件名匹配，其余按扩展名匹配
DEFAULT_ATTACHMENT_RULES = "poster.jpg,fanart*.jpg,nfo,srt,ass,ssa"

# 监控方式选项：auto 表示按目录类型自动选择，实际生效值在运行时判定
MONITOR_MODE_OPTS: List[Dict[str, str]] = [
    {"title": "自动（本地磁盘用事件，网络挂载用轮询）", "value": "auto"},
    {"title": "事件监听（fast，本地磁盘最快）", "value": "fast"},
    {"title": "轮询（compatibility，适合 SMB/NFS 挂载）", "value": "compatibility"},
]
MONITOR_MODE_VALUES = tuple(opt["value"] for opt in MONITOR_MODE_OPTS)
# 表格展示用的短标签
MONITOR_MODE_LABELS: Dict[str, str] = {"auto": "自动", "fast": "事件监听", "compatibility": "轮询"}

# 重命名方式选项，保留旧值 smart / true / false 便于兼容
RENAME_MODE_OPTS: List[Dict[str, str]] = [
    {"title": "规范化文件名并套用识别词（默认）", "value": "smart"},
    {"title": "只规范化文件名，不改剧名", "value": "plain"},
    {"title": "不改名，保留源目录名与文件名", "value": "keep"},
]
RENAME_MODE_VALUES = tuple(opt["value"] for opt in RENAME_MODE_OPTS)
RENAME_MODE_LABELS: Dict[str, str] = {
    "smart": "规范化 + 识别词",
    "plain": "只规范化",
    "keep": "不改名",
}

# 入库消息延迟预设（秒）
INTERVAL_OPTS: List[Dict[str, Any]] = [
    {"title": "5 秒", "value": 5},
    {"title": "10 秒（默认）", "value": 10},
    {"title": "30 秒", "value": 30},
    {"title": "60 秒", "value": 60},
    {"title": "自定义", "value": "custom"},
]

# 附属文件预设，勾选后按顺序拼接成逗号分隔的规则文本
ATTACHMENT_PRESET_MAP: Dict[str, str] = {
    "poster": "poster.jpg",
    "fanart": "fanart*.jpg",
    "nfo": "nfo",
    "subtitle": "srt,ass,ssa",
    "thumb": "thumb*.jpg",
}
ATTACHMENT_PRESETS: List[Dict[str, str]] = [
    {"title": "海报 poster.jpg", "value": "poster"},
    {"title": "背景图 fanart*.jpg", "value": "fanart"},
    {"title": "元数据 nfo", "value": "nfo"},
    {"title": "字幕 srt/ass/ssa", "value": "subtitle"},
    {"title": "缩略图 thumb*.jpg", "value": "thumb"},
]

# 非媒体文件扩展名，仅用于从附属文件规则里识别出“扩展名型”条目
COMMON_ATTACHMENT_EXTS = ("nfo", "srt", "ass", "ssa", "sub", "vtt", "sup", "idx", "jpg", "png")


def _split_multi(value: Any) -> List[str]:
    """
    把多行文本、逗号分隔文本或列表统一拆成去空白、去重的条目列表。

    :param value: 待解析的原始值
    :return: 条目列表
    """
    if value is None:
        return []
    raw_items: List[str] = []
    if isinstance(value, (list, tuple)):
        raw_items = [str(item) for item in value]
    else:
        raw_items = re.split(r"[,;\n\r]+", str(value))
    result: List[str] = []
    for item in raw_items:
        item = item.strip()
        if item and item not in result:
            result.append(item)
    return result


class ShortPlayLinkHandler(FileSystemEventHandler):
    """把监控目录的文件事件转发给插件处理。"""

    def __init__(self, watching_path: str, plugin: "ShortPlayLink", **kwargs: Any) -> None:
        """
        记录所属的监控目录与插件实例。

        :param watching_path: 当前观察器负责的监控目录
        :param plugin: 接收事件的插件实例
        """
        super().__init__(**kwargs)
        self._watching_path = watching_path
        self._plugin = plugin

    def on_created(self, event: Any) -> None:
        """处理文件新建事件。"""
        self._plugin.handle_event(source_dir=self._watching_path, event_path=event.src_path)

    def on_moved(self, event: Any) -> None:
        """处理文件移动或改名完成事件。"""
        self._plugin.handle_event(source_dir=self._watching_path, event_path=event.dest_path)


class ShortPlayLink(_PluginBase):
    """短剧硬链接入库插件。"""

    plugin_name = "短剧硬链接入库"
    plugin_desc = "监控目录，按目录结构重命名并硬链接入库，跳过 TMDB 识别、NFO 与封面生成。"
    plugin_icon = "shortplaylink.png"
    plugin_version = "1.5.0"
    plugin_label = "整理"
    plugin_author = "2282230595"
    author_url = "https://github.com/2282230595"
    plugin_config_prefix = "shortplaylink_"
    plugin_order = 27
    auth_level = 1

    def __init__(self) -> None:
        """初始化插件的运行状态与内部缓存。"""
        super().__init__()
        self._enabled = False
        self._notify = False
        self._interval = 10
        self._transfer_type = "link"
        self._exclude_keywords = ""
        self._monitor_confs = ""
        self._attachments = False
        self._attachment_rules = DEFAULT_ATTACHMENT_RULES
        self._last_dirs: List[str] = []
        self._dirconf: Dict[str, str] = {}
        self._renameconf: Dict[str, str] = {}
        self._observers: List[Any] = []
        self._pending: Dict[str, Dict[str, Any]] = {}
        self._pending_lock = Lock()
        self._transfer_lock = Lock()
        self._sync_cfg_lock = Lock()

    def init_plugin(self, config: Optional[Dict[str, Any]] = None) -> None:
        """
        读取配置并启动目录监控。

        :param config: 插件配置字典
        """
        self.stop_service()
        self._ensure_icon()
        self._dirconf = {}
        self._renameconf = {}

        conf = config or {}
        self._enabled = bool(conf.get("enabled"))
        self._notify = bool(conf.get("notify"))
        self._interval = int(conf.get("interval") or 10)
        self._transfer_type = str(conf.get("transfer_type") or "link")
        self._exclude_keywords = "\n".join(_split_multi(conf.get("exclude_keywords")))
        self._monitor_confs = str(conf.get("monitor_confs") or "")
        self._attachments = bool(conf.get("attachments"))
        self._attachment_rules = str(conf.get("attachment_rules") or DEFAULT_ATTACHMENT_RULES)

        for raw_line in self._monitor_confs.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            parts = line.split("#")
            if len(parts) < 4:
                logger.error(f"监控目录配置格式错误（应为 监控方式#监控目录#目的目录#是否重命名）：{line}")
                continue
            mode, source_dir, dest_dir, rename_conf = parts[0], parts[1], parts[2], parts[3]
            mode = self._normalize_monitor_mode(mode)
            rename_conf = self._normalize_rename_mode(rename_conf)
            source_path = Path(source_dir)
            if not source_path.is_dir():
                logger.error(f"监控目录不存在，已跳过：{source_dir}")
                continue
            self._dirconf[source_dir] = dest_dir
            self._renameconf[source_dir] = rename_conf

            if self._transfer_type == "link":
                try:
                    if source_path.stat().st_dev != Path(dest_dir).stat().st_dev:
                        logger.warning(
                            f"{source_dir} 与 {dest_dir} 不在同一设备，硬链接必然失败，请改用复制/移动或统一挂载卷"
                        )
                except OSError as err:
                    logger.warning(f"无法校验 {source_dir} 与 {dest_dir} 的设备号：{err}")

            if not self._enabled:
                continue
            effective_mode = self._resolve_monitor_mode(mode, source_dir)
            try:
                observer = (
                    PollingObserver(timeout=10)
                    if effective_mode == "compatibility"
                    else Observer(timeout=10)
                )
                observer.schedule(ShortPlayLinkHandler(source_dir, self), path=source_dir, recursive=True)
                observer.daemon = True
                observer.start()
                self._observers.append(observer)
                logger.info(f"{source_dir} 的目录监控服务启动（监控方式：{effective_mode}）")
            except Exception as err:  # noqa: BLE001 - 监控启动失败需要完整原因
                logger.error(f"{source_dir} 启动目录监控失败：{err}")

        if self._enabled:
            self._remember_dirs()

        if not self._sync_cfg_lock.acquire(blocking=False):
            logger.debug("短剧硬链接入库：已有同步任务在排队，忽略本次“立即运行一次”")
        else:
            self._reset_onlyonce()
            self._schedule_sync_once()

    @staticmethod
    def _normalize_monitor_mode(mode: Any) -> str:
        """
        把监控方式归一化为 auto / fast / compatibility，无法识别时回落到 auto。

        :param mode: 原始监控方式值
        :return: 归一化后的监控方式
        """
        text = str(mode or "").strip().lower()
        if text in ("fast", "event", "events", "observer"):
            return "fast"
        if text in ("compatibility", "compat", "poll", "polling", "pollingobserver"):
            return "compatibility"
        return "auto"

    @staticmethod
    def _normalize_rename_mode(mode: Any) -> str:
        """
        把重命名方式归一化为 smart / plain / keep，并兼容旧值 true / false。

        :param mode: 原始重命名方式值
        :return: 归一化后的重命名方式
        """
        text = str(mode or "").strip().lower()
        if text in ("smart", "true", "yes", "1", "on"):
            return "smart"
        if text in ("plain", "normalize", "norm"):
            return "plain"
        if text in ("keep", "false", "no", "0", "off", "none", "raw"):
            return "keep"
        return "smart"

    @staticmethod
    def _resolve_monitor_mode(mode: str, source_dir: str) -> str:
        """
        解析实际生效的监控方式：auto 时按目录所在文件系统判断是否需要轮询。

        :param mode: 归一化后的监控方式
        :param source_dir: 监控目录
        :return: 实际使用的 fast 或 compatibility
        """
        if mode in ("fast", "compatibility"):
            return mode
        network_fs = {
            "smb2", "smb3", "smbfs", "cifs", "nfs", "nfs4", "afs", "webdav",
            "fuse.sshfs", "fuse.rclone", "fuse.smbnetfs", "9p",
        }
        try:
            for line in Path("/proc/mounts").read_text(encoding="utf-8", errors="ignore").splitlines():
                fields = line.split()
                if len(fields) < 3:
                    continue
                mount_point, fstype = fields[1], fields[2].lower()
                if fstype in network_fs and (source_dir == mount_point or source_dir.startswith(f"{mount_point.rstrip('/')}/")):
                    return "compatibility"
        except OSError as err:
            logger.debug(f"读取挂载信息失败，监控方式回落到事件监听：{err}")
        return "fast"

    def _remember_dirs(self) -> None:
        """把当前监控目录与目的目录并入历史候选，供下次填写时直接选择。

        只更新内存中的候选列表，不写回配置，避免初始化阶段触发插件重载。
        这些目录会在下次保存配置时由 `_merge_form_config` 一并持久化。
        """
        current: List[str] = []
        for source_dir, dest_dir in list(self._dirconf.items()):
            current.extend([source_dir, dest_dir])
        if not current:
            return
        try:
            stored = self.get_config() or {}
            last_dirs = _split_multi(stored.get("last_dirs")) if isinstance(stored, dict) else []
        except Exception as err:  # noqa: BLE001 - 读取历史候选失败不影响监控
            logger.debug(f"读取目录历史候选失败：{err}")
            last_dirs = []
        self._last_dirs = _split_multi(current + last_dirs)[:30]

    @staticmethod
    def _attachment_preset_values(rules: str) -> List[str]:
        """
        把附属文件规则文本反解为预设选项列表，便于在界面上回显勾选状态。

        :param rules: 逗号分隔的规则文本
        :return: 命中的预设项与无法归类的自定义条目
        """
        items = _split_multi(rules)
        selected: List[str] = []
        for key, value in ATTACHMENT_PRESET_MAP.items():
            parts = _split_multi(value)
            if parts and all(part.lower() in [item.lower() for item in items] for part in parts):
                selected.append(key)
        for item in items:
            lower = item.lower()
            if any(lower == part.lower() for value in ATTACHMENT_PRESET_MAP.values() for part in _split_multi(value)):
                continue
            selected.append(item)
        return selected

    @staticmethod
    def _attachment_rules_from_selection(selected: Any, custom: str = "") -> str:
        """
        把预设勾选与自定义文本合并成插件的附属文件规则文本。

        :param selected: 预设键或未归类的自定义条目
        :param custom: 额外填写的自定义规则
        :return: 逗号分隔的规则文本
        """
        parts: List[str] = []
        for key in _split_multi(selected):
            mapped = ATTACHMENT_PRESET_MAP.get(key, key)
            for item in _split_multi(mapped):
                if item not in parts:
                    parts.append(item)
        for item in _split_multi(custom):
            if item not in parts:
                parts.append(item)
        return ",".join(parts)

    def update_config(self, config: Dict[str, Any], plugin_id: Optional[str] = None) -> Optional[bool]:
        """
        保存配置前把界面上的选项合并回原来的文本格式，保证旧配置结构不变。

        :param config: 前端提交或插件内部生成的配置字典
        :param plugin_id: 插件标识，省略时使用当前插件类名
        :return: 宿主保存结果
        """
        merged = self._merge_form_config(config)
        return super().update_config(merged, plugin_id)

    def _merge_form_config(self, config: Dict[str, Any]) -> Dict[str, Any]:
        """
        把下拉、预设与多选控件的值合并成插件的业务配置。

        :param config: 前端提交的配置字典
        :return: 只含业务字段的新配置字典
        """
        data = dict(config or {})
        stored: Dict[str, Any] = {}
        try:
            raw = self.get_config()
            if isinstance(raw, dict):
                stored = raw
        except Exception as err:  # noqa: BLE001 - 读取旧配置失败时按新配置处理
            logger.debug(f"读取旧配置失败：{err}")

        merged: Dict[str, Any] = dict(stored)

        # 监控目录：界面填入的新目录追加到列表末尾
        monitor_confs = str(data.get("monitor_confs") if data.get("monitor_confs") is not None
                            else stored.get("monitor_confs") or "")
        source_dir = str(data.get("source_dir") or "").strip()
        dest_dir = str(data.get("dest_dir") or "").strip()
        if source_dir and dest_dir:
            mode = self._normalize_monitor_mode(data.get("monitor_mode"))
            rename_mode = self._normalize_rename_mode(data.get("rename_mode"))
            new_line = f"{mode}#{source_dir}#{dest_dir}#{rename_mode}"
            exists = any(
                line.strip() == new_line or (source_dir in line and dest_dir in line)
                for line in monitor_confs.splitlines()
            )
            if not exists:
                monitor_confs = f"{monitor_confs.rstrip()}\n{new_line}".strip()
                logger.info(f"短剧硬链接入库：已追加监控目录 {source_dir} → {dest_dir}")
        merged["monitor_confs"] = monitor_confs

        # 附属文件规则：预设多选 + 自定义条目合并回逗号分隔文本
        if "attachment_presets" in data or "attachment_extra" in data:
            presets = data.get("attachment_presets")
            if presets is None and stored.get("attachment_rules"):
                presets = self._attachment_preset_values(str(stored.get("attachment_rules") or ""))
            merged["attachment_rules"] = self._attachment_rules_from_selection(
                presets or [], data.get("attachment_extra") or ""
            )

        # 排除关键词：标签列表与多行文本两种形式都接受
        if "exclude_keywords" in data:
            merged["exclude_keywords"] = "\n".join(_split_multi(data.get("exclude_keywords")))

        for key in ("enabled", "onlyonce", "notify", "transfer_type"):
            if key in data:
                merged[key] = data[key]
        if data.get("interval") is not None:
            try:
                merged["interval"] = int(data.get("interval"))
            except (TypeError, ValueError):
                merged["interval"] = DEFAULT_CONFIG["interval"]
        if "attachments" in data:
            merged["attachments"] = bool(data.get("attachments"))

        # 界面临时字段与历史候选不写入业务配置主体结构之外的键
        for key in ("monitor_mode", "source_dir", "dest_dir", "rename_mode",
                    "attachment_presets", "attachment_extra"):
            merged.pop(key, None)

        # 目录历史候选：保留已有记录，并追加本次新增的目录
        last_dirs = _split_multi(merged.get("last_dirs"))
        for item in (source_dir, dest_dir):
            if item and item not in last_dirs:
                last_dirs.insert(0, item)
        merged["last_dirs"] = last_dirs[:30]
        self._last_dirs = merged["last_dirs"]
        return merged

    def _reset_onlyonce(self) -> None:
        """把“立即运行一次”开关复位，避免下次保存配置或插件重载时重复触发全量同步。

        只写入业务参数，不会触发插件重新初始化，因此本方法可以安全地在调度排队之后调用。
        """
        try:
            current = self.get_config() or {}
            if not isinstance(current, dict) or not current.get("onlyonce"):
                logger.info("短剧硬链接入库：已读取配置，但“立即运行一次”已是关闭状态，无需复位")
                return
            current["onlyonce"] = False
            result = self.update_config(current)
            if result is None:
                logger.info("短剧硬链接入库：“立即运行一次”复位写入返回 None（可能已被复位或写入被跳过）")
            elif not result:
                logger.warning("短剧硬链接入库：“立即运行一次”复位写入返回失败")
            else:
                logger.info("短剧硬链接入库：“立即运行一次”已自动复位")
        except Exception as err:  # noqa: BLE001 - 复位失败不应阻断本次同步
            logger.warning(f"复位“立即运行一次”开关失败：{err}")

    def _schedule_sync_once(self) -> None:
        """把一次全量同步排入宿主调度器。"""
        if not self._dirconf:
            logger.warning("短剧硬链接入库：未配置监控目录，跳过一次全量同步")
            self._release_sync_lock()
            return
        accepted = scheduler.add_plugin_once_job(
            self.__class__.__name__,
            "sync",
            self.sync_all,
            "短剧硬链接全量同步",
            delay_seconds=3,
        )
        if accepted:
            logger.info("短剧硬链接入库：已排入一次全量同步任务")
        else:
            logger.warning("短剧硬链接入库：宿主调度器未接受全量同步任务")
            self._release_sync_lock()

    def _release_sync_lock(self) -> None:
        """释放“全量同步排队”互斥锁，允许后续再次触发。"""
        try:
            if self._sync_cfg_lock.locked():
                self._sync_cfg_lock.release()
        except RuntimeError:
            pass


    def get_state(self) -> bool:
        """获取插件启用状态。"""
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """返回插件远程命令列表（本插件不注册命令）。"""
        return []

    def get_api(self) -> List[Dict[str, Any]]:
        """返回插件 API 列表（本插件不注册接口）。"""
        return []

    def get_form(self) -> Tuple[Optional[List[dict]], Dict[str, Any]]:
        """返回插件配置表单与默认配置，尽量用下拉、预设与多选代替手填。"""
        current: Dict[str, Any] = {}
        try:
            stored = self.get_config()
            if isinstance(stored, dict):
                current = stored
        except Exception as err:  # noqa: BLE001 - 读取已保存配置失败时回落到默认值
            logger.debug(f"读取已保存配置失败：{err}")

        exclude_value = "\n".join(_split_multi(current.get("exclude_keywords")))
        attachment_current = str(current.get("attachment_rules") or "")
        try:
            interval_current = int(current.get("interval") or DEFAULT_CONFIG["interval"])
        except (TypeError, ValueError):
            interval_current = DEFAULT_CONFIG["interval"]
        interval_options: List[Dict[str, Any]] = [dict(opt) for opt in INTERVAL_OPTS]
        if interval_current not in [opt["value"] for opt in interval_options if isinstance(opt["value"], int)]:
            interval_options.insert(0, {"title": f"{interval_current} 秒（当前）", "value": interval_current})

        dir_candidates = _split_multi(current.get("last_dirs"))
        for source_dir, dest_dir in list(self._dirconf.items()):
            for item in (source_dir, dest_dir):
                if item and item not in dir_candidates:
                    dir_candidates.append(item)
        dir_candidates = dir_candidates[:30]

        # 把已配置的监控目录整理成表格行，便于一眼确认当前生效的配置
        mode_titles = MONITOR_MODE_LABELS
        rename_titles = RENAME_MODE_LABELS
        config_rows: List[dict] = []
        for line in str(current.get("monitor_confs") or "").splitlines():
            line = line.strip()
            if not line:
                continue
            parts = [part.strip() for part in line.split("#")]
            if len(parts) < 4:
                config_rows.append(
                    {
                        "component": "tr",
                        "content": [
                            {"component": "td", "props": {"colspan": 4, "class": "text-error"}, "text": f"格式有误，已忽略：{line}"},
                        ],
                    }
                )
                continue
            mode = self._normalize_monitor_mode(parts[0])
            rename_mode = self._normalize_rename_mode(parts[3])
            config_rows.append(
                {
                    "component": "tr",
                    "content": [
                        {"component": "td", "text": mode_titles.get(mode, mode)},
                        {"component": "td", "text": parts[1]},
                        {"component": "td", "text": parts[2]},
                        {"component": "td", "text": rename_titles.get(rename_mode, rename_mode)},
                    ],
                }
            )
        if not config_rows:
            config_rows.append(
                {
                    "component": "tr",
                    "content": [
                        {"component": "td", "props": {"colspan": 4, "class": "text-medium-emphasis"}, "text": "尚未配置监控目录，在上方填写监控目录与目的目录后保存即可添加。"},
                    ],
                }
            )
        default_model = {
            **DEFAULT_CONFIG,
            "enabled": bool(current.get("enabled")),
            "onlyonce": bool(current.get("onlyonce")),
            "notify": bool(current.get("notify")),
            "interval": interval_current,
            "transfer_type": str(current.get("transfer_type") or "link"),
            "monitor_confs": str(current.get("monitor_confs") or ""),
            "exclude_keywords": exclude_value,
            "attachments": bool(current.get("attachments")),
            "attachment_presets": self._attachment_preset_values(attachment_current)
            if attachment_current
            else ["poster", "fanart", "nfo", "subtitle"],
            "attachment_extra": "",
            "monitor_mode": "auto",
            "source_dir": "",
            "dest_dir": "",
            "rename_mode": "smart",
            "last_dirs": dir_candidates,
        }
        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {"model": "enabled", "label": "启用插件"},
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {"model": "onlyonce", "label": "立即运行一次"},
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {"model": "notify", "label": "发送通知"},
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VSelect",
                                        "props": {
                                            "model": "interval",
                                            "label": "入库消息延迟",
                                            "items": interval_options,
                                            "persistent-hint": True,
                                            "hint": "同一次入库的多集会在该时间窗口内合并成一条通知。",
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
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSelect",
                                        "props": {
                                            "model": "transfer_type",
                                            "label": "转移方式",
                                            "items": [
                                                {"title": "硬链接", "value": "link"},
                                                {"title": "软链接", "value": "softlink"},
                                                {"title": "复制", "value": "copy"},
                                                {"title": "移动", "value": "move"},
                                            ],
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 8},
                                "content": [
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": "info",
                                            "variant": "tonal",
                                            "text": "硬链接要求源目录与目的目录在同一设备（同一挂载卷），否则请改用复制或移动。",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {"component": "VDivider", "props": {"class": "my-4"}},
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
                                            "model": "monitor_mode",
                                            "label": "监控方式",
                                            "items": MONITOR_MODE_OPTS,
                                            "persistent-hint": True,
                                            "hint": "添加监控目录时使用；已配置的目录以下方列表中每行的值为准。",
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
                                "props": {"cols": 12, "md": 5},
                                "content": [
                                    {
                                        "component": "VCombobox",
                                        "props": {
                                            "model": "source_dir",
                                            "label": "监控目录（选历史或直接输入）",
                                            "items": dir_candidates,
                                            "clearable": True,
                                            "persistent-hint": True,
                                            "hint": "填容器内可访问的路径，可从历史候选中选，也可直接输入新路径。",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VCombobox",
                                        "props": {
                                            "model": "dest_dir",
                                            "label": "目的目录（选历史或直接输入）",
                                            "items": dir_candidates,
                                            "clearable": True,
                                            "persistent-hint": True,
                                            "hint": "媒体库根目录；硬链接时需与监控目录同一挂载卷。",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VSelect",
                                        "props": {
                                            "model": "rename_mode",
                                            "label": "重命名方式",
                                            "items": RENAME_MODE_OPTS,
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
                                        "component": "VTable",
                                        "props": {"density": "comfortable", "hover": True},
                                        "content": [
                                            {
                                                "component": "thead",
                                                "content": [
                                                    {
                                                        "component": "tr",
                                                        "content": [
                                                            {"component": "th", "text": "监控方式"},
                                                            {"component": "th", "text": "监控目录"},
                                                            {"component": "th", "text": "目的目录"},
                                                            {"component": "th", "text": "重命名方式"},
                                                        ],
                                                    }
                                                ],
                                            },
                                            {"component": "tbody", "content": config_rows},
                                        ],
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VExpansionPanels",
                        "props": {"variant": "accordion", "class": "mt-2"},
                        "content": [
                            {
                                "component": "VExpansionPanel",
                                "content": [
                                    {
                                        "component": "VExpansionPanelTitle",
                                        "text": "高级：直接编辑监控目录原始配置",
                                    },
                                    {
                                        "component": "VExpansionPanelText",
                                        "content": [
                                            {
                                                "component": "VTextarea",
                                                "props": {
                                                    "model": "monitor_confs",
                                                    "rows": 5,
                                                    "persistent-hint": True,
                                                    "hint": "每行一条：监控方式#监控目录#目的目录#是否重命名。上方填写的新目录会自动追加到这里；清空即关闭全部监控。",
                                                },
                                            }
                                        ],
                                    },
                                ],
                            }
                        ],
                    },
                    {"component": "VDivider", "props": {"class": "my-4"}},
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {"model": "attachments", "label": "同步附属文件"},
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 9},
                                "content": [
                                    {
                                        "component": "VSelect",
                                        "props": {
                                            "model": "attachment_presets",
                                            "label": "附属文件类型（可多选）",
                                            "items": ATTACHMENT_PRESETS,
                                            "multiple": True,
                                            "chips": True,
                                            "closable-chips": True,
                                            "clearable": True,
                                            "persistent-hint": True,
                                            "hint": "只同步源目录已存在的文件，不生成新文件；未勾选任何类型时不会同步。",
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
                                        "component": "VCombobox",
                                        "props": {
                                            "model": "attachment_extra",
                                            "label": "自定义附属文件规则（可选）",
                                            "multiple": True,
                                            "chips": True,
                                            "clearable": True,
                                            "persistent-hint": True,
                                            "hint": "完整文件名 poster.jpg、通配符 fanart*.jpg、扩展名 srt 三种写法都支持；回车确认每个条目。",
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
                                        "component": "VCombobox",
                                        "props": {
                                            "model": "exclude_keywords",
                                            "label": "排除关键词",
                                            "multiple": True,
                                            "chips": True,
                                            "closable-chips": True,
                                            "clearable": True,
                                            "persistent-hint": True,
                                            "hint": "每个标签是一个正则，命中文件路径即跳过；回车确认每个关键词。",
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
                                            "text": "监控方式“自动”会按挂载类型选择：本地磁盘用系统事件，SMB/NFS 等网络挂载自动改用轮询。",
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
                                            "type": "warning",
                                            "variant": "tonal",
                                            "text": "重命名方式：默认用目录名建子目录、套用自定义识别词并规范化为 SxxExx.mp4；只规范化不改剧名；不改名则按源目录结构原样入库。本插件不生成 NFO 与封面。",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                ]
            }
        ], default_model

    def get_page(self) -> Optional[List[dict]]:
        """返回插件详情页，展示当前监控与入库结果。"""
        if not self._enabled:
            return None
        confs = [
            {
                "component": "VAlert",
                "props": {
                    "type": "info",
                    "variant": "tonal",
                    "text": f"{source_dir} → {dest_dir}（改名：{self._renameconf.get(source_dir, 'smart')}）",
                },
            }
            for source_dir, dest_dir in self._dirconf.items()
        ]
        if not confs:
            confs = [
                {
                    "component": "VAlert",
                    "props": {"type": "warning", "text": "尚未配置有效的监控目录"},
                }
            ]
        return confs

    def stop_service(self) -> None:
        """停止目录监控并清理一次性任务。"""
        for observer in self._observers:
            try:
                observer.stop()
                observer.join(timeout=5)
            except Exception as err:  # noqa: BLE001 - 停止观察器失败仅记录
                logger.warning(f"停止目录监控失败：{err}")
        self._observers = []
        try:
            scheduler.remove_plugin_once_job(self.__class__.__name__, "sync")
            scheduler.remove_plugin_once_job(self.__class__.__name__, "notify")
        except Exception as err:  # noqa: BLE001 - 调度器可能存在但任务已消失
            logger.debug(f"清理一次性任务失败：{err}")

    def sync_all(self) -> None:
        """全量扫描所有监控目录并处理其中的媒体文件。"""
        if not self._dirconf:
            logger.warning("短剧硬链接入库：未配置监控目录，跳过全量同步")
            return
        logger.info("开始全量同步短剧硬链接目录 ...")
        for source_dir in list(self._dirconf.keys()):
            for file_path in SystemUtils.list_files(Path(source_dir), settings.RMT_MEDIAEXT):
                self.handle_file(source_dir=source_dir, event_path=str(file_path))
        logger.info("全量同步短剧硬链接目录完成！")
        self._release_sync_lock()
        if self._notify:
            self.flush_messages()

    def handle_event(self, source_dir: str, event_path: str) -> None:
        """
        处理目录事件产生的文件路径。

        :param source_dir: 事件所属的监控目录
        :param event_path: 事件文件路径
        """
        if any(token in event_path for token in ("/@Recycle", "/#recycle", "/.", "/@eaDir")):
            logger.debug(f"{event_path} 是回收站或隐藏路径，跳过处理")
            return
        if self._exclude_keywords:
            for keyword in self._exclude_keywords.splitlines():
                keyword = keyword.strip()
                if keyword and re.findall(keyword, event_path):
                    logger.info(f"{event_path} 命中排除关键词 {keyword}，跳过处理")
                    return
        if Path(event_path).suffix.lower() not in [ext.lower() for ext in settings.RMT_MEDIAEXT]:
            logger.debug(f"{event_path} 不是媒体文件，跳过处理")
            return
        self.handle_file(source_dir=source_dir, event_path=event_path)

    def handle_file(self, source_dir: str, event_path: str) -> None:
        """
        计算目标路径并执行转移，不进行任何识别或刮削。

        :param source_dir: 监控目录
        :param event_path: 源文件路径
        """
        dest_dir = self._dirconf.get(source_dir)
        if not dest_dir:
            logger.error(f"未配置监控目录 {source_dir} 的目的目录")
            return
        source_file = Path(event_path)
        if not source_file.is_file():
            return
        try:
            rel_path = source_file.relative_to(Path(source_dir))
        except ValueError:
            logger.error(f"{event_path} 不在监控目录 {source_dir} 内，跳过处理")
            return

        title = rel_path.parent.name or Path(source_dir).name
        rename_switch = self._normalize_rename_mode(self._renameconf.get(source_dir, "smart"))
        if rename_switch == "smart":
            matched_title, _ = WordsMatcher().prepare(title)
            title = Path(str(matched_title or "")).name or title
        elif rename_switch == "plain":
            title = title.strip() or Path(source_dir).name
        elif rename_switch == "keep":
            title = str(rel_path.parent) if str(rel_path.parent) not in ("", ".") else title
        else:
            logger.error(f"不支持的重命名方式 {rename_switch}，已跳过 {event_path}")
            return

        file_name = source_file.name
        episode_match = re.search(r"S\d+E\d+", file_name, re.IGNORECASE)
        if episode_match:
            file_name = f"{episode_match.group().upper()}{source_file.suffix.lower()}"

        target_path = Path(dest_dir) / title / file_name
        try:
            if not target_path.is_relative_to(Path(dest_dir)):
                logger.error(f"目标路径 {target_path} 不在目的目录 {dest_dir} 内，拒绝处理 {event_path}")
                return
        except Exception as err:  # noqa: BLE001 - 路径校验失败必须拒绝处理
            logger.error(f"目标路径 {target_path} 校验失败（{err}），拒绝处理 {event_path}")
            return

        if target_path.exists():
            logger.debug(f"目标文件已存在，跳过：{target_path}")
            # 剧集已入库时仍补齐附属文件，便于事后开启“同步附属文件”回填
            self._mirror_attachments(source_file.parent, target_path.parent)
            return
        try:
            target_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as err:
            logger.error(f"创建目标目录失败 {target_path.parent}：{err}")
            return

        retcode, retmsg = self._transfer(source_file, target_path)
        if retcode != 0:
            logger.error(
                f"文件 {event_path} 转移失败（方式：{self._transfer_type}），错误码 {retcode}，目标 {target_path}：{retmsg}"
            )
            return
        logger.info(f"文件 {event_path} 已入库：{target_path}")
        self._mirror_attachments(source_file.parent, target_path.parent)
        self._remember(title, event_path)

    def _ensure_icon(self) -> None:
        """把插件图标同步到前端静态图标目录，保证容器重建后界面图标仍然可用。"""
        icon_name = "shortplaylink.png"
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
                if target_dir.parent.is_dir() is False:
                    continue
                target = target_dir / icon_name
                if target.is_file() and target.stat().st_size == source.stat().st_size:
                    return
                target_dir.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
                logger.info(f"插件图标已同步到前端目录：{target}")
                return
            except Exception as err:  # noqa: BLE001 - 单个候选失败时继续尝试下一个
                logger.debug(f"同步插件图标到 {target_dir} 失败：{err}")

    def _attachment_spec(self) -> Tuple[set, set, List[str]]:
        """
        解析附属文件规则。

        :return: 完整文件名集合、扩展名集合（已带前导点）与通配符模式列表
        """
        names, exts, globs = set(), set(), []
        for raw in re.split(r"[,;\s]+", self._attachment_rules or ""):
            rule = raw.strip().lower()
            if not rule:
                continue
            if "*" in rule or "?" in rule:
                globs.append(rule)
            elif "." in rule:
                names.add(rule)
            else:
                exts.add(f".{rule.lstrip('.')}")
        return names, exts, globs

    def _mirror_attachments(self, source_dir: Path, target_dir: Path) -> None:
        """
        把源目录中已存在的附属文件（封面、NFO、字幕等）同步到目标目录，不生成新文件。

        :param source_dir: 媒体文件所在的源目录
        :param target_dir: 对应的目标剧目录
        """
        if not self._attachments:
            return
        names, exts, globs = self._attachment_spec()
        if not names and not exts and not globs:
            return
        try:
            entries = sorted(source_dir.iterdir())
        except OSError as err:
            logger.warning(f"读取附属文件目录失败 {source_dir}：{err}")
            return
        for item in entries:
            if not item.is_file():
                continue
            lower_name = item.name.lower()
            if (
                lower_name not in names
                and item.suffix.lower() not in exts
                and not any(fnmatch(lower_name, pattern) for pattern in globs)
            ):
                continue
            dest_file = target_dir / item.name
            if dest_file.exists():
                continue
            try:
                dest_file.parent.mkdir(parents=True, exist_ok=True)
                if not dest_file.is_relative_to(target_dir):
                    logger.error(f"附属文件目标路径异常，跳过：{dest_file}")
                    continue
                retcode, retmsg = self._transfer(item, dest_file)
            except OSError as err:
                logger.warning(f"附属文件 {item} 同步失败：{err}")
                continue
            if retcode != 0:
                logger.warning(f"附属文件 {item} 同步失败，错误码 {retcode}：{retmsg}")
                continue
            logger.info(f"附属文件 {item} 已同步：{dest_file}")

    def _transfer(self, source: Path, target: Path) -> Tuple[int, str]:
        """
        按配置的转移方式把源文件转移到目标路径。

        :param source: 源文件路径
        :param target: 目标文件路径
        :return: 错误码与错误信息，0 表示成功
        """
        with self._transfer_lock:
            if self._transfer_type == "link":
                return SystemUtils.link(source, target)
            if self._transfer_type == "softlink":
                return SystemUtils.softlink(source, target)
            if self._transfer_type == "move":
                return SystemUtils.move(source, target)
            return SystemUtils.copy(source, target)

    def _remember(self, title: str, event_path: str) -> None:
        """
        记录入库文件，按延迟发送汇总通知。

        :param title: 剧名
        :param event_path: 已入库的源文件路径
        """
        if not self._notify:
            return
        with self._pending_lock:
            entry = self._pending.setdefault(title, {"files": [], "time": time.time()})
            entry["files"].append(event_path)
            entry["time"] = time.time()
        scheduler.add_plugin_once_job(
            self.__class__.__name__,
            "notify",
            self.flush_messages,
            "短剧硬链接入库通知",
            delay_seconds=max(int(self._interval), 5),
        )

    def flush_messages(self) -> None:
        """发送已经满足延迟条件的入库汇总通知。"""
        if not self._notify:
            return
        now = time.time()
        with self._pending_lock:
            ready = {
                title: entry
                for title, entry in self._pending.items()
                if now - float(entry["time"]) >= int(self._interval)
            }
            for title in ready:
                self._pending.pop(title, None)
        for title, entry in ready.items():
            files = entry.get("files") or []
            if not files:
                continue
            try:
                self.post_message(
                    mtype=MessageType.Organize,
                    title=f"{title} 共{len(files)}集已入库",
                    text="类别：短剧（仅硬链接入库，未刮削）",
                )
            except Exception as err:  # noqa: BLE001 - 通知失败不影响入库
                logger.warning(f"发送入库通知失败：{err}")
