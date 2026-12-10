"""Terminal output shared by the command line tools (rich).

Messages never wrap (``soft_wrap``), so they stay grep-able in logs and in the
output an agent reads, and colours are only used on a terminal (rich's own
detection, which also honours ``NO_COLOR``).
"""

from __future__ import annotations

from rich.console import Console
from rich.markup import escape

out = Console(highlight=False, soft_wrap=True)
err = Console(stderr=True, highlight=False, soft_wrap=True)

__all__ = ["out", "err", "escape", "error", "warning", "hint", "success"]


def error(prog: str, message: str) -> None:
    err.print(f"{prog}: [bold red]error:[/] {escape(message)}")


def warning(prog: str, message: str) -> None:
    err.print(f"{prog}: [yellow]warning:[/] {escape(message)}")


def hint(message: str) -> None:
    err.print(f"[dim]hint:[/] {escape(message)}")


def success(message: str) -> None:
    out.print(f"[bold green]✓[/] {message}")
