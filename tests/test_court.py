import os
import random
import tempfile
import unittest
import wave
from types import SimpleNamespace
from unittest import mock

try:
    import discord

    from cipereusz_premium import court
    from cipereusz_premium.archive import ArchivedMessage
    from cipereusz_premium.bot import CipekBot
    from cipereusz_premium.config import load_config
    from cipereusz_premium.features.court import VoteView
except ImportError as exc:
    raise unittest.SkipTest(f"brak zaleznosci: {exc}")

from tests.test_bot import GUILD, FakeChannel

ZENOBI, KLAKSON = 10, 20
SCRIPT = """
## SĘDZIA
Otwieram rozprawę.
## **PROKURATOR**
To hańba. Sam powiedział „zjadłem wam wszystkim obiad”. Patrzcie na to.
DOWÓD 1
## OBROŃCA:
Mój klient jest czysty.
**DOWÓD nr 2**
Widzicie? Pisał "pizza to podstawa" i miał rację.
DOWÓD 2
DOWÓD 77
## WINNY
Sąd skazuje na tydzień bez memów.
## NIEWINNY
Sąd uniewinnia, a oskarżyciel to pała.
"""


def row(number: int, author_id: int, content: str, channel: int = 5) -> ArchivedMessage:
    name = {ZENOBI: "Zenobi", KLAKSON: "Klakson"}[author_id]
    return ArchivedMessage(number, GUILD, channel, author_id, name, 1_790_000_000 + number, content)


EVIDENCE = [row(1, ZENOBI, "ukradłem pizzę z lodówki"), row(2, KLAKSON, "Zenobi mówi że pizza to podstawa")]


class TestCourt(unittest.TestCase):
    def test_evidence_is_about_the_accused_and_the_charge(self) -> None:
        rows = [row(n, ZENOBI, f"gadanie o pogodzie numer {n}") for n in range(3, 60)]
        rows += [*EVIDENCE, row(70, KLAKSON, "ktoś mi zabrał pizzę dzisiaj"), row(71, ZENOBI, "xd"), row(72, ZENOBI, "/sad osoba pizza zarzut")]
        found = court.pick_evidence(rows, ZENOBI, "Zenobi", "kradzież pizzy", random.Random(1))
        self.assertEqual(found[0].id, 1)
        self.assertIn(2, [m.id for m in found])
        self.assertFalse({70, 71, 72} & {m.id for m in found})
        self.assertLessEqual(len(found), 19)

    def test_quotes_come_only_from_the_archive(self) -> None:
        trial = court.parse_trial(SCRIPT, EVIDENCE, "kradzież pizzy")
        self.assertEqual([s.text for s in trial.segments], [
            "Otwieram rozprawę.",
            "To hańba. Patrzcie na to.",
            "Dowód numer 1. Zenobi: ukradłem pizzę z lodówki",
            "Mój klient jest czysty.",
            "Dowód numer 2. Klakson: Zenobi mówi że pizza to podstawa",
            'Widzicie? Pisał "pizza to podstawa" i miał rację.',
        ])
        self.assertEqual({index: m.id for index, m in trial.evidence.items()}, {2: 1, 4: 2})
        self.assertEqual(len({s.voice for s in trial.segments}), 4)

    def test_false_quotes_with_odd_endings(self) -> None:
        for text, left in (
            ("Mówił „zabiję kota.” To straszne.", "To straszne."),
            ("Dobrze. Mówił «zabiję kota», a potem spał", "Dobrze."),
            ("„To nie ja!” krzyczał. Kłamał.", "Kłamał."),
            ("To taki „znawca”.", "To taki „znawca”."),
            ("Zarzut „kradzież pizzy” jest jasny.", "Zarzut „kradzież pizzy” jest jasny."),
        ):
            with self.subTest(text=text):
                self.assertEqual(court.drop_false_quotes(text, ["kradzież pizzy"]), left)

    def test_headings_in_any_shape(self) -> None:
        def script(heading: str, gap: str = "\n", guilty: str = "WINNY") -> str:
            parts = (("SĘDZIA", "Otwieram."), ("PROKURATOR", "Prokurator nie kłamie. DOWÓD 1"), ("OBROŃCA", "Winny jest kebab.\nDOWÓD 2: treść"),
                     (guilty, "Kara."), (guilty.replace("WINNY", "NIEWINNY"), "Wolność."))
            return "\n".join(heading.format(name) + gap + text for name, text in parts)

        for text in (
            script("## {}"), script("{}:", " "), script("**{}:**", " "), script("## {}: ", ""), script("**{}**: ", ""),
            script("## {} (wściekle)"), script("### 2. {}"), script("[{}]"), script("{} - ", ""),
            script("## {}", guilty="WYROK: WINNY"), script("## {}", guilty="SĘDZIA (WINNY)"), script("{}:", " ", "WYROK WINNY"),
            script("{}").replace("OBROŃCA", "OBRONA").replace("SĘDZIA", "sędzina"),
        ):
            with self.subTest(text=text):
                trial = court.parse_trial(text, EVIDENCE, "x")
                self.assertEqual([s.text for s in trial.segments if "Dowód" not in s.text],
                                 ["Otwieram.", "Prokurator nie kłamie.", "Winny jest kebab."])
                self.assertEqual([m.id for m in trial.evidence.values()], [1, 2])
                self.assertEqual(trial.verdicts, {"winny": "Kara.", "niewinny": "Wolność."})

    def test_incomplete_script_and_missing_evidence(self) -> None:
        self.assertIsNone(court.parse_trial("przykro mi, nie mogę", EVIDENCE, "x"))
        spare = court.parse_trial("przykro mi, nie mogę", EVIDENCE, "x", spare=True)
        self.assertEqual((len(spare.segments), len(spare.evidence), len(spare.verdicts)), (3, 1, 2))
        # model urwal na limicie tokenow: rozprawa zostaje, wyrok jest gotowy
        cut = court.parse_trial(SCRIPT.split("## WINNY")[0], EVIDENCE, "x")
        self.assertTrue(all(cut.verdicts.values()))
        bare = "\n".join(line for line in SCRIPT.splitlines() if "DOW" not in line)
        self.assertEqual(list(court.parse_trial(bare, EVIDENCE, "x").evidence.values()), [EVIDENCE[0]])

    def test_prompt_fits_the_groq_limit(self) -> None:
        rows = [row(n, ZENOBI, f"słowo{n} " + "bardzo długa wiadomość " * 60) for n in range(40)]
        rows += [row(100 + n, KLAKSON, f"Zenobi{n} Zenobi " + "gada głupoty " * 90) for n in range(40)]
        found = court.pick_evidence(rows, ZENOBI, "Zenobi", "gada", random.Random(1))
        prompt = court.COURT_PERSONA + court.court_prompt("Klakson", "Zenobi", "x" * court.CHARGE_MAX, found)
        # po polsku token to co najmniej 2 znaki, a limit 7000 obejmuje tez odpowiedz (1500 + 400 zapasu)
        self.assertLess(len(prompt) / 2, 5100)

    def test_gavel(self) -> None:
        with tempfile.NamedTemporaryFile(suffix=".wav") as file:
            court.write_gavel(file.name)
            with wave.open(file.name) as wav:
                self.assertGreater(wav.getnframes() / wav.getframerate(), 1)


class CourtChannel(FakeChannel):
    """Zapamietuje widok i glosuje, gdy tylko pojawia sie przyciski."""

    votes: dict = {}

    async def send(self, content: str = "", embeds: object = (), view: VoteView | None = None, allowed_mentions=None):
        await super().send(content, embeds=embeds)
        if view is not None:
            self.view = view
            view.votes.update(self.votes)
        self.message = SimpleNamespace(edit=mock.AsyncMock())
        return self.message


class TestTrial(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = {"TOKEN_DISCORD": "x", "GROQ_API_KEY": "x", "DATABASE_PATH": f"{directory.name}/db.sqlite3"}
        with mock.patch.dict(os.environ, env):
            self.bot = CipekBot(load_config())
        await self.bot.archive.open()
        self.addAsyncCleanup(self.bot.archive.close)
        self.addAsyncCleanup(self.bot.llm.client.close)
        self.bot.llm.write_script = mock.AsyncMock(return_value=SCRIPT)
        self.bot.tts.load_extra = mock.AsyncMock()
        self.channel = CourtChannel(5)
        self.channel.guild.get_channel_or_thread = lambda _id: None
        self.accuser = SimpleNamespace(id=KLAKSON, display_name="Klakson", bot=False, voice=None)
        self.accused = SimpleNamespace(id=ZENOBI, display_name="Zenobi", bot=False, mention="<@10>")
        self.said: list[str] = []
        patcher = mock.patch("cipereusz_premium.features.court.asyncio.sleep", mock.AsyncMock())
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    async def hold(self, **votes: str) -> None:
        async def say(text: str) -> None:
            self.said.append(text)

        self.channel.votes = {int(key[1:]): vote for key, vote in votes.items()}
        await self.bot.hold_trial(self.channel.guild, self.channel, self.accuser, self.accused, "kradzież\npizzy", say)

    async def test_trial_with_voice_and_verdict(self) -> None:
        await self.bot.archive.add([*EVIDENCE, row(3, ZENOBI, "tajna pizza prywatna", channel=66)])
        session = SimpleNamespace(channel=self.channel, broadcast=mock.AsyncMock(return_value=True))
        self.bot.voice_sessions[GUILD] = session
        await self.hold(u1="winny", u2="winny", u3="niewinny")

        prompt = self.bot.llm.write_script.await_args.args[1]
        self.assertIn("ukradłem pizzę", prompt)
        self.assertNotIn("tajna", prompt)
        trial, verdict = self.channel.embeds
        self.assertIn(f"https://discord.com/channels/{GUILD}/5/1", trial.fields[2].value)
        self.assertLess(len(trial), 6000)
        self.assertEqual(verdict.title, "⛓️ winny")
        self.assertIn("tydzień bez memów", verdict.description)
        self.assertEqual(verdict.footer.text, "głosy: winny 2, niewinny 1")
        spoken = [[s.text for s in call.args[0]] for call in session.broadcast.await_args_list]
        self.assertEqual((len(spoken[0]), spoken[1]), (6, ["Sąd skazuje na tydzień bez memów."]))
        self.sleep.assert_awaited_once_with(45)
        self.assertTrue(self.channel.view.is_finished())
        self.assertEqual(self.bot._radio_on, set())

    async def test_text_only_and_tie_means_innocent(self) -> None:
        await self.bot.archive.add(EVIDENCE)
        await self.hold(u1="winny", u2="niewinny")
        self.assertIn("tylko na piśmie", self.said[0])
        self.assertEqual(self.channel.embeds[1].title, "🕊️ niewinny")
        self.assertIn("remis", self.channel.embeds[1].footer.text)
        self.sleep.assert_awaited_once_with(120)

    async def test_evidence_must_be_visible_on_voice_too(self) -> None:
        await self.bot.archive.add(EVIDENCE)
        voice = SimpleNamespace(id=7, guild=self.channel.guild)
        self.accuser.voice = SimpleNamespace(channel=voice)
        self.bot._join_voice = mock.AsyncMock()
        await self.hold()
        self.assertIn("brak dowodów", self.said[0])
        self.bot._join_voice.assert_not_awaited()
        self.bot.llm.write_script.assert_not_awaited()

    async def test_refusals(self) -> None:
        self.bot._radio_on.add(GUILD)
        await self.hold()
        self.assertIn("sala zajęta", self.said[-1])
        self.assertEqual(self.bot._radio_on, {GUILD})
        self.bot._radio_on.clear()
        self.accused.bot = True
        await self.hold()
        self.assertIn("immunitet", self.said[-1])

    async def test_trial_happens_even_when_the_model_refuses(self) -> None:
        await self.bot.archive.add(EVIDENCE)
        write = self.bot.llm.write_script = mock.AsyncMock(side_effect=["nie mogę", SCRIPT])
        await self.hold()
        self.assertEqual((write.await_count, len(self.channel.embeds[0].fields)), (2, 6))
        for second in ("nie mogę", TimeoutError()):
            self.channel.embeds.clear()
            write = self.bot.llm.write_script = mock.AsyncMock(side_effect=["nie mogę", second])
            await self.hold()
            self.assertEqual((write.await_count, len(self.channel.embeds)), (2, 2))

    async def test_votes(self) -> None:
        view = VoteView(ZENOBI)

        async def click(user: int, button: discord.ui.Button) -> SimpleNamespace:
            response = SimpleNamespace(send_message=mock.AsyncMock(), edit_message=mock.AsyncMock())
            await button.callback(SimpleNamespace(user=SimpleNamespace(id=user), response=response))
            return response

        (await click(ZENOBI, view.innocent)).send_message.assert_awaited_once()
        await click(1, view.guilty)
        await click(1, view.innocent)
        await click(2, view.guilty)
        self.assertEqual((view.score, view.guilty.label), ((1, 1), "winny (1)"))
        view.finish()
        await click(3, view.guilty)
        self.assertEqual(view.score, (1, 1))
        self.assertTrue(view.guilty.disabled)


if __name__ == "__main__":
    unittest.main()
