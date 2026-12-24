import asyncio
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

try:
    from cipereusz_premium.bot import CipekBot
    from cipereusz_premium.config import load_config
    from cipereusz_premium.llm import NoModelError
except ImportError as exc:
    raise unittest.SkipTest(f"brak zaleznosci: {exc}")


class TestNightJobs(unittest.IsolatedAsyncioTestCase):
    """Nocne zadania po awarii: niedokonczone rusza znowu, skonczone sie nie powtarza."""

    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = {"TOKEN_DISCORD": "x", "GROQ_API_KEY": "x", "DATABASE_PATH": f"{directory.name}/db.sqlite3"}
        with mock.patch.dict(os.environ, env):
            self.bot = CipekBot(load_config())
        await self.bot.memory.open()
        await self.bot.archive.open()
        self.addAsyncCleanup(self.bot.memory.close)
        self.addAsyncCleanup(self.bot.archive.close)
        self.addAsyncCleanup(self.bot.llm.client.close)
        self.guild = SimpleNamespace(id=1, text_channels=[])
        self.now = datetime(2026, 12, 24, 3)

    def fake_jobs(self, **effects: object) -> dict[str, mock.AsyncMock]:
        names = ("_refresh_grammar", "_define_words", "_night_prophecy", "_night_analyses")
        jobs = {name: mock.AsyncMock(side_effect=effects.get(name)) for name in names}
        for name, job in jobs.items():
            setattr(self.bot, name, job)
        return jobs

    def counts(self, jobs: dict[str, mock.AsyncMock]) -> list[int]:
        return [job.await_count for job in jobs.values()]

    async def test_restart_resumes_unfinished_jobs(self) -> None:
        # CancelledError: bot gasnie w polowie drugiego zadania
        jobs = self.fake_jobs(_define_words=[asyncio.CancelledError, None, None])
        with self.assertRaises(asyncio.CancelledError):
            await self.bot._night_jobs(self.guild, self.now)
        self.assertEqual(self.counts(jobs), [1, 1, 0, 0])
        await self.bot._night_jobs(self.guild, self.now)
        self.assertEqual(self.counts(jobs), [1, 2, 1, 1])
        await self.bot._night_jobs(self.guild, self.now)
        self.assertEqual(self.counts(jobs), [1, 2, 1, 1])
        await self.bot._night_jobs(self.guild, self.now + timedelta(days=1))
        self.assertEqual(self.counts(jobs), [2, 3, 2, 2])

    async def test_failed_job_does_not_stop_others_and_returns(self) -> None:
        jobs = self.fake_jobs(_refresh_grammar=[RuntimeError("awaria"), None])
        with self.assertLogs("cipereusz_premium", "ERROR"):
            await self.bot._night_jobs(self.guild, self.now)
        self.assertEqual(self.counts(jobs), [1, 1, 1, 1])
        await self.bot._night_jobs(self.guild, self.now)
        self.assertEqual(self.counts(jobs), [2, 1, 1, 1])

    async def test_silent_models_leave_jobs_unfinished(self) -> None:
        rule = SimpleNamespace(describe=lambda: "x → y", pairs=[("x", "y")], uses=3, authors={1, 2})
        entry = SimpleNamespace(word="szmulek", examples=["szmulek"])
        self.bot._words = mock.AsyncMock()
        self.bot._names = mock.AsyncMock(return_value=[])
        self.bot._night_prophecy = mock.AsyncMock()
        self.bot.archive.summary = mock.AsyncMock(return_value=(10**6, 1, 2))
        self.bot.llm.write_script = mock.AsyncMock(side_effect=NoModelError("leza"))
        with (
            mock.patch("cipereusz_premium.words.scribe_rules", return_value=[rule]),
            mock.patch("cipereusz_premium.words.server_words", return_value=[entry]),
            mock.patch("cipereusz_premium.features.slang._rule_id", return_value="x"),
        ):
            await self.bot._night_jobs(self.guild, self.now)
            self.assertEqual(self.bot.llm.write_script.await_count, 3)
            # reguly bez sedziego i tak sa zapisane
            self.assertEqual(len(await self.bot._grammar(1)), 1)
            await self.bot._night_jobs(self.guild, self.now)
            self.assertEqual(self.bot.llm.write_script.await_count, 6)
            self.bot.llm.write_script = mock.AsyncMock(return_value="1. tak")
            await self.bot._night_jobs(self.guild, self.now)
            asked = self.bot.llm.write_script.await_count
            self.assertGreaterEqual(asked, 3)
            await self.bot._night_jobs(self.guild, self.now)
            self.assertEqual(self.bot.llm.write_script.await_count, asked)
        self.assertEqual(self.bot._night_prophecy.await_count, 1)

    async def test_models_dying_after_questions_leave_analyses_unfinished(self) -> None:
        self.bot._analysis_words = mock.AsyncMock(return_value=[])
        self.bot.archive.summary = mock.AsyncMock(return_value=(10**6, 1, 2))
        self.bot.llm.write_script = mock.AsyncMock(side_effect=["Kto pisze najwięcej na czacie?", NoModelError("leza")])
        with self.assertRaises(NoModelError):
            await self.bot._night_analyses(self.guild)
        # niepoliczone pytanie moze wrocic
        self.assertEqual(await self.bot.memory.get_setting("analizy_pytania:1") or "[]", "[]")


if __name__ == "__main__":
    unittest.main()
