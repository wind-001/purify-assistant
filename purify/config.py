"""轻量、容错的本地设置持久化。

只保存少量用户偏好（缩放档位、上次位置、全屏避让），写入使用临时文件替换，
配置损坏或没有权限时一律回退到默认值，绝不让启动流程失败。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
from typing import Any


SETTINGS_DIR_ENV = "PURIFY_CONFIG_DIR"
SETTINGS_FILE = "settings.json"


@dataclass
class AppSettings:
    scale: float = 1.0
    x: int | None = None
    y: int | None = None
    auto_hide_fullscreen: bool = True


def _normalise(raw: Any) -> AppSettings:
    """从任意 JSON 值中提取合法字段，非法值逐项丢弃。"""
    defaults = AppSettings()
    if not isinstance(raw, dict):
        return defaults

    scale = raw.get("scale", defaults.scale)
    if not isinstance(scale, (int, float)) or isinstance(scale, bool):
        scale = defaults.scale
    scale = float(scale)
    if not (0.75 <= scale <= 1.5):
        scale = defaults.scale

    x = raw.get("x", defaults.x)
    y = raw.get("y", defaults.y)
    if not isinstance(x, int) or isinstance(x, bool) or not isinstance(y, int) or isinstance(y, bool):
        x, y = defaults.x, defaults.y

    hide = raw.get("auto_hide_fullscreen", defaults.auto_hide_fullscreen)
    if not isinstance(hide, bool):
        hide = defaults.auto_hide_fullscreen

    return AppSettings(scale=scale, x=x, y=y, auto_hide_fullscreen=hide)


class SettingsStore:
    """读写 settings.json；不抛异常给 UI。"""

    def __init__(self, path: Path | None = None):
        if path is None:
            base = os.environ.get(SETTINGS_DIR_ENV)
            root = Path(base) if base else Path(os.environ.get("APPDATA", Path.home())) / "Purify"
            path = root / SETTINGS_FILE
        self.path = Path(path)

    def load(self) -> AppSettings:
        try:
            with self.path.open("r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, ValueError):
            return AppSettings()
        return _normalise(raw)

    def save(self, settings: AppSettings) -> bool:
        """原子写入；成功返回 True，失败静默返回 False（不影响主流程）。"""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            with tmp.open("w", encoding="utf-8") as fh:
                json.dump(asdict(settings), fh, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
            return True
        except OSError:
            return False
