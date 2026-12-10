"""Terminal UI formatting helpers for TeleCopy."""

from __future__ import annotations

import os
import sys
from typing import Any

BANNER = r"""
  ______     __     ______
 /_  __/__  / /__  / ____/___  ____  __  __
  / / / _ \/ / _ \/ /   / __ \/ __ \/ / / /
 / / /  __/ /  __/ /___/ /_/ / /_/ / /_/ /
/_/  \___/_/\___/\____/\____/ .___/\__, /
                           /_/    /____/
"""


def _use_color() -> bool:
    """Return True when stdout supports ANSI colors and NO_COLOR is unset."""
    if os.getenv("NO_COLOR"):
        return False
    return hasattr(sys.stdout, "isatty") and sys.stdout.isatty()


def style(text: str, code: str) -> str:
    """Wrap *text* in an ANSI escape code when color output is enabled."""
    if not _use_color():
        return text
    return f"\033[{code}m{text}\033[0m"


def bold(text: str) -> str:
    return style(text, "1")


def dim(text: str) -> str:
    return style(text, "2")


def green(text: str) -> str:
    return style(text, "32")


def red(text: str) -> str:
    return style(text, "31")


def yellow(text: str) -> str:
    return style(text, "33")


def cyan(text: str) -> str:
    return style(text, "36")


def format_duration(seconds: float) -> str:
    """Format elapsed seconds into a human-friendly string (e.g. '2m 15s')."""
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes}m {secs}s"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def format_chat_type(chat_obj: dict[str, Any] | None) -> str:
    """Return a short readable chat type label from a TDLib chat object."""
    if not chat_obj:
        return "Chat"
    ctype = chat_obj.get("type") or {}
    tname = ctype.get("@type", "")
    if tname == "chatTypePrivate":
        return "Private"
    if tname == "chatTypeBasicGroup":
        return "Group"
    if tname == "chatTypeSupergroup":
        return "Channel" if ctype.get("is_channel") else "Supergroup"
    if tname == "chatTypeSecret":
        return "Secret"
    return "Chat"


def render_banner() -> None:
    """Print the startup banner."""
    print(cyan(BANNER.rstrip("\n")))
    print(dim("  Telegram Message Copier & Live Archiver (TDLib)\n"))


def render_menu(
    *,
    connected: bool,
    phone_display: str,
    pair_display: str,
    copied_count: int,
    send_copy: bool,
    batch_size: int,
    copy_delay: float,
    max_flood_wait: int,
) -> None:
    """Print the status dashboard and main menu options."""
    status_badge = green("● Connected") if connected else red("○ Disconnected")
    flood_label = "unlimited" if max_flood_wait == 0 else f"{max_flood_wait}s"
    send_copy_label = "copy (strip header)" if send_copy else "forward (keep header)"

    width = 58
    border = "─" * width
    print(f"\n┌{border}┐")
    print(f"  {bold('TeleCopy')}   {status_badge}")
    print(f"├{border}┤")
    print(f"  Account   : {phone_display}")
    print(f"  Chat Pair : {pair_display} ({copied_count} copied)")
    print(f"  Mode      : {send_copy_label}")
    print(f"  Rate Ctrl : batch={batch_size} | delay={copy_delay}s | max_wait={flood_label}")
    print(f"├{border}┤")
    print("  0. Connect to Telegram")
    print("  1. Set source and destination")
    print("  2. Copy full history")
    print("  3. Live monitoring (auto-forward)")
    print("  4. Copy by date range")
    print("  5. Update API credentials & settings")
    print("  6. Advanced settings")
    print("  7. Exit")
    print(f"└{border}┘")
