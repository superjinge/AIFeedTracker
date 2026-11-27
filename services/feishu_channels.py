# -*- coding: utf-8 -*-
"""Notification channel registry (Feishu webhook/app + Telegram).

Goal: keep notification routing clean and configurable.

- A "channel" is a string like:
  - "webhook:<name>"
  - "app:<name>"
  - "telegram:<name>"
  - "telegram:<name>#<thread_id>" (inline Forum Topic override)
- Channel defaults and per-creator overrides support both a single string
  and a list of strings (multi-channel fan-out).
- Supports pure-Telegram environment variable fallback when the channels JSON
  file does not exist.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Union

DEFAULT_CHANNELS_PATH = os.path.join("data", "feishu_channels.json")

ChannelOverride = Optional[Union[str, Sequence[str]]]


@dataclass(frozen=True)
class WebhookConfig:
    url: str
    secret: str = ""


@dataclass(frozen=True)
class ChannelTarget:
    """Resolved channel target ready for dispatch."""

    kind: str  # "webhook" | "app" | "telegram"
    name: str
    channel: str
    config: Any


def _normalize_channel_specs(value: Any) -> List[str]:
    """Normalize str or Sequence[str] into a deduplicated list of channel strings."""
    if value is None:
        return []
    raw_items: List[str] = []
    if isinstance(value, str):
        s = value.strip()
        if s:
            raw_items.append(s)
    elif isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, str):
                s = item.strip()
                if s:
                    raw_items.append(s)

    seen = set()
    result: List[str] = []
    for item in raw_items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _is_placeholder_value(value: str) -> bool:
    s = (value or "").strip()
    if not s:
        return False
    upper = s.upper()
    return "REPLACE_ME" in upper or upper in {
        "YOUR_BOT_TOKEN",
        "YOUR-TELEGRAM-BOT-TOKEN",
    }


def _parse_optional_thread_id(raw: Any, *, strict: bool = False) -> Optional[int]:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        if strict:
            raise ValueError(f"无效的 message_thread_id: {raw!r}")
        return None
    try:
        tid = int(str(raw).strip())
    except (TypeError, ValueError) as exc:
        if strict:
            raise ValueError(f"无效的 message_thread_id: {raw!r}") from exc
        return None
    if tid <= 0:
        if strict:
            raise ValueError(f"message_thread_id 必须为正整数: {raw!r}")
        return None
    return tid


def _build_telegram_target(
    *,
    name: str,
    bot_token: str,
    chat_id: str,
    message_thread_id: Optional[int] = None,
    proxy: Optional[str] = None,
    api_base: Optional[str] = None,
    disable_notification: bool = False,
    secret_header_name: Optional[str] = None,
    secret_header_value: Optional[str] = None,
) -> Any:
    """Build services.telegram.TelegramTarget (lazy import avoids circular imports)."""
    from .telegram import TelegramTarget

    return TelegramTarget(
        name=name,
        bot_token=bot_token,
        chat_id=chat_id,
        message_thread_id=message_thread_id,
        proxy=proxy,
        api_base=api_base,
        disable_notification=disable_notification,
        secret_header_name=secret_header_name,
        secret_header_value=secret_header_value,
    )


class FeishuChannelRegistry:
    """Loads and resolves notification channels (Feishu webhook/app + Telegram)."""

    def __init__(self, raw: Dict[str, Any]):
        self._raw = raw or {}
        self._defaults: Dict[str, List[str]] = {}
        self._webhooks: Dict[str, WebhookConfig] = {}
        self._apps: Dict[str, Dict[str, str]] = {}
        self._telegram: Dict[str, Dict[str, Any]] = {}

        defaults = self._raw.get("defaults")
        if isinstance(defaults, dict):
            for k in ("content", "alert"):
                normalized = _normalize_channel_specs(defaults.get(k))
                if normalized:
                    self._defaults[k] = normalized

        webhooks = self._raw.get("webhooks")
        if isinstance(webhooks, dict):
            for name, cfg in webhooks.items():
                if not name or not isinstance(cfg, dict):
                    continue
                url = str(cfg.get("url") or "").strip()
                if not url:
                    continue
                secret = str(cfg.get("secret") or "").strip()
                self._webhooks[str(name).strip()] = WebhookConfig(
                    url=url, secret=secret
                )

        # apps: optional app-mode configs (loaded when used)
        apps = self._raw.get("apps")
        if isinstance(apps, dict):
            for name, cfg in apps.items():
                if not name or not isinstance(cfg, dict):
                    continue
                app_id = str(cfg.get("app_id") or "").strip()
                app_secret = str(cfg.get("app_secret") or "").strip()
                receive_id = str(cfg.get("receive_id") or "").strip()
                receive_id_type = str(cfg.get("receive_id_type") or "").strip()
                if app_id and app_secret and receive_id and receive_id_type:
                    self._apps[str(name).strip()] = {
                        "app_id": app_id,
                        "app_secret": app_secret,
                        "receive_id": receive_id,
                        "receive_id_type": receive_id_type,
                    }

        # telegram: optional Telegram Bot targets
        telegram = self._raw.get("telegram")
        if isinstance(telegram, dict):
            env_token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
            if _is_placeholder_value(env_token):
                env_token = ""
            for name, cfg in telegram.items():
                if not name or not isinstance(cfg, dict):
                    continue
                raw_token = str(cfg.get("bot_token") or "").strip()
                if _is_placeholder_value(raw_token):
                    continue
                bot_token = raw_token or env_token
                chat_id = str(cfg.get("chat_id") or "").strip()
                if (
                    not bot_token
                    or not chat_id
                    or _is_placeholder_value(bot_token)
                    or _is_placeholder_value(chat_id)
                ):
                    continue
                thread_id = _parse_optional_thread_id(cfg.get("message_thread_id"))
                proxy = str(cfg.get("proxy") or "").strip() or None
                api_base = str(cfg.get("api_base") or "").strip() or None
                disable_notification = bool(cfg.get("disable_notification", False))
                secret_header_name = (
                    str(cfg.get("secret_header_name") or "").strip() or None
                )
                secret_header_value = (
                    str(cfg.get("secret_header_value") or "").strip() or None
                )
                self._telegram[str(name).strip()] = {
                    "bot_token": bot_token,
                    "chat_id": chat_id,
                    "message_thread_id": thread_id,
                    "proxy": proxy,
                    "api_base": api_base,
                    "disable_notification": disable_notification,
                    "secret_header_name": secret_header_name,
                    "secret_header_value": secret_header_value,
                }

    @classmethod
    def load_from_file(cls, path: str) -> "FeishuChannelRegistry":
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            raise ValueError("通道配置文件必须是 JSON object")
        return cls(raw)

    @classmethod
    def _load_from_telegram_env(cls) -> Optional["FeishuChannelRegistry"]:
        """Build an in-memory registry from TELEGRAM_* env vars when no JSON file exists."""
        bot_token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
        chat_id = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()
        if (
            not bot_token
            or not chat_id
            or _is_placeholder_value(bot_token)
            or _is_placeholder_value(chat_id)
        ):
            return None

        default_thread_id = _parse_optional_thread_id(
            os.getenv("TELEGRAM_THREAD_ID"), strict=True
        )
        proxy = (os.getenv("TELEGRAM_PROXY") or "").strip() or None
        api_base = (os.getenv("TELEGRAM_API_BASE_URL") or "").strip() or None
        secret_header_name = (
            os.getenv("TELEGRAM_API_SECRET_HEADER") or ""
        ).strip() or None
        secret_header_value = (
            os.getenv("TELEGRAM_API_SECRET_VALUE") or ""
        ).strip() or None

        telegram_cfg: Dict[str, Dict[str, Any]] = {
            "default": {
                "bot_token": bot_token,
                "chat_id": chat_id,
                "message_thread_id": default_thread_id,
                "proxy": proxy,
                "api_base": api_base,
                "disable_notification": False,
                "secret_header_name": secret_header_name,
                "secret_header_value": secret_header_value,
            }
        }

        alert_chat_id = (os.getenv("TELEGRAM_ALERT_CHAT_ID") or "").strip()
        alert_thread_id = _parse_optional_thread_id(
            os.getenv("TELEGRAM_ALERT_THREAD_ID"), strict=True
        )

        if alert_chat_id or (
            alert_thread_id is not None and alert_thread_id != default_thread_id
        ):
            telegram_cfg["alerts"] = {
                "bot_token": bot_token,
                "chat_id": alert_chat_id or chat_id,
                "message_thread_id": alert_thread_id,
                "proxy": proxy,
                "api_base": api_base,
                "disable_notification": False,
                "secret_header_name": secret_header_name,
                "secret_header_value": secret_header_value,
            }
            alert_default = "telegram:alerts"
        else:
            alert_default = "telegram:default"

        return cls(
            {
                "defaults": {
                    "content": "telegram:default",
                    "alert": alert_default,
                },
                "telegram": telegram_cfg,
            }
        )

    @classmethod
    def load(cls) -> "FeishuChannelRegistry":
        """Load registry from CHANNELS_CONFIG / FEISHU_CHANNELS_CONFIG or Telegram env fallback."""
        path = (
            (os.getenv("CHANNELS_CONFIG") or "").strip()
            or (os.getenv("FEISHU_CHANNELS_CONFIG") or "").strip()
            or DEFAULT_CHANNELS_PATH
        )
        if os.path.exists(path):
            return cls.load_from_file(path)

        env_registry = cls._load_from_telegram_env()
        if env_registry is not None:
            return env_registry

        raise FileNotFoundError(
            f"未找到通道配置文件: {path}（且未配置 TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID）。"
            "请从 data/feishu_channels.json.example 复制并填写，或在 .env 中配置 Telegram 通道。"
        )

    def has_feishu_channels(self) -> bool:
        return bool(self._webhooks or self._apps)

    def has_telegram_channels(self) -> bool:
        return bool(self._telegram)

    def default_channel(self, kind: str) -> Optional[str]:
        channels = self._defaults.get(kind)
        return channels[0] if channels else None

    def default_channels(self, kind: str) -> List[str]:
        return list(self._defaults.get(kind, []))

    def resolve_webhook(self, channel: str) -> Optional[WebhookConfig]:
        channel = (channel or "").strip()
        if not channel.startswith("webhook:"):
            return None
        name = channel.split(":", 1)[1].strip()
        if not name:
            return None
        return self._webhooks.get(name)

    def resolve_app(self, channel: str) -> Optional[Dict[str, str]]:
        channel = (channel or "").strip()
        if not channel.startswith("app:"):
            return None
        name = channel.split(":", 1)[1].strip()
        if not name:
            return None
        return self._apps.get(name)

    def _parse_telegram_spec(self, channel: str) -> tuple[str, Optional[int]]:
        """Parse 'telegram:<name>' or 'telegram:<name>#<thread_id>'."""
        rest = channel.split(":", 1)[1].strip()
        if not rest:
            raise ValueError(f"telegram 通道名称为空: {channel}")
        if "#" in rest:
            base_name, thread_str = rest.split("#", 1)
            base_name = base_name.strip()
            thread_str = thread_str.strip()
            if not base_name:
                raise ValueError(f"telegram 通道名称为空: {channel}")
            if not thread_str:
                raise ValueError(f"telegram 通道 thread_id 为空: {channel}")
            thread_id = _parse_optional_thread_id(thread_str, strict=True)
            return base_name, thread_id
        return rest, None

    def resolve_telegram(self, channel: str) -> Optional[Any]:
        channel = (channel or "").strip()
        if not channel.startswith("telegram:"):
            return None
        try:
            base_name, override_thread_id = self._parse_telegram_spec(channel)
        except ValueError:
            return None
        cfg = self._telegram.get(base_name)
        if not cfg:
            return None
        thread_id = (
            override_thread_id
            if override_thread_id is not None
            else cfg.get("message_thread_id")
        )
        return _build_telegram_target(
            name=base_name,
            bot_token=cfg["bot_token"],
            chat_id=cfg["chat_id"],
            message_thread_id=thread_id,
            proxy=cfg.get("proxy"),
            api_base=cfg.get("api_base"),
            disable_notification=bool(cfg.get("disable_notification", False)),
            secret_header_name=cfg.get("secret_header_name"),
            secret_header_value=cfg.get("secret_header_value"),
        )

    def resolve_target(self, channel: str) -> ChannelTarget:
        spec = (channel or "").strip()
        if not spec:
            raise ValueError("通道名称不能为空")

        if spec.startswith("webhook:"):
            name = spec.split(":", 1)[1].strip()
            wh = self.resolve_webhook(spec)
            if not wh:
                raise ValueError(f"webhook 通道不可用或未定义: {spec}")
            return ChannelTarget(kind="webhook", name=name, channel=spec, config=wh)

        if spec.startswith("app:"):
            name = spec.split(":", 1)[1].strip()
            app_cfg = self.resolve_app(spec)
            if not app_cfg:
                raise ValueError(f"app 通道不可用或未定义: {spec}")
            return ChannelTarget(kind="app", name=name, channel=spec, config=app_cfg)

        if spec.startswith("telegram:"):
            base_name, override_thread_id = self._parse_telegram_spec(spec)
            cfg = self._telegram.get(base_name)
            if not cfg:
                raise ValueError(f"telegram 通道不可用或未定义: {spec}")
            thread_id = (
                override_thread_id
                if override_thread_id is not None
                else cfg.get("message_thread_id")
            )
            tg_target = _build_telegram_target(
                name=base_name,
                bot_token=cfg["bot_token"],
                chat_id=cfg["chat_id"],
                message_thread_id=thread_id,
                proxy=cfg.get("proxy"),
                api_base=cfg.get("api_base"),
                disable_notification=bool(cfg.get("disable_notification", False)),
                secret_header_name=cfg.get("secret_header_name"),
                secret_header_value=cfg.get("secret_header_value"),
            )
            return ChannelTarget(
                kind="telegram", name=base_name, channel=spec, config=tg_target
            )

        raise ValueError(f"不支持的通道类型: {spec}")

    def pick_channels(
        self, kind: str, override: ChannelOverride = None
    ) -> List[ChannelTarget]:
        """返回解析后的全部目标通道列表（支持单字符串或列表扇出）。"""
        specs = _normalize_channel_specs(override)
        if not specs:
            specs = self.default_channels(kind)
        if not specs:
            raise ValueError(f"未配置默认通道 defaults.{kind}")
        return [self.resolve_target(spec) for spec in specs]

    def pick_channel(self, kind: str, override_channel: ChannelOverride = None) -> str:
        """返回最终选择的第一个 channel 字符串（保持向后兼容）。

        会校验通道是否存在（webhook / app / telegram）。
        """
        targets = self.pick_channels(kind, override_channel)
        return targets[0].channel


# 语义别名，便于新代码按多通道视角导入
ChannelRegistry = FeishuChannelRegistry
