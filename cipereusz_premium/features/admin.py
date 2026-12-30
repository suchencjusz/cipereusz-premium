"""Grupa /admin: tu trafiaja wszystkie komendy tylko dla admina bota."""

from __future__ import annotations

import functools
from typing import Any, Awaitable, Callable

import discord
from discord.ext import bridge


class AdminMixin:
    def _register_admin_group(self) -> None:
        # bez invoke_without_command wersja z ! odpalalaby liste przed kazda podkomenda
        @self.bridge_group(name="admin", description="komendy tylko dla admina bota", invoke_without_command=True)
        async def admin(ctx: bridge.BridgeContext) -> None:
            """(admin) komendy tylko dla admina bota"""
            if ctx.author.id != self.config.admin_user_id:
                await ctx.respond("nie dla ciebie", ephemeral=True)
                return
            lines = [f"**/admin {command.name}** {command.help}" for command in self._admin_commands()]
            await ctx.respond(embed=discord.Embed(
                title="admin", description="\n".join(lines)[:4096], color=discord.Color.dark_teal()
            ))

        self._admin_group = admin

    def _admin_commands(self) -> list[Any]:
        return sorted(self._admin_group.ext_variant.commands, key=lambda command: command.name)

    def admin_command(self, *, name: str, server_only: bool = False, **kwargs: Any) -> Callable:
        """Jak bridge_command, tylko komenda laduje w /admin i sama odmawia kazdemu poza adminem.

        Discord miesci w grupie najwyzej 25 komend.
        """
        def decorator(func: Callable[..., Awaitable[None]]) -> Any:
            @functools.wraps(func)
            async def guarded(ctx: bridge.BridgeContext, *args: Any, **options: Any) -> None:
                if ctx.author.id != self.config.admin_user_id:
                    await ctx.respond("nie dla ciebie", ephemeral=True)
                    return
                if server_only and ctx.guild is None:
                    await ctx.respond("to dziala tylko na serwerze", ephemeral=True)
                    return
                await func(ctx, *args, **options)

            return self._admin_group.command(name=name, **kwargs)(guarded)

        return decorator
