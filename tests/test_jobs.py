import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

try:
    from cipereusz_premium.bot import CipekBot
    from cipereusz_premium.config import load_config
    from cipereusz_premium.jobs import Jobs
except ImportError as exc:
    raise unittest.SkipTest(f"brak zaleznosci: {exc}")

from tests.test_bot import GUILD, KLAKSON, ZENOBI


class TestJobs(unittest.TestCase):
    def test_running_finished_and_failed(self) -> None:
        jobs = Jobs()
        with mock.patch("cipereusz_premium.jobs.time.time", side_effect=[100.0, 100.2, 200.0, 260.0, 300.0, 300.1]):
            with jobs.track("pusty przebieg"):
                pass
            with jobs.track("liczy"):
                self.assertEqual(jobs.running(), [("liczy", 200.0)])
            with self.assertRaises(ValueError), jobs.track("psuje sie"):
                raise ValueError
        self.assertEqual(jobs.running(), [])
        self.assertEqual([(job.name, job.seconds, job.error) for job in jobs.done][0], ("liczy", 60.0, ""))
        self.assertEqual((len(jobs.done), jobs.done[-1].error), (2, "ValueError"))


class TestStatus(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = {
            "TOKEN_DISCORD": "x", "GROQ_API_KEY": "x", "DATABASE_PATH": str(Path(directory.name) / "db.sqlite3"),
            "ADMIN_USER_ID": str(ZENOBI.id),
        }
        with mock.patch.dict(os.environ, env):
            self.bot = CipekBot(load_config())
        await self.bot.memory.open()
        self.addAsyncCleanup(self.bot.memory.close)
        await self.bot.archive.open()
        self.addAsyncCleanup(self.bot.archive.close)

    async def run_status(self, author, *, is_app: bool = True) -> list:
        ctx = SimpleNamespace(
            author=author, guild=SimpleNamespace(id=GUILD), is_app=is_app, defer=mock.AsyncMock(), respond=mock.AsyncMock()
        )
        await self.bot.get_command("admin status").callback(ctx)
        return ctx.respond.await_args_list

    async def test_only_admin_and_only_in_private(self) -> None:
        [other] = await self.run_status(KLAKSON)
        self.assertEqual((other.args, other.kwargs), (("nie dla ciebie",), {"ephemeral": True}))
        [public] = await self.run_status(ZENOBI, is_app=False)
        self.assertNotIn("embed", public.kwargs)
        [private] = await self.run_status(ZENOBI)
        self.assertTrue(private.kwargs["ephemeral"])
        self.assertIn("co robię", private.kwargs["embed"].title)

    async def test_shows_running_job_plan_and_stopped_loops(self) -> None:
        self.bot.next_random_ping[GUILD] = datetime(2026, 12, 25, 12, tzinfo=timezone.utc)
        await self.bot.memory.set_setting(f"kod_czeka:{GUILD}", '["kebab", "zenek"]')

        async def sample(_guild_id, **_):
            embed = await self.bot._status_embed(SimpleNamespace(id=GUILD))
            fields.update({field.name: field.value for field in embed.fields})
            return []

        fields: dict[str, str] = {}
        with mock.patch.object(self.bot.memory, "sample_lore", side_effect=sample):
            await self.bot._invent_modules(GUILD)
        self.assertIn("wymyśla pomysły", fields["teraz"])
        self.assertIn("przepowiednia gotowa", fields["w planie"])
        self.assertIn("wiadomości do nauki: 0", fields["w kolejkach"])
        self.assertIn("archiwum: 0", fields["w kolejkach"])
        # petle w tescie nie wystartowaly
        self.assertIn("zaczepki po ciszy", fields["zepsute"])
        embed = await self.bot._status_embed(None)
        self.assertEqual(embed.fields[0].value, "nic, czeka")


if __name__ == "__main__":
    unittest.main()
