import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

try:
    from cipereusz_premium import analysis
    from cipereusz_premium.archive import Archive, ArchivedMessage
    from cipereusz_premium.bot import CipekBot
    from cipereusz_premium.features.analysis import _analysis_embed
    from cipereusz_premium.config import load_config
    from cipereusz_premium.voicelog import Presence, VoiceLog
except ImportError as exc:
    raise unittest.SkipTest(f"brak zaleznosci: {exc}")

GUILD = 1
START = 1764600000.0


def rows(count: int, guild: int = GUILD) -> list[ArchivedMessage]:
    names = ["Zenobi", "Klakson", "Ola"]
    texts = ["kebab dzis?", "xd", "idziemy na piwo", "nie wiem"]
    return [
        ArchivedMessage(guild * 100000 + i, guild, 5 if i % 3 else 6, i % 3, names[i % 3], START + i * 3700, texts[i % 4])
        for i in range(count)
    ]


class TestQuery(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.archive = Archive(f"{directory.name}/a.sqlite3")
        await self.archive.open()
        self.addAsyncCleanup(self.archive.close)
        await self.archive.add(rows(300) + rows(50, guild=2))
        await self.archive.add_poke(GUILD, "mem", 1, 0)

    def query(self, sql: str):
        return analysis.run_query(self.archive.path, GUILD, {5: "ogolny", 6: "memy"}, sql)

    async def test_view_has_one_server_with_channel_names(self) -> None:
        columns, result = self.query("SELECT kanal, COUNT(*) AS ile FROM wiadomosci GROUP BY kanal ORDER BY ile DESC")
        self.assertEqual(columns, ["kanal", "ile"])
        self.assertEqual(result, [("ogolny", 200), ("memy", 100)])
        _, result = self.query(
            "WITH dni AS (SELECT dzien_tygodnia, COUNT(*) AS ile FROM wiadomosci GROUP BY 1) SELECT SUM(ile) FROM dni"
        )
        self.assertEqual(result, [(300,)])

    async def test_voice_log_says_who_wrote_while_sitting(self) -> None:
        log = VoiceLog(f"{self.archive.path}.voice")
        await log.open()
        self.addAsyncCleanup(log.close)
        guild, start = 3, START + 1000
        # 1 siedzi do 600, potem przechodzi na afk; 2 siedzi na prywatnym; 3 na kanale pozniej ukrytym; 4 nigdzie
        def at(channel: int, user: int, **extra) -> Presence:
            return Presence(user, f"osoba{user}", channel, f"glos{channel}", **extra)
        others = [at(8, 2, public=False), at(9, 3, public=True)]
        for offset in range(0, 601, 100):
            await log.sync(guild, [at(7, 1, public=True), *others], start + offset)
        for offset in range(700, 1001, 100):
            await log.sync(guild, [at(10, 1, public=True, afk=True), *others], start + offset)
        await log.sync(guild, [], start + 1100)
        times = [(1, -500), (4, -400), (1, 50), (1, 300), (1, 800), (1, 5000), (2, 300), (3, 300), (4, 300)]
        await self.archive.add([
            ArchivedMessage(900000 + i, guild, 5, user, f"osoba{user}", start + offset, "gadam na vc")
            for i, (user, offset) in enumerate(times)
        ])
        voice = analysis.Voice(log.path, await log.first(guild), frozenset({9}))

        def query(sql: str, source=voice):
            return analysis.run_query(self.archive.path, guild, {}, sql, source)[1]

        self.assertEqual(
            query("SELECT na_glosowym FROM wiadomosci ORDER BY id"),
            [(None,), (None,), (1,), (1,), (0,), (0,), (0,), (0,), (0,)],
        )
        # wiadomosci sprzed dziennika sie nie licza, a "vc" w tresci nic nie znaczy
        self.assertEqual(query(analysis.VOICE_EXAMPLES[0][1]), [("osoba1", 2, "1 z 4", 25.0)])
        self.assertEqual(query(analysis.VOICE_EXAMPLES[1][1])[0][0], "glos7")
        self.assertEqual(query("SELECT autor, kanal, ROUND(minuty) FROM glosowy"), [("osoba1", "glos7", 12.0)])
        self.assertEqual(query("SELECT COUNT(na_glosowym) FROM wiadomosci", None), [(0,)])
        for sql in ("SELECT * FROM visits", "SELECT * FROM dziennik.visits", "SELECT * FROM dziennik.sqlite_master"):
            with self.assertRaises(analysis.QueryError, msg=sql):
                query(sql)

    async def test_only_reading_messages_is_allowed(self) -> None:
        for sql in (
            "SELECT COUNT(*) FROM messages", "SELECT * FROM pokes", "DELETE FROM wiadomosci",
            "SELECT 1; DROP TABLE messages", "SELECT name FROM sqlite_master", "SELECT load_extension('x')",
        ):
            with self.assertRaises(analysis.QueryError, msg=sql):
                self.query(sql)
        self.assertEqual((await self.archive.summary(GUILD))[0], 300)

    async def test_endless_query_is_stopped_and_rows_are_limited(self) -> None:
        with mock.patch.object(analysis, "TIMEOUT", 0.3):
            with self.assertRaises(analysis.QueryError) as caught:
                self.query("WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n) SELECT COUNT(*) FROM n")
        self.assertIn("za długo", str(caught.exception))
        _, result = self.query("SELECT id FROM wiadomosci")
        self.assertEqual(len(result), analysis.MAX_ROWS)

    async def test_every_example_query_works_on_the_view(self) -> None:
        for question, sql in analysis.EXAMPLES:
            columns, result = self.query(sql)
            self.assertTrue(columns, question)
            self.assertTrue(result or "kebab" in sql or "30" in question, question)

    def test_prompts_get_examples_and_pieces(self) -> None:
        prompt = analysis.SQL_PROMPT.format(schema="x", examples=analysis.examples_text())
        self.assertIn("SELECT godzina", prompt)
        pieces = analysis.pieces_text(["szmulek"], ["memy"], count=40)
        self.assertEqual(len(pieces.splitlines()), 40)
        self.assertTrue(any(line.startswith("- ") and "|" in line for line in pieces.splitlines()))

    def test_table_and_parsing(self) -> None:
        self.assertEqual(analysis.extract_sql("no to:\n```sql\nSELECT 1;\n```"), "SELECT 1")
        self.assertEqual(analysis.format_table(["a", "ile"], [("x", 2)]), "a | ile\n--+----\nx | 2")
        self.assertEqual(
            analysis.parse_questions("1. O której piszemy najwięcej?\n- Który kanał żyje w piątki?\nbez pytajnika", 5),
            ["O której piszemy najwięcej?", "Który kanał żyje w piątki?"],
        )


class TestBotAnalysis(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = {
            "TOKEN_DISCORD": "x", "GROQ_API_KEY": "x", "DATABASE_PATH": f"{directory.name}/db.sqlite3",
            "OPENROUTER_PAID_MODEL": "", "GROQ_FALLBACK_MODEL": "none",
        }
        with mock.patch.dict(os.environ, env):
            self.bot = CipekBot(load_config())
        await self.bot.memory.open()
        await self.bot.archive.open()
        self.addAsyncCleanup(self.bot.memory.close)
        self.addAsyncCleanup(self.bot.archive.close)
        self.addAsyncCleanup(self.bot.llm.client.close)
        await self.bot.archive.add(rows(600))
        self.guild = SimpleNamespace(id=GUILD, text_channels=[SimpleNamespace(id=5, name="ogolny")])
        self.requests: list[dict] = []
        self.answers: list[str] = []
        self.bot.llm.client.chat.completions.create = self._create

    async def _create(self, **kwargs):
        self.requests.append(kwargs)
        message = SimpleNamespace(content=self.answers.pop(0), tool_calls=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=None)

    async def test_bad_query_goes_back_to_model_with_error(self) -> None:
        self.answers = [
            "```sql\nSELECT COUNT(*) FROM messages\n```",
            "```sql\nSELECT kanal, COUNT(*) AS ile FROM wiadomosci GROUP BY kanal ORDER BY ile DESC LIMIT 5\n```",
            "Ogólny wygrywa 400 do 200, memy płaczą w kącie.",
        ]
        result = await self.bot._analyze(self.guild, "Który kanał żyje najbardziej?")
        self.assertIsInstance(result, analysis.Analysis)
        self.assertEqual(result.rows, [("ogolny", 400), ("inny", 200)])
        self.assertIn("nie wolno używać messages", self.requests[1]["messages"][-1]["content"])
        self.assertIn("ogolny | 400", self.requests[2]["messages"][-1]["content"])
        self.assertIn("Tabela wiadomosci", self.requests[0]["messages"][0]["content"])
        self.assertEqual(result.rejected[0][1], "nie wolno używać messages, są tylko tabele z opisu")
        self.assertEqual(analysis.Analysis.from_json(result.to_json()).rejected, result.rejected)
        embed = _analysis_embed(result)
        self.assertIn("2. razem", embed.footer.text)
        self.assertIn("400", embed.description)
        self.assertIn("SELECT kanal", embed.fields[0].value)

    async def test_cut_query_is_not_run_and_gets_more_room(self) -> None:
        # urwane przed WHERE nadal byloby poprawnym SQL, ale z falszywym wynikiem
        self.answers = [
            "```sql\nSELECT COUNT(*) AS ile FROM wiadomosci",
            "```sql\nSELECT COUNT(*) AS ile FROM wiadomosci WHERE dlugosc = 2\n```",
            "Tyle.",
        ]
        result = await self.bot._analyze(self.guild, "Ile razy xd?")
        self.assertEqual(result.rows, [(150,)])
        self.assertEqual(result.rejected, [(
            "SELECT COUNT(*) AS ile FROM wiadomosci", "zapytanie urwane w połowie, napisz dużo krótsze",
        )])
        self.assertGreaterEqual(self.requests[0]["max_tokens"], 1000)

    async def test_missing_data_is_admitted(self) -> None:
        self.answers = ["BRAK DANYCH: nie wiadomo, kto siedział na głosowym."]
        result = await self.bot._analyze(self.guild, "Kto pisze z głosowego?")
        self.assertEqual(result, "nie mam danych, żeby to policzyć: nie wiadomo, kto siedział na głosowym.")
        self.assertIn("nie ma żadnych danych", self.requests[0]["messages"][0]["content"])
        self.assertNotIn("na_glosowym", self.requests[0]["messages"][0]["content"])

    async def test_voice_question_uses_the_log_and_says_since_when(self) -> None:
        await self.bot.voicelog.open()
        self.addAsyncCleanup(self.bot.voicelog.close)
        await self.bot.voicelog.sync(GUILD, [Presence(1, "Klakson", 7, "glosny", public=True)], START)
        self.guild.voice_channels = self.guild.stage_channels = []
        self.guild.unavailable = False
        self.answers = [f"```sql\n{analysis.VOICE_EXAMPLES[0][1]}\n```", "Nikt."]
        result = await self.bot._analyze(self.guild, "Kto pisze z głosowego?")
        self.assertIn("na_glosowym", self.requests[0]["messages"][0]["content"])
        self.assertIn("dopiero od 01.12.2025", self.requests[1]["messages"][-1]["content"])
        self.assertIn("dopiero od 01.12.2025", _analysis_embed(result).footer.text)
        self.assertEqual(analysis.Analysis.from_json(result.to_json()).note, result.note)

    async def test_gives_up_after_three_bad_queries(self) -> None:
        self.answers = ["DELETE FROM wiadomosci"] * 3
        result = await self.bot._analyze(self.guild, "Coś?")
        self.assertIn("nie umiem tego policzyć", result)

    async def test_night_questions_are_counted_and_wait_for_admin(self) -> None:
        self.answers = [
            "O której godzinie piszemy najwięcej?\nKtóry dzień tygodnia jest najcichszy?",
            "SELECT godzina, COUNT(*) AS ile FROM wiadomosci GROUP BY godzina ORDER BY ile DESC LIMIT 3",
            "Najwięcej piszecie o tej i o tej.",
            "SELECT dzien_tygodnia, COUNT(*) AS ile FROM wiadomosci GROUP BY 1 ORDER BY ile LIMIT 1",
            "Najciszej jest w dzień, którego nikt nie lubi.",
        ]
        self.assertEqual(await self.bot._night_analyses(self.guild), 2)
        queued = await self.bot._queued_analyses(GUILD)
        self.assertEqual([item.question for item in queued], [
            "O której godzinie piszemy najwięcej?", "Który dzień tygodnia jest najcichszy?",
        ])
        self.assertEqual(len(queued[0].rows), 3)
        # pytania nie wracaja nastepnej nocy
        self.answers = ["Ile wiadomości ma więcej niż 10 znaków?", "SELECT COUNT(*) AS ile FROM wiadomosci WHERE dlugosc > 10", "Sporo."]
        await self.bot._night_analyses(self.guild)
        self.assertIn("O której godzinie piszemy najwięcej?", self.requests[5]["messages"][0]["content"])
        self.assertEqual(len(await self.bot._queued_analyses(GUILD)), 3)


if __name__ == "__main__":
    unittest.main()
