import asyncio
import base64
import io
import json
import os
import re
import shutil
import tempfile
import time
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

try:
    import discord
    import httpx
    import openai
    from groq import RateLimitError
    from PIL import Image

    from cipereusz_premium.archive import ArchivedMessage
    from cipereusz_premium.night import NightModel
    from cipereusz_premium.bot import CipekBot
    from cipereusz_premium.features.chat import _EFFECT_REQUEST_RE, _MEME_REQUEST_RE, _NO_MEME_RE, _wanted_effect
    from cipereusz_premium.config import load_config
    from cipereusz_premium.llm import OPENROUTER_URL, _must_reason
    from cipereusz_premium.persona import force_mode, forced_mode
    from cipereusz_premium.memory import MemoryStore, MessageRecord
    from cipereusz_premium.persona import REPLY_REMINDER
    from cipereusz_premium.text import fold
except ImportError as exc:
    raise unittest.SkipTest(f"brak zaleznosci: {exc}")

GUILD = 1
BOT = SimpleNamespace(id=999, display_name="szary cipereuszek", bot=True)
ZENOBI = SimpleNamespace(id=10, display_name="Zenobi", bot=False)
KLAKSON = SimpleNamespace(id=20, display_name="Klakson", bot=False)
OTHER_BOT = SimpleNamespace(id=30, display_name="Inny bot", bot=True)


def idea_body(what: str) -> str:
    return (
        f"**Co robi:** {what}\n**Liczy:** średnią z tygodnia.\n**Niewiadoma:** jutro może być inaczej.\n"
        "**Użycie:** /cos i wynik 5.\n**Trudność:** łatwe"
    )


class FakeTyping:
    async def __aenter__(self) -> None: ...

    async def __aexit__(self, *_: object) -> None: ...


class FakeChannel:
    def __init__(self, channel_id: int, past: list | None = None) -> None:
        self.id = channel_id
        self.name = "ogolny"
        self.past = past or []
        self.sent: list[str] = []
        self.embeds: list = []
        self.files: list = []
        self.history_args: dict = {}
        self.guild = SimpleNamespace(id=GUILD, me=object(), get_member=lambda _id: None)

    def typing(self) -> FakeTyping:
        return FakeTyping()

    def permissions_for(self, _member: object) -> SimpleNamespace:
        return SimpleNamespace(send_messages=True, attach_files=True, view_channel=True, embed_links=True)

    async def send(self, content: str = "", file: object = None, embeds: object = ()) -> None:
        self.sent.append(content)
        self.embeds += embeds
        self.files += [file] if file is not None else []

    async def history(self, **kwargs: object):
        self.history_args = kwargs
        for message in reversed(self.past):
            yield message

    async def fetch_message(self, message_id: int):
        return next(message for message in self.past if message.id == message_id)


def make_message(message_id: int, author, content: str, channel: FakeChannel, **extra) -> SimpleNamespace:
    async def reply(text: str, mention_author: bool = True, file: object = None) -> None:
        await channel.send(text, file)

    defaults = dict(
        id=message_id, author=author, content=content, clean_content=content, channel=channel,
        guild=channel.guild, attachments=[], embeds=[], mentions=[], mention_everyone=False,
        reference=None, reactions=[], _state=None, type=discord.MessageType.default, reply=reply,
        created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
    )
    return SimpleNamespace(**{**defaults, **extra})


class TestBot(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = {
            "TOKEN_DISCORD": "x", "GROQ_API_KEY": "x", "DATABASE_PATH": f"{directory.name}/db.sqlite3",
            "RANDOM_REPLY_CHANCE": "0", "IMAGE_REPLY_CHANCE": "0", "MEMORY_BATCH_SIZE": "4",
            "RANDOM_CHANNEL_ID": "0", "OPENROUTER_PAID_MODEL": "", "GROQ_FALLBACK_MODEL": "none",
        }
        with mock.patch.dict(os.environ, env):
            self.bot = CipekBot(load_config())
        user = SimpleNamespace(**vars(BOT), mentioned_in=lambda m: any(u.id == BOT.id for u in m.mentions))
        patcher = mock.patch.object(CipekBot, "user", new=user)
        patcher.start()
        self.addCleanup(patcher.stop)
        await self.bot.memory.open()
        self.addAsyncCleanup(self.bot.memory.close)
        self.addAsyncCleanup(self.bot.llm.client.close)

        self.requests: list[dict] = []
        self.answers: list = []
        self.bot.llm.client.chat.completions.create = self._create

    def _on_voice(self) -> SimpleNamespace:
        session = SimpleNamespace(
            voice_client=object(), channel=SimpleNamespace(id=7), text_channel_id=5,
            guild=SimpleNamespace(id=GUILD), disconnect=mock.AsyncMock(),
        )
        self.bot.voice_sessions[GUILD] = session
        return session

    async def test_leaves_voice_when_told_in_chat(self) -> None:
        channel, session = FakeChannel(6), self._on_voice()
        await self.bot.on_message(make_message(1, ZENOBI, "cipek nie wypierdalaj", channel))
        session.disconnect.assert_not_awaited()
        await self.bot.on_message(make_message(2, ZENOBI, "cipek wypierdalaj", channel))
        session.disconnect.assert_awaited_once()
        self.assertEqual((channel.sent, self.bot.voice_sessions, self.requests), (["no to nara"], {}, []))
        await self.bot.on_message(make_message(3, ZENOBI, "cipek wyjdź", channel))
        self.assertEqual(channel.sent, ["no to nara"])

    async def test_leaves_voice_when_told_aloud(self) -> None:
        channel, session = FakeChannel(5), self._on_voice()
        with mock.patch.object(self.bot, "get_channel", return_value=channel):
            await self.bot.leave_when_told(session, ZENOBI, "Cipek, wyjdź!")
        session.disconnect.assert_awaited_once()
        self.assertEqual((channel.sent, self.bot.voice_sessions, self.requests),
                         (["> Zenobi: Cipek, wyjdź!\nno to nara"], {}, []))

    async def _create(self, **kwargs):
        self.requests.append({**kwargs, "messages": list(kwargs["messages"])})
        answer = self.answers.pop(0)
        if callable(answer):
            answer = await answer()
        tool_calls = None
        if isinstance(answer, tuple):
            name, arguments = answer
            tool_calls = [SimpleNamespace(id="1", function=SimpleNamespace(name=name, arguments=arguments))]
            answer = ""
        message = SimpleNamespace(content=answer, tool_calls=tool_calls)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=None)

    async def test_bot_sees_own_messages_from_this_channel_only(self) -> None:
        channel, other = FakeChannel(5), FakeChannel(6)
        await self.bot.on_message(make_message(1, KLAKSON, "tajne z innego kanału", other))
        await self.bot.on_message(make_message(2, ZENOBI, "co kupić rodzicom", channel))
        await self.bot.on_message(
            make_message(3, BOT, "@Zenobi spokój https://kranus.pro/fotki/46.gif", channel, mentions=[ZENOBI])
        )
        channel.past.append(make_message(3, BOT, "spokój", channel))
        self.answers = ["No i Dobrze."]
        await self.bot.on_message(
            make_message(
                4, ZENOBI, "nie powiem tak mamie", channel, mentions=[BOT],
                reference=SimpleNamespace(message_id=3, resolved=None),
            )
        )

        messages = self.requests[0]["messages"]
        self.assertEqual(messages[1:3], [
            {"role": "user", "content": "Zenobi: co kupić rodzicom"},
            {"role": "assistant", "content": "spokój"},
        ])
        self.assertEqual(
            messages[3]["content"], '[odpowiedź na twoją wiadomość: "spokój"]\nZenobi: nie powiem tak mamie\n' + REPLY_REMINDER
        )
        self.assertNotIn("tajne", str(messages))
        self.assertEqual(channel.sent, ["No i Dobrze."])

    async def test_history_is_loaded_after_restart(self) -> None:
        channel = FakeChannel(5)
        channel.past = [make_message(1, KLAKSON, "stare", channel), make_message(2, BOT, "moje stare", channel)]
        self.answers = ["elo"]
        await self.bot.on_message(make_message(3, ZENOBI, "siema", channel, mentions=[BOT]))
        self.assertEqual(
            [m["content"] for m in self.requests[0]["messages"][1:]], ["Klakson: stare", "moje stare", f"Zenobi: siema\n{REPLY_REMINDER}"]
        )

    async def test_ping_and_gif_keep_text_in_one_message(self) -> None:
        channel = FakeChannel(5)
        self.answers = [("ping_target", "{}"), ("send_image", '{"source":"url","url":"https://a.pl/X.gif"}'),
                        "@Zenobi Mistrzowski film"]
        await self.bot.on_message(make_message(1, ZENOBI, "dawaj", channel, mentions=[BOT]))
        self.assertEqual(channel.sent, ["<@10> Mistrzowski film https://a.pl/X.gif"])

    async def test_long_reply_is_split_not_cut(self) -> None:
        channel = FakeChannel(5)
        answer = "Pierwsza linia.\n" + "Długie zdanie bez końca. " * 120 + "Koniec!"
        self.answers = [answer]
        await self.bot.on_message(make_message(1, ZENOBI, "opowiedz", channel, mentions=[BOT]))
        self.assertGreater(len(channel.sent), 1)
        self.assertTrue(all(len(text) <= 2000 for text in channel.sent))
        self.assertEqual(channel.sent[0], "Pierwsza linia.")
        self.assertEqual(" ".join(channel.sent).split(), answer.split())

    async def test_fallback_text_stays_out_of_history(self) -> None:
        channel = FakeChannel(5)
        self.answers = ["<@10>"]
        await self.bot.on_message(make_message(1, ZENOBI, "siema", channel, mentions=[BOT]))
        self.assertEqual(channel.sent, ["no i sie zesralo"])
        await self.bot.on_message(make_message(2, BOT, channel.sent[0], channel))
        self.assertEqual([turn.message_id for turn in self.bot.channel_history[5]], [1])

    async def test_follow_up_still_knows_the_old_cipereusz(self) -> None:
        channel = FakeChannel(5)
        self.answers = ["taki głupszy brat", "w C++", "120"]
        questions = ("czym był stary cipereusz?", "a w czym był napisany?", *"abcd", "ile to 15 razy 8")
        for number, text in enumerate(questions, 1):
            await self.bot.on_message(make_message(number, ZENOBI, text, channel, mentions=[BOT] if len(text) > 1 else []))
        prompts = [request["messages"][0]["content"] for request in self.requests]
        self.assertEqual(["STARY CIPEREUSZ" in prompt for prompt in prompts], [True, True, False])

    async def test_parallel_replies_ping_the_right_people(self) -> None:
        first, second = FakeChannel(5), FakeChannel(6)
        answers = {f"Zenobi: a\n{REPLY_REMINDER}": [("ping_target", "{}"), "dla zenobiego"],
                   f"Klakson: b\n{REPLY_REMINDER}": [("ping_target", "{}"), "dla klaksona"]}

        async def create(**kwargs):
            prompt = next(m["content"] for m in kwargs["messages"] if m["role"] == "user")
            self.answers = [answers[prompt].pop(0)]
            response = await self._create(**kwargs)
            await asyncio.sleep(0.02)
            return response

        self.bot.llm.client.chat.completions.create = create
        await asyncio.gather(
            self.bot.on_message(make_message(1, ZENOBI, "a", first, mentions=[BOT])),
            self.bot.on_message(make_message(2, KLAKSON, "b", second, mentions=[BOT])),
        )
        self.assertEqual((first.sent, second.sent), (["<@10> dla zenobiego"], ["<@20> dla klaksona"]))

    async def test_poke_has_single_ping_and_never_is_empty(self) -> None:
        channel = FakeChannel(5)
        self.answers = ["@Klakson @Klakson co to ma być", "@Klakson"]
        self.assertTrue(await self.bot._poke(channel, GUILD, 20, "Klakson", "cisza."))
        self.assertFalse(await self.bot._poke(channel, GUILD, 20, "Klakson", "cisza."))
        self.assertEqual(channel.sent, ["<@20> co to ma być"])

    async def test_question_about_past_searches_memory(self) -> None:
        channel = FakeChannel(5)
        await self.bot.memory.add_lore(GUILD, "dlug", "Filip wisi cipkowi pięćdziesiąt złotych", ["30"])
        entries = await self.bot.memory.search_lore(GUILD, "złotych")
        await self.bot.memory.mark_used(entries, "filip wisi pięćdziesiąt złotych")
        self.answers = ["filip"]
        await self.bot.on_message(make_message(1, ZENOBI, "kto ci wisi te złotych", channel, mentions=[BOT]))
        self.assertIn("Filip wisi cipkowi", self.requests[0]["messages"][0]["content"])

    async def test_rate_limit_switches_to_fallback_until_it_resets(self) -> None:
        llm = self.bot.llm
        llm.chat_model, llm.fallback_model = "qwen/qwen3.8-27b", "openai/gpt-oss-120b"
        limited = []

        async def refuse(**kwargs):
            limited.append(kwargs["model"])
            response = httpx.Response(429, headers={"retry-after": "30"}, request=httpx.Request("POST", "http://x"))
            raise RateLimitError("limit", response=response, body=None)

        impatient = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=refuse)))
        self.answers = ["raz", "dwa"]
        with mock.patch.object(llm.client, "with_options", return_value=impatient):
            for _ in range(2):
                await llm.generate_reply(model=llm.chat_model, system_prompt="s", user_prompt="u")
        self.assertEqual(limited, ["qwen/qwen3.8-27b"])
        self.assertEqual([r["model"] for r in self.requests], ["openai/gpt-oss-120b"] * 2)
        self.assertEqual(self.requests[0]["reasoning_effort"], "low")
        self.assertNotIn("reasoning_format", self.requests[0])

    async def test_openrouter_goes_first_and_groq_takes_over_on_problems(self) -> None:
        llm = self.bot.llm
        llm.openrouter, llm.openrouter_model = SimpleNamespace(), "z-ai/glm-5.3:free"
        llm.openrouter_backup_models = ()
        calls: list[str] = []

        def use(result) -> None:
            async def create(**kwargs):
                calls.append(kwargs["model"])
                if isinstance(result, Exception):
                    raise result
                return result

            llm._paused_until.clear()
            llm.openrouter.chat = SimpleNamespace(completions=SimpleNamespace(create=create))

        async def ask() -> str:
            return await llm.generate_reply(model="qwen", system_prompt="s", user_prompt="u")

        def answer(text: str):
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=text, tool_calls=None))], usage=None
            )

        use(answer("z openroutera"))
        self.assertEqual(await ask(), "z openroutera")
        self.assertEqual(self.requests, [])

        blocked = httpx.Response(404, request=httpx.Request("POST", "http://x"))
        problems = (
            openai.NotFoundError("data policy", response=blocked, body=None),
            openai.APITimeoutError(request=httpx.Request("POST", "http://x")),
            answer(""),
            SimpleNamespace(choices=None, error={"code": 502}),
        )
        for problem in problems:
            with self.subTest(problem=problem):
                use(problem)
                calls.clear()
                self.answers = ["z groqa", "z groqa"]
                self.assertEqual([await ask(), await ask()], ["z groqa", "z groqa"])
                self.assertEqual(len(calls), 1)

    def _crowded_openrouter(self, *results) -> list[str]:
        """Kolejne wyniki openroutera: tekst albo naglowki odpowiedzi 429. Zwraca liste zapytanych modeli."""
        llm = self.bot.llm
        llm.openrouter_model = "glm:free"
        llm.openrouter_backup_models = ("nemotron:free", "flint:free")
        queue, calls = list(results), []

        async def create(**kwargs):
            calls.append(kwargs["model"])
            result = queue.pop(0)
            if isinstance(result, dict):
                response = httpx.Response(429, headers=result, request=httpx.Request("POST", "http://x"))
                raise openai.RateLimitError("Provider returned error", response=response, body=None)
            message = SimpleNamespace(content=result, tool_calls=None)
            return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=None)

        llm.openrouter = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        llm.openrouter.with_options = lambda **_kwargs: llm.openrouter
        return calls

    async def _ask(self) -> str:
        return await self.bot.llm.generate_reply(model="qwen", system_prompt="s", user_prompt="u")

    async def test_crowded_model_gets_second_chance_only_in_background(self) -> None:
        async def background() -> str:
            response, _model = await self.bot.llm._create("qwen", 100, patient=True, messages=[])
            return response.choices[0].message.content

        with mock.patch("cipereusz_premium.llm.asyncio.sleep", mock.AsyncMock()) as sleep, \
                mock.patch("cipereusz_premium.llm._pause_after", return_value=0.0):
            calls = self._crowded_openrouter({}, "za drugim razem")
            self.assertEqual((await background(), calls), ("za drugim razem", ["glm:free"] * 2))
            self.assertEqual(sleep.await_count, 1)

            calls = self._crowded_openrouter({}, {}, {}, "z flinta")
            self.assertEqual((await background(), calls), ("z flinta", ["glm:free"] * 2 + ["nemotron:free", "flint:free"]))

            # w rozmowie ktos czeka: bez drugiej proby i bez spania
            sleep.reset_mock()
            calls = self._crowded_openrouter({}, {}, {})
            self.answers = ["z groqa"]
            self.assertEqual((await self._ask(), calls), ("z groqa", ["glm:free", "nemotron:free", "flint:free"]))
            self.assertEqual(sleep.await_count, 0)

    async def test_hanging_models_do_not_keep_people_waiting(self) -> None:
        llm = self.bot.llm
        calls = self._crowded_openrouter("z platnego", "z platnego")
        llm.openrouter_backup_models = ()
        answer, llm.reply_wait, llm.openrouter_paid_models = llm.openrouter.chat.completions.create, 0.1, ("qwen4:floor",)

        async def create(**kwargs):
            if kwargs["model"] != "qwen4:floor":
                calls.append(kwargs["model"])
                await asyncio.sleep(30)
            return await answer(**kwargs)

        llm.openrouter.chat.completions.create = create
        groq = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **_kwargs: asyncio.sleep(30))))
        with mock.patch.object(llm.client, "with_options", return_value=groq), \
                mock.patch("cipereusz_premium.llm._GROQ_WAIT", 0.1):
            started = time.monotonic()
            self.assertEqual(await self._ask(), "z platnego")
            self.assertLess(time.monotonic() - started, 1)
            # zawieszony model odpoczywa, nastepna wiadomosc juz na nim nie traci czasu
            await self._ask()
        self.assertEqual(calls, ["glm:free", "qwen4:floor", "qwen4:floor"])

    async def test_second_round_skips_slow_free_model(self) -> None:
        calls = self._crowded_openrouter()
        self.answers = ["z groqa"]
        _response, used = await self.bot.llm._create("qwen", 100, waited=7.0, messages=[])
        self.assertEqual((used, calls), ("qwen", []))

    async def test_long_pause_goes_straight_to_backup(self) -> None:
        calls = self._crowded_openrouter({"retry-after": "40"}, "z nemotrona", "z nemotrona")
        self.assertEqual([await self._ask(), await self._ask()], ["z nemotrona"] * 2)
        self.assertEqual(calls, ["glm:free", "nemotron:free", "nemotron:free"])

    async def test_account_limit_skips_all_free_models(self) -> None:
        reset = str(int((time.time() + 30) * 1000))
        calls = self._crowded_openrouter({"x-ratelimit-reset": reset})
        self.answers = ["z groqa", "z groqa"]
        self.assertEqual([await self._ask(), await self._ask()], ["z groqa"] * 2)
        self.assertEqual(calls, ["glm:free"])
        self.assertTrue(self.bot.llm._available("z-ai/glm-5.3"))

    async def test_paid_model_is_asked_only_after_groq_refuses(self) -> None:
        llm = self.bot.llm
        llm.openrouter_paid_models = ("qwen4:floor",)
        limit = httpx.Response(429, headers={"retry-after": "40"}, request=httpx.Request("POST", "http://x"))
        refuse = mock.AsyncMock(side_effect=RateLimitError("limit", response=limit, body=None))
        groq = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=refuse)))
        long = {"retry-after": "40"}

        calls = self._crowded_openrouter(long, long, long)
        self.answers = ["z groqa"]
        with mock.patch.object(llm.client, "with_options", return_value=llm.client):
            self.assertEqual((await self._ask(), llm.stats.paid_requests), ("z groqa", 0))
        self.assertNotIn("qwen4:floor", calls)

        calls = self._crowded_openrouter("z platnego", "z platnego")
        with mock.patch.object(llm.client, "with_options", return_value=groq):
            self.assertEqual([await self._ask(), await self._ask()], ["z platnego"] * 2)
        # darmowe odpoczywaja, a groq po pierwszej odmowie tez nie jest juz pytany
        self.assertEqual((calls, refuse.await_count, llm.stats.paid_requests), (["qwen4:floor"] * 2, 1, 2))

        with mock.patch.object(llm, "_groq_memory", side_effect=RuntimeError("limit")):
            self._crowded_openrouter('{"people":[],"lore":[]}')
            llm.openrouter_memory_model = "glm:free"
            self.assertEqual(await llm.extract_memory("log"), {"people": [], "lore": []})

    async def test_every_limited_model_is_shown_in_api(self) -> None:
        llm = self.bot.llm
        llm.fallback_model = "openai/gpt-oss-120b"
        llm.openrouter_paid_models = ("qwen4:floor", "gemma:floor")
        day = httpx.Response(429, headers={"retry-after": "1040"}, request=httpx.Request("POST", "http://x"))
        text = "Rate limit reached on tokens per day (TPD): Limit 200000"

        async def groq_create(**kwargs):
            if kwargs["model"] == "qwen":
                raise RateLimitError(text, response=day, body=None)
            message = SimpleNamespace(content="I’m sorry, but I can’t help with that.", tool_calls=None)
            return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=None)

        groq = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=groq_create)))
        llm.chat_model = "qwen"
        long = {"retry-after": "40"}
        # dokladnie to, co w logach: glm zapchany, groq bez dziennego limitu, a pierwszy platny tez odmawia
        calls = self._crowded_openrouter(long, long, long, {"retry-after": "600"}, "z gemmy")
        with mock.patch.object(llm.client, "with_options", return_value=groq):
            self.assertEqual(await self._ask(), "z gemmy")
        self.assertEqual(calls[-2:], ["qwen4:floor", "gemma:floor"])

        status = llm.model_status()
        self.assertEqual(len(status), 7)
        self.assertRegex(status[0], r"🔴 `glm:free` wraca za \d+ s, zapchany")
        self.assertRegex(status[3], r"🔴 `qwen` wraca za 17 min, dzienny limit")
        # platny wraca szybko, nawet gdy dostawca kaze czekac 10 minut
        self.assertRegex(status[5], r"🔴 `qwen4:floor` płatny, wraca za (?:1\d|20) s")
        self.assertIn("🟢 `gemma:floor` płatny, gotowy, odpowiedzi od startu: 1", status[6])

    async def test_says_so_at_once_when_even_paid_models_fail(self) -> None:
        llm = self.bot.llm
        llm.openrouter_paid_models = ("qwen4:floor",)
        limit = httpx.Response(429, headers={"retry-after": "900"}, request=httpx.Request("POST", "http://x"))
        refuse = mock.AsyncMock(side_effect=RateLimitError("limit", response=limit, body=None))
        groq = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=refuse)))
        self._crowded_openrouter(*[{"retry-after": "40"}] * 4)
        channel = FakeChannel(5)
        with mock.patch.object(llm.client, "with_options", return_value=groq):
            await self.bot.on_message(make_message(1, ZENOBI, "co tam", channel, mentions=[BOT]))
            self.assertIn("za minutę", channel.sent[0])
            session = SimpleNamespace(guild=channel.guild, text_channel_id=5, speak=mock.AsyncMock(), stop_broadcast=lambda: False)
            with mock.patch.object(self.bot, "get_channel", return_value=channel):
                await self.bot.reply_to_voice(session, ZENOBI, "cipek co tam")
        self.assertIn("za minutę", session.speak.await_args.args[0])
        self.assertEqual(refuse.await_count, 1)

    async def test_spending_comes_from_openrouter_key(self) -> None:
        def handle(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.path, "/api/v1/key")
            return httpx.Response(200, json={"data": {"usage": 0.0421, "limit_remaining": 4.5, "is_free_tier": False}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            self.bot.llm.openrouter = openai.AsyncOpenAI(api_key="x", base_url=OPENROUTER_URL, http_client=http)
            self.assertEqual(await self.bot.llm.openrouter_spending(), "wydane 0.042 $, do limitu klucza zostało 4.50 $")

    def test_empty_env_uses_default_models_and_none_disables(self) -> None:
        env = {"TOKEN_DISCORD": "x", "GROQ_API_KEY": "x", "GROQ_FALLBACK_MODEL": "", "OPENROUTER_BACKUP_MODELS": ""}
        with mock.patch.dict(os.environ, env):
            config = load_config()
            self.assertEqual((config.groq_fallback_model, len(config.openrouter_backup_models)), ("openai/gpt-oss-120b", 2))
            os.environ.update(GROQ_FALLBACK_MODEL="none", OPENROUTER_BACKUP_MODELS="none")
            config = load_config()
            self.assertEqual((config.groq_fallback_model, config.openrouter_backup_models), ("", ()))

    async def test_description_falls_back_to_paid_model(self) -> None:
        llm = self.bot.llm
        long = {"retry-after": "40"}
        calls = self._crowded_openrouter(long, long, "Kot.")
        llm.openrouter_vision_model, llm.openrouter_vision_backup_models = "g31:free", ("g26:free",)
        llm.openrouter_paid_models = ("qwen4:floor",)
        self.assertEqual(await llm.describe_image(b"jpeg"), "Kot.")
        self.assertEqual(calls, ["g31:free", "g26:free", "qwen4:floor"])
        self.assertTrue(llm.can_describe)

    async def test_says_so_when_every_model_is_limited(self) -> None:
        response = httpx.Response(429, request=httpx.Request("POST", "http://x"))
        channel = FakeChannel(5)
        with mock.patch.object(self.bot.llm, "generate_reply", side_effect=RateLimitError("limit", response=response, body=None)):
            await self.bot.on_message(make_message(1, ZENOBI, "co tam", channel, mentions=[BOT]))
        self.assertEqual(len(channel.sent), 1)
        self.assertIn("za minutę", channel.sent[0])

    async def test_openrouter_model_that_must_reason_is_asked_again_once(self) -> None:
        llm = self.bot.llm
        llm.openrouter, llm.openrouter_model = SimpleNamespace(), "z-ai/glm-5.3:free"
        self.addCleanup(_must_reason.clear)
        sent: list[tuple[str, int]] = []

        async def create(**kwargs):
            effort = kwargs["extra_body"]["reasoning"]["effort"]
            sent.append((effort, kwargs["max_tokens"]))
            if effort == "none":
                response = httpx.Response(400, request=httpx.Request("POST", "http://x"))
                raise openai.BadRequestError("Reasoning is mandatory", response=response, body=None)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="z glm", tool_calls=None))], usage=None
            )

        llm.openrouter.chat = SimpleNamespace(completions=SimpleNamespace(create=create))
        for _ in range(2):
            reply = await llm.generate_reply(model="qwen", system_prompt="s", user_prompt="u", max_tokens=200)
            self.assertEqual(reply, "z glm")
        self.assertEqual(sent, [("none", 200), ("low", 1700), ("low", 1700)])

    async def test_random_ping_stays_on_dedicated_channel(self) -> None:
        dedicated, other = FakeChannel(5), FakeChannel(6)
        channels = {5: dedicated, 6: other}
        self.bot.config.random_image_chance = 0
        await self.bot.on_message(make_message(1, ZENOBI, "pisze gdzie indziej", other))
        with mock.patch.object(self.bot, "get_channel", side_effect=channels.get):
            self.bot.config.random_channel_id = 5
            self.answers = ["elo"]
            await self.bot._run_random_ping(other.guild, dedicated)
            self.assertEqual((dedicated.sent, other.sent), (["<@10> elo"], []))

            # kanal zniknal: lepiej nic nie wyslac niz pisac gdzie indziej
            await self.bot._run_random_ping(other.guild, None)
            self.assertEqual(other.sent, [])

    async def test_talks_with_bots_only_on_dedicated_channel(self) -> None:
        dedicated, other = FakeChannel(5), FakeChannel(6)
        self.answers = ["no elo"]
        # 0 = kanal nieustawiony, wtedy nigdzie
        for message_id, (random_channel_id, channel) in enumerate([(0, dedicated), (5, other), (5, dedicated)], 1):
            self.bot.config.random_channel_id = random_channel_id
            await self.bot.on_message(make_message(message_id, OTHER_BOT, "siema", channel, mentions=[BOT]))
        self.assertEqual((dedicated.sent, other.sent), (["no elo"], []))
        # ludziom odpowiada wszedzie
        self.answers = ["no hej"]
        await self.bot.on_message(make_message(4, ZENOBI, "siema", other, mentions=[BOT]))
        self.assertEqual(other.sent, ["no hej"])

    async def test_poke_hours_ignore_environment(self) -> None:
        env = {"TOKEN_DISCORD": "x", "GROQ_API_KEY": "x", "RANDOM_PING_START_HOUR": "22", "RANDOM_PING_END_HOUR": "2"}
        with mock.patch.dict(os.environ, {**env, "TZ": "UTC"}):
            self.bot.config = load_config()
            day = datetime(2026, 12, 15, tzinfo=timezone.utc)
            self.bot.last_activity[GUILD] = day - timedelta(days=1)
            due = [hour for hour in range(24) if self.bot._idle_poke_due(GUILD, day.replace(hour=hour))]
        self.assertEqual(due, list(range(12, 24)))
        for _ in range(200):
            self.assertIn(self.bot._next_random_time(day.replace(hour=20)).hour, range(12, 24))

    async def test_failed_start_is_retried(self) -> None:
        await self.bot.memory.close()
        loops = [
            mock.patch.object(loop, "start", mock.Mock())
            for _name, loop, _enabled in self.bot._loops()
        ]
        for patcher in loops:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addAsyncCleanup(self.bot.archive.close)
        self.addAsyncCleanup(self.bot.voicelog.close)
        self.bot.sync_commands = mock.AsyncMock()

        def fails_once(real):
            results = iter([OSError("dysk")])

            async def call() -> None:
                for error in results:
                    raise error
                await real()

            return call

        with (
            mock.patch.object(self.bot.memory, "_migrate", side_effect=fails_once(self.bot.memory._migrate)) as migrated,
            mock.patch.object(self.bot.archive, "open", side_effect=fails_once(self.bot.archive.open)),
            mock.patch("cipereusz_premium.bot._START_RETRY_SECONDS", 0),
            self.assertLogs("cipereusz_premium.bot", "ERROR") as logs,
        ):
            await self.bot.on_ready()
        self.assertEqual(len(logs.records), 2)
        self.assertEqual(migrated.call_count, 2)
        self.assertTrue(self.bot.memory.is_open and self.bot.archive.is_open)
        await self.bot.on_ready()
        self.bot.sync_commands.assert_awaited_once()

    async def test_kick_from_voice_ends_session_and_move_updates_it(self) -> None:
        old, new = (SimpleNamespace(id=i, voice_states={BOT.id: None, ZENOBI.id: None}) for i in (7, 8))
        member = SimpleNamespace(id=BOT.id, bot=True, guild=SimpleNamespace(id=GUILD, get_member=lambda _id: ZENOBI))
        session = SimpleNamespace(voice_client=SimpleNamespace(channel=old), channel=old, disconnect=mock.AsyncMock())
        self.bot.voice_sessions[GUILD] = session

        def state(channel) -> SimpleNamespace:
            return SimpleNamespace(channel=channel)

        await self.bot.on_voice_state_update(member, state(old), state(new))
        self.assertIs(session.channel, new)
        session.disconnect.assert_not_awaited()
        await self.bot.on_voice_state_update(member, state(new), state(None))
        session.disconnect.assert_awaited_once()
        self.assertEqual(self.bot.voice_sessions, {})

    async def test_idle_poke_once_per_silence_and_only_in_hours(self) -> None:
        with mock.patch.dict(os.environ, {"TZ": "Europe/Warsaw"}):
            afternoon = datetime(2026, 12, 15, 14, 0, tzinfo=timezone.utc)
            night = datetime(2026, 12, 15, 2, 0, tzinfo=timezone.utc)
            self.bot.last_activity[GUILD] = night - timedelta(hours=5)
            self.assertFalse(self.bot._idle_poke_due(GUILD, night))
            self.assertTrue(self.bot._idle_poke_due(GUILD, afternoon))
            self.bot.last_proactive[GUILD] = afternoon
            self.assertFalse(self.bot._idle_poke_due(GUILD, afternoon + timedelta(hours=3)))

    async def test_learning_keeps_messages_that_arrive_meanwhile(self) -> None:
        def record(message_id: int, text: str) -> MessageRecord:
            return MessageRecord(message_id, GUILD, 5, "10", "Zenobi", text, "2026-12-15T19:11:00+00:00")

        for index in range(4):
            await self.bot.memory.add_pending(record(index, "@szary cipereuszek obiecuję wszystkim grzańca"))

        async def extraction() -> str:
            await self.bot.memory.add_pending(record(50, "spóźniona"))
            return (
                '{"people":[{"user_id":"10","name":"x","aliases":["cesarz"],"profile":"lubi grzaniec"},'
                '{"user_id":"777","name":"zmyślony","profile":"nie istnieje"}],'
                '"lore":[{"kind":"obietnica","user_ids":["10","777"],"text":"Zenobi obiecał wszystkim grzańca"}]}'
            )

        self.answers = [extraction]
        self.assertEqual(await self.bot._summarize_recent_messages(GUILD), 4)
        self.assertEqual([r.message_id for r in await self.bot.memory.get_pending(GUILD)], [50])
        self.assertIsNone(await self.bot.memory.get_profile("777"))
        self.assertIn("text=@BOT obiecuję", self.requests[0]["messages"][1]["content"])

        channel = FakeChannel(5)
        self.answers = ["cesarz dalej wisi wszystkim tego obiecanego grzańca"]
        await self.bot.on_message(make_message(60, KLAKSON, "napiłbym się grzaniec", channel, mentions=[BOT]))
        system = self.requests[-1]["messages"][0]["content"]
        self.assertIn("[2026-12-15] Zenobi obiecał wszystkim grzańca", system)
        self.assertEqual(await self.bot.memory.recall(GUILD, ["10"], "grzaniec"), [])

    async def test_failed_learning_keeps_queue(self) -> None:
        for index in range(4):
            await self.bot.memory.add_pending(MessageRecord(index, GUILD, 5, "10", "Zenobi", "elo", "2026-12-15"))
        self.answers = ["to nie json"]
        self.assertEqual(await self.bot._summarize_recent_messages(GUILD), 0)
        self.assertEqual(len(await self.bot.memory.get_pending(GUILD)), 4)

    async def test_private_commands_answer_only_to_slash(self) -> None:
        admin = SimpleNamespace(id=self.bot.config.admin_user_id, display_name="Zenobi")
        self.bot.archive = SimpleNamespace(is_open=True, path="")
        cases = {"admin eksport": {}, "pamiec": {}, "admin pomysly": {}, "admin wymysl": {}, "admin sql": {"zapytanie": "pomoc"}}
        for name, options in cases.items():
            with self.subTest(command=name):
                ctx = SimpleNamespace(
                    author=admin, guild=SimpleNamespace(id=GUILD), is_app=False,
                    defer=mock.AsyncMock(), respond=mock.AsyncMock(),
                )
                await self.bot.get_command(name).callback(ctx, **options)
                ctx.respond.assert_awaited_once_with(f"użyj /{name}, wtedy wynik zobaczysz tylko ty")

    @staticmethod
    def _png(size: tuple[int, int]) -> bytes:
        buffer = io.BytesIO()
        Image.effect_noise(size, 100).save(buffer, "PNG")
        return buffer.getvalue()

    @staticmethod
    def _link_embed(proxy_url: str) -> SimpleNamespace:
        return SimpleNamespace(type="image", image=None, thumbnail=SimpleNamespace(
            url="http://192.168.0.1/a.png", proxy_url=proxy_url))

    async def test_linked_image_is_fetched_only_through_discord_proxy(self) -> None:
        channel = FakeChannel(5)
        message = make_message(1, ZENOBI, "http://192.168.0.1/a.png", channel)
        # discord dokleja podglad dopiero chwile po wyslaniu wiadomosci
        proxy = "https://images-ext-1.discordapp.net/external/x/http/192.168.0.1/a.png"
        channel.past = [make_message(1, ZENOBI, message.content, channel, embeds=[self._link_embed(proxy)])]
        with mock.patch("cipereusz_premium.features.images._EMBED_WAIT", 0), \
                mock.patch.object(self.bot, "_download_image", mock.AsyncMock(return_value=b"obrazek")) as download:
            self.assertEqual(await self.bot._first_image_bytes(message), b"obrazek")
            self.assertEqual([call.args[0] for call in download.call_args_list], [proxy])

            download.reset_mock()
            channel.past = [message]
            self.assertIsNone(await self.bot._first_image_bytes(message))
            download.assert_not_awaited()

    async def test_too_big_attachment_is_not_downloaded(self) -> None:
        message = self._picture_message(1, ZENOBI, "patrz", FakeChannel(5))
        [attachment] = message.attachments
        attachment.size = 200 * 1024 * 1024
        self.assertIsNone(await self.bot._first_image_bytes(message))
        attachment.read.assert_not_awaited()

    async def test_model_gets_smaller_copy_and_meme_the_original(self) -> None:
        await self._open_gallery()
        original = self._png((2000, 1500))
        channel = FakeChannel(5)
        message = self._picture_message(1, ZENOBI, "przerób to na mema", channel, mentions=[BOT])
        message.attachments[0].read = mock.AsyncMock(return_value=original)
        self.answers = ["poniedziałek rano"]
        with mock.patch("cipereusz_premium.features.memes.render_meme", return_value=(b"mem", "mem.jpg")) as render:
            await self.bot.on_message(message)
        await asyncio.gather(*self.bot._archive_tasks)
        url = self.requests[0]["messages"][-1]["content"][1]["image_url"]["url"]
        sent = Image.open(io.BytesIO(base64.b64decode(url.removeprefix("data:image/jpeg;base64,"))))
        self.assertEqual((sent.format, sent.size), ("JPEG", (1280, 960)))
        self.assertEqual(render.call_args.args[0], original)

    async def test_broken_image_is_not_sent_to_model(self) -> None:
        channel = FakeChannel(5)
        message = self._picture_message(1, ZENOBI, "co tu widać", channel, mentions=[BOT])
        message.attachments[0].read = mock.AsyncMock(return_value=b"to nie obrazek")
        self.answers = ["nic nie widzę"]
        await self.bot.on_message(message)
        prompt = self.requests[0]["messages"][-1]["content"]
        self.assertIsInstance(prompt, str)
        self.assertIn("obrazka nie da się otworzyć", prompt)

    async def test_groq_requests_have_time_limit(self) -> None:
        self.assertEqual(self.bot.llm.client.timeout, 60.0)

        async def hang(**_: object) -> None:
            await asyncio.sleep(30)

        self.bot.llm.client.audio.transcriptions.create = hang
        with mock.patch("cipereusz_premium.llm._GROQ_TIMEOUT", 0.01):
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(self.bot.llm.transcribe_audio(b"wav"), 5)

    async def test_empty_answer_keeps_learning_queue(self) -> None:
        for index in range(4):
            await self.bot.memory.add_pending(MessageRecord(index, GUILD, 5, "10", "Zenobi", "elo", "2026-12-15"))
        for empty in ("", "  ", None):
            with self.subTest(answer=empty):
                self.answers = [empty]
                self.assertEqual(await self.bot._summarize_recent_messages(GUILD), 0)
                self.assertEqual(len(await self.bot.memory.get_pending(GUILD)), 4)

    async def test_uczsie_reads_newest_and_remembers_position(self) -> None:
        channel = FakeChannel(5)
        channel.past = [make_message(i, ZENOBI, f"to jest wiadomość {i}", channel) for i in range(1, 6)]
        self.answers = ['{"people":[],"lore":[]}']
        result = await self.bot._learn_from_channel_history(channel)
        self.assertEqual(result["messages"], 5)
        self.assertFalse(channel.history_args["oldest_first"])
        prompt = self.requests[0]["messages"][1]["content"]
        self.assertLess(prompt.index("wiadomość 1"), prompt.index("wiadomość 5"))
        self.assertEqual(await self.bot.memory.get_learned_until(5), 5)

    async def test_starred_reply_becomes_example(self) -> None:
        channel = FakeChannel(5)
        question = make_message(1, ZENOBI, "drutek fiutek", channel)
        star = SimpleNamespace(emoji="⭐", count=2)
        answer = make_message(2, BOT, "nazwali mnie po imieniu", channel, reactions=[star],
                              reference=SimpleNamespace(message_id=1, resolved=None))
        channel.past = [question, answer]
        payload = SimpleNamespace(user_id=ZENOBI.id, member=ZENOBI, emoji="⭐", guild_id=GUILD, channel_id=5, message_id=2)
        with mock.patch.object(self.bot, "get_channel", return_value=channel):
            await self.bot.on_raw_reaction_add(payload)
            self.assertEqual(
                await self.bot.memory.get_hits(GUILD), [("drutek fiutek", "nazwali mnie po imieniu")]
            )
            star.count = 1
            await self.bot.on_raw_reaction_remove(payload)
        self.assertEqual(await self.bot.memory.get_hits(GUILD), [])

    def _ctx(self, author, channel: FakeChannel) -> SimpleNamespace:
        responses: list = []

        async def respond(content=None, **kwargs) -> None:
            responses.append(content if content is not None else kwargs.get("embed") or kwargs.get("embeds"))

        async def defer(**_kwargs) -> None: ...

        return SimpleNamespace(
            author=author, guild=channel.guild, channel=channel, is_app=True, respond=respond, defer=defer,
            command=SimpleNamespace(reset_cooldown=mock.Mock()), responses=responses,
        )

    async def test_report_shrinks_log_when_request_is_too_large(self) -> None:
        channel = FakeChannel(5)
        channel.past = [make_message(i, ZENOBI, "x" * 200, channel) for i in range(1, 101)]

        async def too_large():
            raise openai.APIStatusError(
                "Request too large for model",
                response=httpx.Response(413, request=httpx.Request("POST", "http://x")),
                body=None,
            )

        self.answers = [too_large, "linia\n" * 500]
        ctx = self._ctx(ZENOBI, channel)
        await self.bot.get_command("raport").callback(ctx, 100)

        sizes = [len(r["messages"][1]["content"]) for r in self.requests]
        self.assertGreater(sizes[0], sizes[1])
        ctx.command.reset_cooldown.assert_not_called()
        self.assertTrue(all(0 < len(text) <= 2000 for text in [*ctx.responses, *channel.sent]))
        self.assertEqual(len(ctx.responses) + len(channel.sent), 2)

    async def test_report_is_sent_as_cards(self) -> None:
        channel = FakeChannel(5)
        channel.past = [make_message(i, ZENOBI if i % 3 else KLAKSON, "elo", channel) for i in range(1, 10)]
        self.answers = ["## KLIMAT\nstypa\n## OSOBY\n### zenobi | 🧹 | odkurzacz\nwciąga\n### Klakson | 🐕 | pies\nszczeka"]
        ctx = self._ctx(ZENOBI, channel)
        await self.bot.get_command("raport").callback(ctx, 100)
        main, first, second = ctx.responses[0]
        self.assertIn("stypa", main.description)
        self.assertIn("`██████████` **Zenobi** 6 (67%)", main.fields[0].value)
        self.assertEqual((first.author.name, second.author.name), ("zenobi", "Klakson"))
        self.assertIn("🧹 **odkurzacz**\nwciąga", first.description)

    async def test_failed_report_does_not_use_cooldown(self) -> None:
        channel = FakeChannel(5)
        channel.past = [make_message(1, ZENOBI, "elo", channel)]

        async def broken():
            raise RuntimeError("api lezy")

        self.answers = [broken]
        ctx = self._ctx(ZENOBI, channel)
        await self.bot.get_command("raport").callback(ctx, 200)
        ctx.command.reset_cooldown.assert_called_once_with(ctx)
        self.assertIn("RuntimeError", ctx.responses[0])

    async def test_memory_of_someone_else_and_forget_only_for_admin(self) -> None:
        channel = FakeChannel(5)
        await self.bot.memory.save_profile("20", "Klakson", "trąbi na wszystkich")
        await self.bot.memory.add_lore(GUILD, "przypal", "Klakson zatrąbił na policję", ["20"])
        entry = (await self.bot.memory.user_lore(GUILD, ["20"]))[0]

        ctx = self._ctx(ZENOBI, channel)
        await self.bot.get_command("pamiec").callback(ctx, KLAKSON)
        self.assertEqual(ctx.responses[0].title, "teczka: Klakson")
        self.assertIn(f"**{entry.id}**", ctx.responses[0].description)

        await self.bot.get_command("admin zapomnij").callback(ctx, str(entry.id), None)
        await self.bot.get_command("admin zapomnij").callback(ctx, "wszystko", KLAKSON)
        self.assertEqual(ctx.responses[1:], ["nie dla ciebie"] * 2)
        self.assertIsNotNone(await self.bot.memory.get_profile("20"))

        admin = SimpleNamespace(id=self.bot.config.admin_user_id, display_name="admin", bot=False)
        ctx = self._ctx(admin, channel)
        await self.bot.get_command("admin zapomnij").callback(ctx, str(entry.id), None)
        await self.bot.get_command("admin zapomnij").callback(ctx, "wszystko", KLAKSON)
        self.assertEqual(await self.bot.memory.user_lore(GUILD, ["20"]), [])
        self.assertIsNone(await self.bot.memory.get_profile("20"))


    def _fake_openrouter(self, *answers: str) -> list[dict]:
        """Openrouter odpowiadajacy po kolei podanymi tekstami; zwraca liste wyslanych zapytan."""
        llm = self.bot.llm
        llm.openrouter_model = llm.openrouter_memory_model = "z-ai/glm-5.3:free"
        queue, sent = list(answers), []

        def client(timeout=None):
            async def create(**kwargs):
                sent.append({**kwargs, "timeout": timeout})
                message = SimpleNamespace(content=queue.pop(0), tool_calls=None)
                return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=None)

            return SimpleNamespace(
                chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
                with_options=lambda timeout: client(timeout),
            )

        llm.openrouter = client()
        return sent

    async def test_memory_goes_to_openrouter_first(self) -> None:
        sent = self._fake_openrouter('{"people":[],"lore":[{"text":"z openroutera"}]}')
        payload = await self.bot.llm.extract_memory("user_id=10 text=elo")
        self.assertEqual(payload["lore"][0]["text"], "z openroutera")
        self.assertEqual(self.requests, [])
        self.assertEqual(sent[0]["timeout"], 90.0)
        self.assertNotIn("response_format", sent[0])

    async def test_memory_falls_back_to_groq_on_bad_json(self) -> None:
        self._fake_openrouter("to nie json")
        self.answers = ['{"people":[],"lore":[]}']
        payload = await self.bot.llm.extract_memory("user_id=10 text=elo")
        self.assertEqual(payload, {"people": [], "lore": []})
        self.assertEqual(self.requests[0]["model"], self.bot.llm.memory_model)
        # zly json to nie awaria modelu, rozmowy dalej ida przez openrouter
        self.assertTrue(self.bot.llm._available("z-ai/glm-5.3:free"))

    async def test_report_waits_longer_for_openrouter(self) -> None:
        sent = self._fake_openrouter("raport z openroutera")
        self.assertEqual(await self.bot.llm.generate_report("[12:00] Zenobi: elo"), "raport z openroutera")
        self.assertEqual(sent[0]["timeout"], 90.0)
        self.assertEqual(self.requests, [])

    async def test_leaves_voice_only_when_no_people_are_left(self) -> None:
        def person(user_id: int, bot: bool = False) -> dict:
            return {
                "user": {"id": str(user_id), "username": f"u{user_id}", "discriminator": "0", "avatar": None, "bot": bot},
                "roles": [], "joined_at": "2026-01-01T00:00:00+00:00", "deaf": False, "mute": False, "flags": 0,
            }

        def state(user_id: int, channel_id: int | None, **extra) -> dict:
            return {
                "user_id": str(user_id), "channel_id": channel_id and str(channel_id), "guild_id": str(GUILD),
                "session_id": "s", "deaf": False, "mute": False, "self_deaf": False, "self_mute": False,
                "self_video": False, "suppress": False, "request_to_speak_timestamp": None, **extra,
            }

        # prawdziwe klasy py-corda, bo blad siedzial w jego pamieci podrecznej
        connection = self.bot._connection
        connection._users.clear()
        guild = discord.Guild(state=connection, data={
            "id": str(GUILD), "name": "g", "owner_id": "10", "roles": [], "emojis": [], "features": [], "member_count": 4,
            "channels": [{"id": "7", "type": 2, "name": "m", "position": 0, "bitrate": 1, "user_limit": 0, "permission_overwrites": []}],
            "members": [person(10), person(20), person(30, bot=True)],
            "voice_states": [state(i, 7) for i in (10, 20, 30, BOT.id)],
        })
        session = SimpleNamespace(voice_client=SimpleNamespace(channel=guild.get_channel(7)), disconnect=mock.AsyncMock())
        self.bot.voice_sessions[GUILD] = session
        connection._add_guild(guild)
        connection.user = BOT

        async def change(user_id: int, channel_id: int | None, **extra) -> None:
            events: list = []
            with mock.patch.object(connection, "dispatch", lambda _name, *args: events.append(args)):
                connection.parse_voice_state_update({
                    **state(user_id, channel_id, **extra), "member": person(user_id, bot=user_id == 30),
                })
            await self.bot.on_voice_state_update(*events[0])

        await change(30, 7, self_mute=True)
        await change(10, 7, self_mute=True)
        # kto da znak zycia na glosie, tego nick bot juz zna
        self.assertEqual(guild.get_member(10).display_name, "u10")
        await change(10, None)
        session.disconnect.assert_not_awaited()
        await change(20, None)
        session.disconnect.assert_awaited_once()

    async def test_only_admin_changes_mode_and_it_is_remembered(self) -> None:
        self.addCleanup(force_mode, "auto")
        command = self.bot.get_command("admin tryb")
        ctx = SimpleNamespace(author=SimpleNamespace(id=1), respond=mock.AsyncMock())
        await command.callback(ctx, "night")
        self.assertEqual(ctx.respond.await_args.args, ("nie dla ciebie",))
        self.assertEqual((forced_mode(), await self.bot.memory.get_setting("mode")), (None, ""))

        ctx.author.id = self.bot.config.admin_user_id
        await command.callback(ctx, "night")
        self.assertIn("night (ustawiony", ctx.respond.await_args.kwargs["embed"].fields[0].value)
        self.assertEqual((forced_mode(), await self.bot.memory.get_setting("mode")), ("night", "night"))
        # kazdy moze podejrzec, nic nie zmieniajac
        ctx.author.id = 1
        await self.bot.get_command("tryb").callback(ctx)
        self.assertEqual(forced_mode(), "night")

        ctx.author.id = self.bot.config.admin_user_id
        await command.callback(ctx, "auto")
        self.assertIsNone(forced_mode())
        option = next(
            c for c in self.bot._admin_group.slash_variant.subcommands if c.name == "tryb"
        ).options[0]
        self.assertEqual([choice.value for choice in option.choices], ["auto", "santa", "day", "night"])

    async def test_module_ideas_come_from_memory_and_only_admin_reads_them(self) -> None:
        memory, admin = self.bot.memory, self.bot.config.admin_user_id
        ctx = SimpleNamespace(
            author=SimpleNamespace(id=1), guild=SimpleNamespace(id=GUILD), is_app=True, respond=mock.AsyncMock(), defer=mock.AsyncMock()
        )
        invent, review = self.bot.get_command("admin wymysl").callback, self.bot.get_command("admin pomysly").callback
        await invent(ctx)
        await review(ctx, "")
        self.assertEqual([call.args for call in ctx.respond.await_args_list], [("nie dla ciebie",)] * 2)

        ctx.author.id = admin
        await invent(ctx)
        self.assertIn("za mało", ctx.respond.await_args.args[0])
        self.assertEqual(self.requests, [])

        await memory.save_profile("20", "Klakson", "wiecznie trąbi")
        for number, text in enumerate(("trąbił na policję", "zgubił szlifierkę", "wisi stówę za karpia", "przegrał w bilard", "uciekł z sauny")):
            await memory.add_lore(GUILD, "przypal", text, ["20"])
        await memory.add_lore(999, "przypal", "tajne z innego serwera", ["20"])
        self.answers = [
            f"Oto pomysły:\n\n## 1. **Licznik długów**\n{idea_body('pilnuje, kto komu wisi')}\n\n"
            f"## Trąbka\n{idea_body('trąbi na głosowym')}\n## Pusty\n",
            f"## Długów licznik\n{idea_body('znowu to samo')}\n## Sejsmograf czatu\n{idea_body('to już jest')}\n"
            f"## Bilardowy bukmacher\n{idea_body('zakłady')}",
        ]
        await invent(ctx)
        prompt = self.requests[0]["messages"][1]["content"]
        for expected in ("Klakson: wiecznie trąbi", "(Klakson) wisi stówę za karpia", "JUŻ WYMYŚLONE: nic",
                         "- /sejsmograf: wstrzasy czatu", "ranking bilarda", "kurs kryptowaluty"):
            self.assertIn(expected, prompt)
        self.assertNotIn("tajne", prompt)
        self.assertNotIn("(admin)", prompt)
        sets = prompt.split("ZESTAWY:\n")[1].split("\n\n")[0].splitlines()
        self.assertEqual(len(sets), 3)
        for column in zip(*(line.split(" | ") for line in sets)):
            self.assertEqual(len({piece.split(": ", 1)[1] for piece in column}), 3)
        embeds = ctx.respond.await_args.kwargs["embeds"]
        self.assertTrue(ctx.respond.await_args.kwargs["ephemeral"])
        self.assertEqual([embed.title.split(" (")[0] for embed in embeds], ["💡 2. Trąbka", "💡 1. Licznik długów"])
        self.assertEqual(embeds[1].description, idea_body("pilnuje, kto komu wisi"))

        # odhaczony znika z listy, ale bot go pamieta i nie wymysla drugi raz
        await review(ctx, "1")
        await invent(ctx)
        self.assertIn("JUŻ WYMYŚLONE: Licznik długów, Trąbka", self.requests[1]["messages"][1]["content"])
        self.assertEqual([idea[2] for idea in await memory.get_ideas(GUILD)], ["Bilardowy bukmacher", "Trąbka"])
        # uzyte klocki sa zapamietane, wiec drugi raz ida inne dane
        used = [pair.split("/")[0] for pair in json.loads(await memory.get_setting(f"ideas_used:{GUILD}"))]
        self.assertEqual((len(used), len(set(used))), (6, 6))
        self.assertEqual(await memory.dismiss_ideas(999), 0)
        await review(ctx, "wszystko")
        self.assertEqual(ctx.respond.await_args.args, ("odhaczone: 2",))

        await memory.add_ideas(GUILD, [("Klaksonomat", "wyśmiewa klaksona"), ("Ruletka", "losuje")])
        await memory.forget_user("20")
        self.assertEqual([idea[2] for idea in await memory.get_ideas(GUILD)], ["Ruletka"])

    async def test_ideas_know_server_numbers_but_not_private_channels(self) -> None:
        archive = self.bot.archive
        await archive.open()
        self.addAsyncCleanup(archive.close)
        now = datetime.now(timezone.utc).timestamp()
        places = {5: ("ogólny", True), 6: ("tajny", False)}
        await archive.add([
            ArchivedMessage(number, GUILD, channel, author, "ktos", now - ago, "siema")
            for number, (channel, author, ago) in enumerate([(5, 1, 60), (5, 2, 90), (6, 3, 30), (5, 1, 400 * 86400)], 1)
        ])
        guild = SimpleNamespace(default_role=object(), get_channel=lambda key: SimpleNamespace(
            name=places[key][0], permissions_for=lambda _role: SimpleNamespace(view_channel=places[key][1])
        ))
        with mock.patch.object(self.bot, "get_guild", lambda _id: guild):
            facts = await self.bot._server_facts(GUILD)
        self.assertIn("archiwum czatu: 4 wiadomości od ", facts)
        self.assertIn("ostatnie 30 dni: 3 wiadomości od 3 osób", facts)
        self.assertIn("#ogólny (2)", facts)
        self.assertNotIn("tajny", facts)

    async def test_export_contains_ideas_as_json(self) -> None:
        memory = self.bot.memory
        first, _ = await memory.add_ideas(GUILD, [("Trąbka", "trąbi na głosowym"), ("Ruletka", "losuje")])
        await memory.dismiss_ideas(GUILD, first)
        zip_path = await self.bot._build_export_zip()
        self.addCleanup(os.remove, zip_path)
        with zipfile.ZipFile(zip_path) as archive:
            self.assertIsNone(archive.testzip())
            self.assertEqual({entry.compress_type for entry in archive.infolist()}, {zipfile.ZIP_DEFLATED})
            raw = archive.read("pomysly.json").decode("utf-8")
            with tempfile.TemporaryDirectory() as folder:
                restored = MemoryStore(archive.extract("database.sqlite3", folder))
                await restored.open()
                try:
                    self.assertEqual(await restored.export_ideas(), await memory.export_ideas())
                finally:
                    await restored.close()
        self.assertIn("Trąbka", raw)
        self.assertEqual(
            [(idea["guild_id"], idea["title"], idea["body"], idea["dismissed"]) for idea in json.loads(raw)],
            [(str(GUILD), "Trąbka", "", True), (str(GUILD), "Ruletka", "losuje", False)],
        )

    async def test_export_packs_tighter_only_when_zip_is_too_big(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        build = self.bot._build_export_zip

        async def fake_build(method: int = zipfile.ZIP_DEFLATED) -> str:
            # osobna nazwa, bo w tej samej sekundzie drugi plik nadpisalby pierwszy
            path = shutil.move(await build(method), Path(folder.name) / f"{method}.zip")
            os.truncate(path, 200 if method == zipfile.ZIP_DEFLATED else 100)
            built.append((method, str(path)))
            return str(path)

        deflate, bzip2 = zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2
        for limit, methods, sent in ((200, [deflate], True), (150, [deflate, bzip2], True), (50, [deflate, bzip2], False)):
            with self.subTest(limit=limit), mock.patch.object(self.bot, "_build_export_zip", fake_build):
                built: list[tuple[int, str]] = []
                ctx = SimpleNamespace(
                    author=SimpleNamespace(id=self.bot.config.admin_user_id), is_app=True, attachment_size_limit=limit,
                    defer=mock.AsyncMock(), respond=mock.AsyncMock(),
                )
                await self.bot.get_command("admin eksport").callback(ctx)
                ctx.respond.assert_awaited_once()
                self.assertEqual([method for method, _ in built], methods)
                self.assertEqual("file" in ctx.respond.call_args.kwargs, sent)
                # niewyslany plik musi zostac, bo wiadomosc kaze go zabrac z kontenera
                path = built[-1][1]
                self.assertEqual(os.listdir(folder.name), [] if sent else [os.path.basename(path)])
                if sent:
                    ctx.respond.call_args.kwargs["file"].close()
                else:
                    self.assertIn(path, ctx.respond.call_args.args[0])
                    os.remove(path)

    async def test_ideas_in_background_need_own_server(self) -> None:
        invent = mock.AsyncMock()
        self.assertIsNone(self.bot.llm.night)
        with mock.patch.object(CipekBot, "guilds", new=[SimpleNamespace(id=GUILD)]), \
                mock.patch.object(self.bot, "_invent_modules", invent), \
                mock.patch("cipereusz_premium.features.ideas._now_local", lambda: datetime(2026, 12, 27, 4, 10)):
            await self.bot.ideas_watchdog.coro(self.bot)
        invent.assert_not_awaited()

    async def test_radio_and_sponsor_on_request(self) -> None:
        channel = FakeChannel(5)
        channel.past = [make_message(1, ZENOBI, "zjadłem karpia", channel)]
        session = SimpleNamespace(voice_client=object(), broadcast=mock.AsyncMock(), speak=mock.AsyncMock())
        self.bot.voice_sessions[GUILD] = session
        said: list[str] = []

        async def say(text: str) -> None:
            said.append(text)

        async def ask(text: str) -> bool:
            return await self.bot._radio_request(channel.guild, channel, KLAKSON, text, say)

        self.assertTrue(await ask("ustaw sponsora Żabka"))
        self.assertTrue(await ask("cipek zmień sponsora na Budex"))
        self.assertTrue(await ask("kto jest sponsorem?"))
        self.assertEqual(said[-1], "sponsorem radia jest Budex")
        self.assertFalse(await ask("co tam"))

        self.answers = ["## WIADOMOŚCI\nzenobi zjadł karpia\n## SPONSOR\nbudex"]
        self.bot.tts.load_extra = mock.AsyncMock()
        with mock.patch("cipereusz_premium.features.radio._fetch_url", side_effect=OSError("brak sieci")):
            self.assertTrue(await ask("cipek puść radio"))
            await ask("puść radio")
        prompt = self.requests[0]["messages"][1]["content"]
        for expected in ("SPONSOR: Budex", "Zenobi: zjadłem karpia", "meteorolog zaginął"):
            self.assertIn(expected, prompt)
        self.assertEqual([segment.text for segment in session.broadcast.await_args.args[0]], ["zenobi zjadł karpia", "budex"])
        self.assertEqual(channel.embeds[0].title, "📻 radio cipereusz")
        self.assertIn("antena stygnie", said[-1])
        self.assertEqual((len(self.requests), self.bot._radio_on), (1, set()))

    async def test_haunting_picks_a_listener_and_is_denied_later(self) -> None:
        state = SimpleNamespace(deaf=False, self_deaf=False)
        rights = SimpleNamespace(view_channel=True, connect=True, speak=True)
        channel = SimpleNamespace(
            voice_states={10: state, 20: SimpleNamespace(deaf=False, self_deaf=True), 30: state}, permissions_for=lambda _me: rights,
        )
        people = {10: ZENOBI, 20: KLAKSON, 30: SimpleNamespace(id=30, display_name="Muzyk", bot=True)}
        guild = SimpleNamespace(id=GUILD, me=object(), voice_channels=[channel], afk_channel=None, get_member=people.get)
        self.bot.tts.warm_up = mock.AsyncMock()
        self.bot.tts.synthesize = mock.AsyncMock(return_value="/tmp/nie-ma-takiego-pliku.wav")
        # bot i ktos z wylaczonym dzwiekiem sie nie licza
        self.assertEqual(await self.bot._haunt(guild, min_people=2), "nie ma kogo nawiedzic")

        self.answers = ["zenobi, lodówka pamięta karpia."]
        with mock.patch("cipereusz_premium.features.voice.VoiceSession.haunt", mock.AsyncMock()) as haunt:
            self.assertEqual(await self.bot._haunt(guild, min_people=1), "")
        haunt.assert_awaited_once()
        self.assertEqual(self.bot.voice_sessions, {})
        note = await self.bot._haunt_note(GUILD, "to ty nas nawiedziłeś w nocy?")
        self.assertIn("lodówka pamięta karpia", note[0])
        self.assertEqual(await self.bot._haunt_note(GUILD, "co tam"), [])

    async def test_voice_reply_quotes_speech_and_speaks_the_same_text(self) -> None:
        channel = FakeChannel(5)
        session = SimpleNamespace(text_channel_id=5, guild=SimpleNamespace(id=GUILD), speak=mock.AsyncMock())
        self.answers = ["pizza z ananasem to zbrodnia"]
        with mock.patch.object(self.bot, "get_channel", return_value=channel):
            await self.bot.reply_to_voice(session, ZENOBI, "cipku co myślisz o pizzy z ananasem")

        self.assertIn("mówi do ciebie na kanale głosowym", self.requests[0]["messages"][-1]["content"])
        self.assertEqual(channel.sent, ["> Zenobi: cipku co myślisz o pizzy z ananasem\npizza z ananasem to zbrodnia"])
        session.speak.assert_awaited_once_with("pizza z ananasem to zbrodnia")

        await self.bot.on_message(make_message(2**60, BOT, channel.sent[0], channel))
        turns = [(turn.username, turn.content) for turn in self.bot.channel_history[5]]
        self.assertEqual(turns, [
            ("Zenobi", "cipku co myślisz o pizzy z ananasem"),
            ("szary cipereuszek", "pizza z ananasem to zbrodnia"),
        ])

    async def _open_gallery(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.bot.gallery.directory = Path(directory.name)
        self.bot.config.meme_reply_chance = 0
        await self.bot.gallery.open()

    @staticmethod
    def _picture_message(message_id: int, author, content: str, channel: FakeChannel, color: str = "red", **extra):
        buffer = io.BytesIO()
        Image.new("RGB", (60, 40), color).save(buffer, "PNG")
        data = buffer.getvalue()
        attachment = SimpleNamespace(
            content_type="image/png", filename="a.png", url="https://cdn.discordapp.com/a.png", size=len(data),
            read=mock.AsyncMock(return_value=data),
        )
        return make_message(message_id, author, content, channel, attachments=[attachment], **extra)

    async def test_archive_saves_author_caption_and_nsfw(self) -> None:
        await self._open_gallery()
        await self.bot.memory.save_profile("20", "Klakson", "trąbi")
        channel = FakeChannel(5)
        channel.is_nsfw = lambda: True
        await self.bot.on_message(self._picture_message(1, ZENOBI, "patrzcie klakson na rowerze", channel))
        await self.bot.on_message(self._picture_message(2, BOT, "moj mem", channel, "blue"))
        await asyncio.gather(*self.bot._archive_tasks)
        [picture] = await self.bot.gallery.find(GUILD)
        self.assertEqual((picture.user_id, picture.caption, picture.nsfw, picture.people),
                         ("10", "patrzcie klakson na rowerze", True, {"20"}))

        # obrazki z linkow tylko przez podglad discorda, nigdy wprost z adresu podanego przez czlowieka
        link = make_message(3, ZENOBI, "http://192.168.0.1/a.png", channel)
        link.embeds = [SimpleNamespace(type="image", image=None, thumbnail=SimpleNamespace(
            url="http://192.168.0.1/a.png", proxy_url="https://images-ext-1.discordapp.net/a.png"))]
        with mock.patch.object(self.bot, "_download_image", mock.AsyncMock(return_value=None)) as download:
            await self.bot._archive_images(link)
        self.assertEqual(download.call_args.args[0], "https://images-ext-1.discordapp.net/a.png")

    async def test_nsfw_and_private_pictures_stay_where_they_belong(self) -> None:
        def place(channel_id: int, viewers: list, nsfw: bool = False):
            return SimpleNamespace(
                id=channel_id, type=discord.ChannelType.text, is_nsfw=lambda: nsfw, guild=guild,
                overwrites={viewer: None for viewer in viewers},
                permissions_for=lambda role: SimpleNamespace(view_channel=role in viewers),
            )

        class Viewer:
            pass

        everyone, staff, bob = Viewer(), Viewer(), Viewer()
        guild = SimpleNamespace(roles=[everyone, staff])
        public, adult = place(1, [everyone, staff]), place(2, [everyone, staff], nsfw=True)
        private, other = place(3, [staff]), place(4, [everyone, staff])
        only_bob = place(6, [bob])
        guild.get_channel_or_thread = {c.id: c for c in (public, adult, private, other, only_bob)}.get
        cases = [(public, other, True), (adult, public, False), (public, adult, True), (adult, adult, True),
                 (private, public, False), (public, private, True), (private, private, True),
                 (private, only_bob, False)]
        for source, target, expected in cases:
            with self.subTest(source=source.id, target=target.id):
                picture = SimpleNamespace(channel_id=source.id, nsfw=source.is_nsfw())
                self.assertEqual(self.bot._can_show(picture, target), expected)
        self.assertFalse(self.bot._can_show(SimpleNamespace(channel_id=99, nsfw=False), public))

    async def test_chat_stats_reach_the_model_in_conversation(self) -> None:
        await self.bot.archive.open()
        self.addAsyncCleanup(self.bot.archive.close)
        channel = FakeChannel(5)
        for number in range(3):
            await self.bot.on_message(make_message(number + 1, KLAKSON, "trąbię", channel))
        await asyncio.gather(*self.bot._archive_tasks)
        self.answers = [("statystyki_czatu", '{"co":"ludzie"}'), "klakson, bo nie ma życia"]
        await self.bot.on_message(make_message(9, ZENOBI, "kto tu najwięcej pisze", channel, mentions=[BOT]))
        [result] = [message for message in self.requests[1]["messages"] if message["role"] == "tool"]
        self.assertIn("1. Klakson: 3 (75%), 2. Zenobi: 1 (25%)", result["content"])
        self.assertEqual(len(channel.sent), 1)

    async def test_model_can_reach_a_tool_missed_by_triggers(self) -> None:
        def offered(request: dict) -> dict[str, str]:
            return {schema["function"]["name"]: schema["function"]["description"] for schema in request["tools"]}

        channel = FakeChannel(5)

        async def pick():
            listed = offered(self.requests[0])["wez_narzedzie"]
            number = re.search(r"(\d+)\. kurs krypto", listed).group(1)
            return "wez_narzedzie", f'{{"numer":{number}}}'

        self.answers = [pick, ("sprawdz_krypto", "{}"), "drogo"]
        with mock.patch.dict(self.bot.tools._tools, sprawdz_krypto=lambda _args: "48484 usd"):
            await self.bot.on_message(make_message(1, ZENOBI, "co tam u satoshiego", channel, mentions=[BOT]))
        self.assertNotIn("sprawdz_krypto", offered(self.requests[0]))
        self.assertIn("sprawdz_krypto", offered(self.requests[1]))
        self.assertEqual(self.requests[2]["messages"][-1]["content"], "48484 usd")
        self.assertEqual(channel.sent, ["drogo"])

    async def test_meme_tool_uses_archive_and_sends_file(self) -> None:
        await self._open_gallery()
        channel = FakeChannel(5)
        await self.bot._archive_images(self._picture_message(1, KLAKSON, "moj rower", channel))
        [picture] = await self.bot.gallery.find(GUILD)
        self.answers = [("make_meme", f'{{"image_id":{picture.id},"text":"kiedy rower","font":"lobster","animation":"zoom"}}'), "prosze"]
        await self.bot.on_message(make_message(2, ZENOBI, "zrób mema z klaksona", channel, mentions=[BOT]))
        self.assertIn(f"- {picture.id}: bez opisu, wysłał(a): Klakson", self.requests[0]["messages"][0]["content"])
        names = {schema["function"]["name"] for schema in self.requests[0]["tools"]}
        self.assertIn("make_meme", names)
        self.assertNotIn("send_image", names)
        self.assertEqual((channel.sent, channel.files[0].filename), (["prosze"], "mem.gif"))
        self.assertEqual(await self.bot.gallery.find(GUILD, rested=True), [])

    async def test_meme_is_made_even_when_model_ignores_the_tool(self) -> None:
        await self._open_gallery()
        channel = FakeChannel(5)
        message = self._picture_message(1, ZENOBI, "przerób to na mema", channel, mentions=[BOT])
        self.answers = ["poniedziałek rano"]
        await self.bot.on_message(message)
        await asyncio.gather(*self.bot._archive_tasks)
        self.assertEqual((channel.sent, channel.files[0].filename), ([""], "mem.jpg"))

        self.answers = ["no śmieszny"]
        await self.bot.on_message(make_message(2, ZENOBI, "fajny ten mem", channel, mentions=[BOT]))
        # sama wzmianka: narzedzie jest, ale mema na sile nie ma
        self.assertEqual((channel.sent[-1], len(channel.files)), ("no śmieszny", 1))
        self.assertIn("make_meme", str(self.requests[-1].get("tools")))

    async def test_meme_request_with_empty_archive_uses_kranus(self) -> None:
        await self._open_gallery()
        channel = FakeChannel(5)
        buffer = io.BytesIO()
        frames = [Image.new("RGB", (60, 40), color) for color in ("red", "blue")]
        frames[0].save(buffer, "GIF", save_all=True, append_images=frames[1:], duration=80)
        self.answers = [("make_meme", '{"image_id":0,"text":"nocna zmiana"}'), "masz"]
        with mock.patch.object(self.bot, "_pick_image_url", mock.AsyncMock(return_value="https://kranus.pro/fotki/1.gif")), \
                mock.patch.object(self.bot, "_fetch_image_bytes", mock.AsyncMock(return_value=buffer.getvalue())):
            await self.bot.on_message(make_message(1, ZENOBI, "dawaj kurwa mema", channel, mentions=[BOT]))
        self.assertEqual((channel.sent, channel.files[0].filename), (["masz"], "mem.gif"))
        self.assertEqual(self.requests[0]["messages"][-1]["content"][1]["type"], "image_url")

    def test_meme_requests_are_recognized(self) -> None:
        cases = {
            True: ("zrób meme", "zrob nowy obrazek", "zrób memka", "jeszcze jednego mema", "chce mema", "przerób to zdjęcie",
                   "nowego mema", "wygeneruj obrazek", "mema poproszę", "animuj to", "dawaj kurwa mema", "zrob z tego gifa"),
            False: ("fajny ten mem", "kto zrobił tego mema", "co robisz", "nie chce mema", "nie rób mema", "wrzuć gifa",
                    "wyślij obrazek", "jeszcze nie widziałem w życiu tego mema", "zrób raport", "memory leak"),
        }
        for expected, texts in cases.items():
            for text in texts:
                with self.subTest(text=text):
                    asked = bool(_MEME_REQUEST_RE.search(fold(text))) and not _NO_MEME_RE.search(fold(text))
                    self.assertEqual(asked, expected)

    def test_effect_requests_are_recognized(self) -> None:
        cases = {
            "smazony": ("przysmaż to", "usmaż to zdjęcie", "daj więcej saturacji", "zrób z tego deep fried", "zrób smażonego mema"),
            "spalony": ("przepal ten obrazek", "przepal to"),
            "przester": ("daj przester", "zrób mema z przesterem", "dodaj glitcha"),
            "": ("nie smaż tego", "usmaż jajka", "smażony kebab jest dobry", "gitara z przesterem", "zrób mema o smażeniu"),
        }
        for expected, texts in cases.items():
            for text in texts:
                with self.subTest(text=text):
                    folded = fold(text)
                    asked = bool(_EFFECT_REQUEST_RE.search(folded)) and not _NO_MEME_RE.search(folded)
                    self.assertEqual(_wanted_effect(folded) if asked else "", expected)

    async def test_effect_request_fries_picture_also_from_own_message(self) -> None:
        await self._open_gallery()
        channel = FakeChannel(5)
        own = self._picture_message(1, BOT, "mój mem", channel)
        self.bot._referenced_message = mock.AsyncMock(return_value=own)
        # model nie uzyl narzedzia: obrazek i tak jest przysmazony, a jego tekst zostaje komentarzem
        self.answers = ["chrupiące"]
        with mock.patch("cipereusz_premium.features.memes.render_meme", return_value=(b"x", "mem.jpg")) as render:
            await self.bot.on_message(make_message(2, ZENOBI, "przysmaż to", channel, mentions=[BOT]))
            self.assertEqual(render.call_args.args[1:], ("", "anton", "brak", "smazony"))
            self.assertEqual((channel.sent, channel.files[0].filename), (["chrupiące"], "mem.jpg"))

            self.answers = [("make_meme", '{"image_id":0,"text":"","effect":"spalony"}'), "masz"]
            await self.bot.on_message(make_message(3, ZENOBI, "przysmaż to jeszcze mocniej", channel, mentions=[BOT]))
            self.assertEqual(render.call_args.args[-1], "spalony")

    async def test_describing_takes_a_break_after_failure(self) -> None:
        await self._open_gallery()
        channel = FakeChannel(5)
        for index, color in enumerate(("red", "blue", "green")):
            await self.bot._archive_images(self._picture_message(index, ZENOBI, "", channel, color))
        with mock.patch.object(self.bot.llm, "describe_image", mock.AsyncMock(return_value="")) as describe:
            await self.bot.describe_images.coro(self.bot)
            await self.bot.describe_images.coro(self.bot)
            self.assertEqual(describe.await_count, 1)
            self.bot._describe_after = 0
            describe.return_value = "opis"
            await self.bot.describe_images.coro(self.bot)
        self.assertEqual(await self.bot.gallery.count(), (3, 2))

    async def test_meme_request_says_why_it_is_impossible(self) -> None:
        channel = FakeChannel(5)
        await self.bot.on_message(make_message(1, ZENOBI, "zrob mema", channel, mentions=[BOT]))
        self.assertIn("MEMES_ENABLED", channel.sent[-1])

        await self._open_gallery()
        channel.guild.me = channel.guild.me or BOT
        channel.permissions_for = lambda _who: SimpleNamespace(send_messages=True, attach_files=False, view_channel=True)
        await self.bot.on_message(self._picture_message(2, ZENOBI, "zrob mema", channel, mentions=[BOT]))
        self.assertIn("załączanie plików", channel.sent[-1])

        channel = FakeChannel(6)
        with mock.patch.object(self.bot, "_pick_image_url", mock.AsyncMock(return_value="")), \
                mock.patch.object(self.bot.gallery, "find", mock.AsyncMock(return_value=[])):
            await self.bot.on_message(make_message(3, ZENOBI, "zrob mema", channel, mentions=[BOT]))
        self.assertIn("wrzuć jakiś obrazek", channel.sent[-1])
        self.assertEqual((self.requests, channel.files), ([], []))

    async def test_slow_openrouter_answer_is_cut_off(self) -> None:
        self._crowded_openrouter()

        async def create(**_kwargs):
            await asyncio.sleep(30)

        self.bot.llm.openrouter.chat.completions.create = create
        self.answers = ["z groqa"]
        self.bot.llm.reply_wait = 0.05
        self.assertEqual(await asyncio.wait_for(self._ask(), 5), "z groqa")

    async def test_random_ping_can_be_a_meme(self) -> None:
        await self._open_gallery()
        self.bot.config.meme_random_chance = 1
        self.bot.config.random_image_chance = 0
        channel = FakeChannel(5)
        await self.bot.on_message(self._picture_message(1, ZENOBI, "ja na rybach", channel))
        await asyncio.gather(*self.bot._archive_tasks)
        self.answers = ["bangers | trzesienie | ryba tez cie nie chce", "drugi raz bez mema"]
        with mock.patch.object(self.bot, "get_channel", return_value=channel):
            await self.bot._run_random_ping(channel.guild, channel)
            await self.bot._run_random_ping(channel.guild, channel)
        self.assertEqual(channel.sent, ["<@10>", "<@10> drugi raz bez mema"])
        self.assertEqual([file.filename for file in channel.files], ["mem.gif"])

    async def test_pictures_are_described_through_openrouter_only(self) -> None:
        await self._open_gallery()
        sent = self._fake_openrouter("Czerwony prostokąt.")
        self.bot.llm.openrouter_vision_model = "google/gemma-4-31b-it:free"
        await self.bot._archive_images(self._picture_message(1, ZENOBI, "", FakeChannel(5)))
        await self.bot.describe_images.coro(self.bot)
        self.assertEqual((await self.bot.gallery.find(GUILD))[0].description, "Czerwony prostokąt.")
        self.assertEqual((sent[0]["model"], self.requests), ("google/gemma-4-31b-it:free", []))

    async def test_pictures_are_described_at_home_only_at_night(self) -> None:
        await self._open_gallery()
        cloud = self._fake_openrouter("z chmury")
        self.bot.llm.openrouter_vision_model = "google/gemma-4-31b-it:free"
        self.bot.config.image_describe_daily = 0
        hour = 14
        night = NightModel("http://x/v1", "bielik", (3, 9), lambda: datetime(2026, 12, 28, hour), think="low", vision_model="qwen3-vl:4b")
        night.ping = mock.AsyncMock(return_value=True)
        night.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=self._create)))
        self.bot.llm.night = night
        await self.bot._archive_images(self._picture_message(1, ZENOBI, "", FakeChannel(5)))
        await self.bot.describe_images.coro(self.bot)
        self.assertEqual((await self.bot.gallery.count(), self.requests), ((1, 0), []))

        hour = 4
        self.answers = ["Czerwony\nprostokąt."]
        await self.bot.describe_images.coro(self.bot)
        self.assertEqual((await self.bot.gallery.find(GUILD))[0].description, "Czerwony prostokąt.")
        self.assertEqual((self.requests[0]["model"], self.requests[0]["reasoning_effort"], cloud), ("qwen3-vl:4b", "none", []))

    async def test_send_image_takes_matching_picture_from_archive(self) -> None:
        await self._open_gallery()
        channel = FakeChannel(5)
        await self.bot._archive_images(self._picture_message(1, KLAKSON, "moj rower", channel))
        await self.bot._archive_images(self._picture_message(2, KLAKSON, "kebab", channel, "blue"))
        self.answers = [("send_image", '{"topic":"rower"}'), "masz"]
        await self.bot.on_message(make_message(3, ZENOBI, "wrzuć obrazek z rowerem", channel, mentions=[BOT]))
        self.assertIn("moj rower", self.requests[1]["messages"][-1]["content"])
        self.assertEqual((channel.sent, channel.files[0].filename), (["masz"], "obrazek.png"))
        self.assertEqual([left.caption for left in await self.bot.gallery.find(GUILD, rested=True)], ["kebab"])

    async def test_spontaneous_picture_comes_from_archive_unless_hidden(self) -> None:
        await self._open_gallery()
        channel = FakeChannel(5)
        for index, color in enumerate(("red", "blue")):
            await self.bot._archive_images(self._picture_message(index, KLAKSON, "", channel, color))
        with mock.patch.object(self.bot, "_pick_image_url", mock.AsyncMock(return_value="https://kranus.pro/1.gif")), \
                mock.patch("cipereusz_premium.features.memes._ARCHIVE_SHARE", 1):
            self.assertTrue(await self.bot._maybe_send_image_message(channel, chance=1, ping_user_id="10"))
            with mock.patch.object(self.bot, "_can_show", return_value=False):
                await self.bot._maybe_send_image_message(channel, chance=1)
            await self.bot._maybe_send_image_message(channel, chance=1)
            # oba obrazki odpoczywaja, wiec zostaje kranus
            await self.bot._maybe_send_image_message(channel, chance=1)
        self.assertEqual(channel.sent, ["<@10>", "https://kranus.pro/1.gif", "", "https://kranus.pro/1.gif"])
        self.assertEqual(len(channel.files), 2)


if __name__ == "__main__":
    unittest.main()
