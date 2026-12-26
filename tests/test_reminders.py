import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

from cipereusz_premium.features.reminders import REMINDER_TOOLS
from cipereusz_premium.reminders import BadWhen, When, parse_when

try:
    import discord

    from cipereusz_premium.bot import CipekBot
    from cipereusz_premium.config import load_config
    from cipereusz_premium.features.common import _BUSY_REPLY
    from cipereusz_premium.llm import NoModelError
    from tests.test_bot import BOT, GUILD, KLAKSON, ZENOBI, FakeChannel, make_message
except ImportError as exc:
    raise unittest.SkipTest(f"brak zaleznosci: {exc}")

WARSAW = ZoneInfo("Europe/Warsaw")
# piatek
NOW = datetime(2026, 12, 25, 12, 0, tzinfo=WARSAW)


class TestParseWhen(unittest.TestCase):
    def test_moments(self) -> None:
        cases = {
            "za 15min": (2026, 12, 25, 12, 15),
            "15 min": (2026, 12, 25, 12, 15),
            "za 1h30min": (2026, 12, 25, 13, 30),
            "za 2 godziny i 5 minut": (2026, 12, 25, 14, 5),
            "za godzinę": (2026, 12, 25, 13, 0),
            "za pół godziny": (2026, 12, 25, 12, 30),
            "za półtorej godziny": (2026, 12, 25, 13, 30),
            "za 1,5h": (2026, 12, 25, 13, 30),
            "za 3 dni": (2026, 12, 28, 12, 0),
            "za trzy dni o 18:00": (2026, 12, 28, 18, 0),
            "za tydzień": (2027, 1, 1, 12, 0),
            "za 2 miesiące": (2027, 2, 25, 12, 0),
            "za rok": (2027, 12, 25, 12, 0),
            "o 18": (2026, 12, 25, 18, 0),
            "o 18.05": (2026, 12, 25, 18, 5),
            "10:30": (2026, 12, 26, 10, 30),
            "dziś 20:00": (2026, 12, 25, 20, 0),
            "jutro o 7": (2026, 12, 26, 7, 0),
            "pojutrze": (2026, 12, 27, 9, 0),
            "w piątek o 20": (2026, 12, 25, 20, 0),
            "w piątek o 10": (2027, 1, 1, 10, 0),
            "w środę 18:00": (2026, 12, 30, 18, 0),
            "31.12 23:59": (2026, 12, 31, 23, 59),
            "24.12": (2027, 12, 24, 9, 0),
            "24.12.2027 18:00": (2027, 12, 24, 18, 0),
            "3 stycznia o 15": (2027, 1, 3, 15, 0),
            "2026-12-30 18:00": (2026, 12, 30, 18, 0),
            "2026-12-30T18:00": (2026, 12, 30, 18, 0),
            "spinguj @Klakson za 15 min o kebabie": (2026, 12, 25, 12, 15),
            "za kwadrans": (2026, 12, 25, 12, 15),
            "za jakieś 20 min": (2026, 12, 25, 12, 20),
            "o osiemnastej": (2026, 12, 25, 18, 0),
            "jutro o dwudziestej pierwszej 30": (2026, 12, 26, 21, 30),
            "o 8 wieczorem": (2026, 12, 25, 20, 0),
            "jutro rano": (2026, 12, 26, 8, 0),
            "5 stycznia na 16": (2027, 1, 5, 16, 0),
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(parse_when(text, NOW), When(at=datetime(*expected, tzinfo=WARSAW)))

    def test_people(self) -> None:
        for text, people in {"4 osoby": 4, "kiedy na kanale są 4 osoby": 4, "jak będzie pięć osób": 5, "10 ludzi": 10, "jak będzie nas 5": 5}.items():
            with self.subTest(text=text):
                self.assertEqual(parse_when(text, NOW), When(people=people))

    def test_nonsense_is_refused(self) -> None:
        cases = (
            "", "kiedyś", "wczoraj", "dziś 10:00", "24.12.2020", "32.13", "30.02.2027", "o 25", "za 0 min", "za 100 lat",
            "za 99999999999999 dni", "codziennie o 18:00", "co 15 minut", "0 osób", "400 osób",
            "jutro o 18 jak będą 4 osoby", "za 5 minut o 18:00",
        )
        for text in cases:
            with self.subTest(text=text), self.assertRaises(BadWhen):
                parse_when(text, NOW)

    def test_clock_change(self) -> None:
        before = datetime(2027, 3, 27, 18, 0, tzinfo=WARSAW)
        day = parse_when("za 1 dzień", before).at
        self.assertEqual((day.day, day.hour), (28, 18))
        self.assertEqual(parse_when("za 24h", before).at.timestamp() - before.timestamp(), 24 * 3600)


class Room(FakeChannel):
    def __init__(self, channel_id: int) -> None:
        super().__init__(channel_id)
        self.mentions: list = []
        self.error: Exception | None = None

    async def send(self, content: str = "", file: object = None, embeds: object = (), allowed_mentions=None) -> None:
        if self.error is not None:
            raise self.error
        await super().send(content, file, embeds)
        self.mentions.append(allowed_mentions)


def http_error(kind: type, status: int) -> Exception:
    return kind(SimpleNamespace(status=status, reason="x"), "x")


class TestReminders(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = {
            "TOKEN_DISCORD": "x", "GROQ_API_KEY": "x", "DATABASE_PATH": f"{directory.name}/db.sqlite3",
            "RANDOM_REPLY_CHANCE": "0", "IMAGE_REPLY_CHANCE": "0", "MEME_REPLY_CHANCE": "0",
            "OPENROUTER_PAID_MODEL": "", "GROQ_FALLBACK_MODEL": "none",
        }
        with mock.patch.dict(os.environ, env):
            self.bot = CipekBot(load_config())
        user = SimpleNamespace(**vars(BOT), mentioned_in=lambda m: any(u.id == BOT.id for u in m.mentions))
        self.channel = Room(5)
        for patcher in (
            mock.patch.object(CipekBot, "user", new=user),
            mock.patch.object(self.bot, "get_channel", side_effect=lambda i: self.channel if i == 5 else None),
            mock.patch.object(self.bot, "_visible_from", return_value=True),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        await self.bot.memory.open()
        self.addAsyncCleanup(self.bot.memory.close)
        self.addAsyncCleanup(self.bot.llm.client.close)
        self.voice = SimpleNamespace(id=7, mention="<#7>", voice_states={})
        self.afk = SimpleNamespace(id=8, mention="<#8>", voice_states=dict.fromkeys(range(100, 120)))
        self.guild = SimpleNamespace(
            id=GUILD, voice_channels=[self.afk, self.voice], afk_channel=self.afk,
            get_member=lambda i: BOT if i == BOT.id else None,
        )

    async def add(self, when: str = "za 15min", text: str = "herbata", user: int = 20, channel: int = 5):
        return await self.bot._add_reminder(GUILD, channel, 10, user, when, text)

    async def fire(self, after: timedelta = timedelta()) -> list[str]:
        with mock.patch("cipereusz_premium.features.reminders._now", return_value=datetime.now(timezone.utc) + after):
            await self.bot._fire_reminders(self.guild)
        sent, self.channel.sent = self.channel.sent, []
        return sent

    async def left(self) -> int:
        return len(await self.bot.memory.get_reminders(GUILD))

    async def test_pings_once_when_the_time_comes(self) -> None:
        await self.add()
        self.assertEqual(await self.fire(timedelta(minutes=14)), [])
        self.assertEqual(await self.fire(timedelta(minutes=16)), ["<@20> ⏰ herbata\nod <@10>"])
        self.assertEqual(await self.fire(timedelta(minutes=16)), [])
        self.assertEqual(await self.left(), 0)

    async def test_only_the_chosen_person_can_be_pinged(self) -> None:
        await self.add(text="@everyone <@30> wstawać")
        await self.fire(timedelta(hours=1))
        allowed = self.channel.mentions[0].to_dict()
        self.assertEqual((allowed["parse"], [int(i) for i in allowed["users"]]), ([], [20]))

    async def test_survives_restart_and_admits_being_late(self) -> None:
        await self.add(user=10)
        await self.bot.memory.close()
        await self.bot.memory.open()
        sent = await self.fire(timedelta(hours=2))
        self.assertIn("spóźnione, miało być <t:", sent[0])
        self.assertNotIn("od <@10>", sent[0])

    async def test_waits_for_people_without_bots_and_afk(self) -> None:
        await self.add("4 osoby")
        self.voice.voice_states = dict.fromkeys([1, 2, 3, BOT.id])
        self.assertEqual(await self.fire(), [])
        self.voice.voice_states = dict.fromkeys([1, 2, 3, 4, BOT.id])
        self.assertEqual(await self.fire(), ["<@20> ⏰ herbata\nna <#7> jest już 4 osoby\nod <@10>"])
        self.assertEqual(await self.fire(), [])

    async def test_private_voice_channel_is_not_named(self) -> None:
        await self.add("1 osoba")
        self.voice.voice_states = {1: None}
        with mock.patch.object(self.bot, "_visible_from", return_value=False):
            self.assertNotIn("<#7>", (await self.fire())[0])

    async def test_outage_is_retried_but_lost_channel_is_not(self) -> None:
        await self.add()
        self.channel.error = http_error(discord.HTTPException, 503)
        with self.assertLogs("cipereusz_premium.features.reminders", "ERROR"):
            await self.fire(timedelta(hours=1))
        self.assertEqual(await self.left(), 1)
        self.channel.error = http_error(discord.Forbidden, 403)
        await self.fire(timedelta(hours=1))
        self.assertEqual(await self.left(), 0)

    async def test_limit_and_forgetting(self) -> None:
        for _ in range(25):
            await self.add()
        with self.assertRaises(BadWhen):
            await self.add()
        await self.bot.memory.forget_user("20")
        self.assertEqual(await self.left(), 0)

    async def chat(self, text: str, *answers, mentions=(BOT,)) -> str:
        queue = list(answers)

        async def create(**kwargs):
            answer = queue.pop(0)
            if isinstance(answer, Exception):
                raise answer
            calls = None
            if isinstance(answer, tuple):
                calls = [SimpleNamespace(id="1", function=SimpleNamespace(name=answer[0], arguments=answer[1]))]
                answer = ""
            message = SimpleNamespace(content=answer, tool_calls=calls)
            return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=None)

        self.bot.llm.client.chat.completions.create = create
        await self.bot.on_message(make_message(1, ZENOBI, text, self.channel, mentions=list(mentions)))
        return self.channel.sent.pop()

    async def test_plain_request_in_chat(self) -> None:
        reply = await self.chat(
            "spinguj @Klakson za 15min o herbacie",
            ("przypomnij", '{"kiedy":"za 15min","kogo":"@Klakson","co":"herbata"}'), "Dobra.", mentions=(BOT, KLAKSON),
        )
        self.assertRegex(reply, r"^Dobra\.\n⏰ Klakson dostanie ping <t:\d+:f> \(<t:\d+:R>\)$")
        saved = (await self.bot.memory.get_reminders(GUILD))[0]
        self.assertEqual((saved.author_id, saved.user_id, saved.text), (10, 20, "herbata"))
        # potwierdzenie nie uczy modelu zmyslac nastepnych
        self.assertEqual(self.bot._turn_text(make_message(2, BOT, reply, self.channel)), "Dobra.")

    async def test_unknown_person_saves_nothing(self) -> None:
        reply = await self.chat(
            "przypomnij zenkowi za 15min", ("przypomnij", '{"kiedy":"za 15min","kogo":"zenek"}'), "a kto to",
        )
        self.assertIn("nic nie zapisałem", reply)
        self.assertEqual(await self.left(), 0)

    async def test_empty_promise_is_kept_by_the_code(self) -> None:
        cases = (
            ("ej przypomij mi za 15min o praniu", (BOT,), 10, None),
            ("za pół godziny pingnij @Klakson że gramy", (BOT, KLAKSON), 20, None),
            ("jak będą 4 osoby na głosowym to mnie zawołaj", (BOT,), 10, 4),
            ("przypomnij mi żebym za 15 min napisał do @Klakson", (BOT, KLAKSON), 10, None),
            ("przypomnij Klaksonowi za 15min", (BOT,), 20, None),
        )
        self.bot.recent_participants[GUILD].append(("20", "Klakson"))
        for text, mentions, user_id, people in cases:
            with self.subTest(text=text):
                reply = await self.chat(f"@{BOT.display_name} {text}", "jasne", mentions=mentions)
                saved, = await self.bot.memory.get_reminders(GUILD)
                self.assertEqual((saved.user_id, saved.people, saved.text), (user_id, people, text))
                self.assertIn("ping", reply)
                await self.bot.memory.delete_reminder(saved.id)

    async def test_request_wins_over_the_event_time(self) -> None:
        await self.chat("jutro o 18 bilard, przypomnij mi o 17:30", "jasne")
        due = datetime.fromtimestamp((await self.bot.memory.get_reminders(GUILD))[0].due_at, WARSAW)
        self.assertEqual((due.hour, due.minute, due.date() - datetime.now(WARSAW).date()), (17, 30, timedelta(days=1)))

    async def test_model_garbles_the_term(self) -> None:
        await self.chat("przypomnij mi za 15min", ("przypomnij", '{"kiedy":"niedługo"}'), "jasne")
        self.assertEqual(await self.left(), 1)

    async def test_ordinary_talk_saves_nothing(self) -> None:
        for text in ("przypomnij co mówił Klakson w piątek", "przypominasz mi wujka", "jutro o 18 gramy", "były wczoraj 4 osoby"):
            with self.subTest(text=text):
                self.assertEqual(await self.chat(text, "nie wiem"), "nie wiem")
        self.assertEqual(await self.left(), 0)

    async def test_saved_reminder_is_confirmed_even_when_the_model_dies(self) -> None:
        async def reply(**_kwargs):
            await self.bot.tools.call("przypomnij", {"kiedy": "za 15min"})
            raise NoModelError("x")

        with mock.patch.object(self.bot.llm, "generate_reply", reply):
            sent = await self.chat("przypomnij mi za 15min")
        self.assertRegex(sent, r"^⏰ dostaniesz ping")
        self.assertNotIn(_BUSY_REPLY, sent)

    async def test_list_and_delete_in_chat(self) -> None:
        await self.add()
        await self.bot._add_reminder(GUILD, 5, 77, 78, "4 osoby", "cudze")
        listed = await self.chat("jakie mam przypomnienia", ("lista_przypomnien", "{}"), "masz")
        self.assertRegex(listed, r"^masz\n⏰ nr 1: ktoś, <t:\d+:f> \(<t:\d+:R>\), herbata$")
        refused = await self.chat("skasuj przypomnienie 2", ("lista_przypomnien", '{"usun":2}'), "nie twoje")
        self.assertNotIn("skasowane", refused)
        self.assertEqual(await self.left(), 2)
        deleted = await self.chat(
            "skasuj przypomnienie o herbacie", ("lista_przypomnien", "{}"), ("lista_przypomnien", '{"usun":1}'), "poszło",
        )
        self.assertEqual((deleted, await self.left()), ("poszło\n⏰ skasowane przypomnienie nr 1", 1))

    async def test_list_and_delete_when_the_model_only_talks(self) -> None:
        await self.add()
        self.assertIn("⏰ nr 1: ", await self.chat("pokaż moje przypomnienia", "no masz"))
        self.assertIn("kasuję po numerze", await self.chat("usuń przypomnienie o herbacie", "spoko"))
        self.assertIn("⏰ nr 1: ", await self.chat("usuń przypomnienie 7", "spoko"))
        self.assertEqual(await self.left(), 1)
        self.assertEqual(await self.chat("usuń przypomnienie 1", "spoko"), "spoko\n⏰ skasowane przypomnienie nr 1")
        self.assertEqual(await self.left(), 0)

    async def test_list_hides_reminders_from_private_channels(self) -> None:
        await self.add(channel=6, text="tajne")
        with mock.patch.object(self.bot, "_can_show_from", side_effect=lambda source, channel: source == channel.id):
            listed = await self.chat("jakie mam przypomnienia", ("lista_przypomnien", "{}"), "pusto")
        self.assertEqual(listed, "pusto\n⏰ nie masz tu żadnych przypomnień")

    async def test_works_only_after_a_ping(self) -> None:
        for mentioned, expected in (({BOT.id: BOT.display_name}, REMINDER_TOOLS), ({}, set())):
            generate = mock.AsyncMock(return_value="ok")
            with self.subTest(mentioned=mentioned), mock.patch.object(self.bot.llm, "generate_reply", generate):
                draft = await self.bot._compose(
                    self.channel, GUILD, target_id=10, target_name="Zenobi", prompt="x",
                    message_text="przypomnij mi za 15min", topic="przypomnij mi za 15min", mentioned=mentioned,
                )
                fitting, spare = (
                    {schema["function"]["name"] for schema in generate.call_args.kwargs[key]} for key in ("tools", "spare_tools")
                )
                self.assertEqual(fitting & REMINDER_TOOLS, expected)
                # bez oznaczenia nie ma ich nawet na krotkiej liscie; reszta jest zawsze, mem tylko z obrazkiem
                offered = fitting | spare
                self.assertEqual(offered & REMINDER_TOOLS, expected)
                self.assertLessEqual({"search_web", "get_weather", "statystyki_czatu", "duch"}, offered)
                self.assertNotIn("make_meme", offered)
                self.assertEqual(bool(draft.note), bool(mentioned))

    def test_there_are_no_commands(self) -> None:
        names = {command.name for command in [*self.bot.commands, *self.bot.pending_application_commands]}
        self.assertFalse([name for name in names if name.startswith("przypom")])


if __name__ == "__main__":
    unittest.main()
