import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

try:
    from test_bot import GUILD, KLAKSON, ZENOBI
    from cipereusz_premium.bot import CipekBot
    from cipereusz_premium.config import load_config
except ImportError as exc:
    raise unittest.SkipTest(f"brak zaleznosci: {exc}")


class TestAdmin(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = {
            "TOKEN_DISCORD": "x", "GROQ_API_KEY": "x", "DATABASE_PATH": str(Path(directory.name) / "db.sqlite3"),
            "ADMIN_USER_ID": str(ZENOBI.id),
        }
        with mock.patch.dict(os.environ, env):
            self.bot = CipekBot(load_config())
        self.commands = self.bot._admin_commands()

    @staticmethod
    def context(author, guild=None) -> SimpleNamespace:
        return SimpleNamespace(author=author, guild=guild, is_app=True, defer=mock.AsyncMock(), respond=mock.AsyncMock())

    async def test_every_admin_command_refuses_others(self) -> None:
        self.assertGreater(len(self.commands), 15)
        for command in [self.bot.get_command("admin"), *self.commands]:
            with self.subTest(command=command.name):
                ctx = self.context(KLAKSON, SimpleNamespace(id=GUILD))
                await command.callback(ctx)
                ctx.respond.assert_awaited_once_with("nie dla ciebie", ephemeral=True)
                ctx.defer.assert_not_awaited()

    async def test_server_only_command_needs_server(self) -> None:
        ctx = self.context(ZENOBI)
        await self.bot.get_command("admin pobierz").callback(ctx)
        ctx.respond.assert_awaited_once_with("to dziala tylko na serwerze", ephemeral=True)

    async def test_help_and_bare_group_list_every_command(self) -> None:
        names = [command.name for command in self.commands]
        ctx = self.context(ZENOBI)
        await self.bot.get_command("admin").callback(ctx)
        listed = ctx.respond.await_args.kwargs["embed"].description
        for name in names:
            self.assertIn(f"**/admin {name}** ", listed)
        await self.bot.get_command("pomoc").callback(ctx)
        fields = {field.name: field.value for field in ctx.respond.await_args.kwargs["embed"].fields}
        self.assertEqual(fields["tylko dla admina bota"], f"**/admin** {', '.join(names)}")

    def test_discord_accepts_the_group(self) -> None:
        group = next(c for c in self.bot.pending_application_commands if c.name == "admin").to_dict()
        self.assertEqual(sorted(option["name"] for option in group["options"]), [c.name for c in self.commands])
        self.assertLessEqual(len(group["options"]), 25)
        options = {option["name"]: option.get("options", []) for option in group["options"]}
        self.assertEqual([o["name"] for o in options["analiza"]], ["pytanie", "pokaz", "teraz"])
        self.assertEqual([c["value"] for c in options["tryb"][0]["choices"]], ["auto", "santa", "day", "night"])

    async def test_slash_reaches_the_subcommand_with_options(self) -> None:
        self.bot.memory = SimpleNamespace(forget_entry=mock.AsyncMock(return_value=True))
        group = next(c for c in self.bot.pending_application_commands if c.name == "admin")
        ctx = self.context(ZENOBI, SimpleNamespace(id=GUILD))
        ctx.bot, ctx.command = SimpleNamespace(
            can_run=mock.AsyncMock(return_value=True), _before_invoke=None, _after_invoke=None
        ), group
        ctx.interaction = SimpleNamespace(data={"options": [
            {"name": "zapomnij", "type": 1, "options": [{"name": "co", "type": 3, "value": "7"}]}
        ]})
        await group._invoke(ctx)
        self.bot.memory.forget_entry.assert_awaited_once_with(7)


if __name__ == "__main__":
    unittest.main()
