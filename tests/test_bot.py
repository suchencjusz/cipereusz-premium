import asyncio
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

try:
    import discord
    import httpx
    import openai
    from groq import RateLimitError

    from cipereusz_premium.bot import CipekBot
    from cipereusz_premium.config import load_config
    from cipereusz_premium.llm import _must_reason
    from cipereusz_premium.memory import MessageRecord
    from cipereusz_premium.persona import REPLY_REMINDER
except ImportError as exc:
    raise unittest.SkipTest(f"brak zaleznosci: {exc}")

GUILD = 1
BOT = SimpleNamespace(id=999, display_name="szary cipereuszek", bot=True)
ZENOBI = SimpleNamespace(id=10, display_name="Zenobi", bot=False)
KLAKSON = SimpleNamespace(id=20, display_name="Klakson", bot=False)


class FakeTyping:
    async def __aenter__(self) -> None: ...

    async def __aexit__(self, *_: object) -> None: ...


class FakeChannel:
    def __init__(self, channel_id: int, past: list | None = None) -> None:
        self.id = channel_id
        self.past = past or []
        self.sent: list[str] = []
        self.history_args: dict = {}
        self.guild = SimpleNamespace(id=GUILD, me=object(), get_member=lambda _id: None)

    def typing(self) -> FakeTyping:
        return FakeTyping()

    def permissions_for(self, _member: object) -> SimpleNamespace:
        return SimpleNamespace(send_messages=True)

    async def send(self, content: str) -> None:
        self.sent.append(content)

    async def history(self, **kwargs: object):
        self.history_args = kwargs
        for message in reversed(self.past):
            yield message

    async def fetch_message(self, message_id: int):
        return next(message for message in self.past if message.id == message_id)


def make_message(message_id: int, author, content: str, channel: FakeChannel, **extra) -> SimpleNamespace:
    async def reply(text: str, mention_author: bool = True) -> None:
        channel.sent.append(text)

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
            "RANDOM_CHANNEL_ID": "0",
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
        self.assertEqual(channel.sent, ["no i dobrze"])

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
        self.assertEqual(channel.sent, ["<@10> mistrzowski film https://a.pl/X.gif"])

    async def test_fallback_text_stays_out_of_history(self) -> None:
        channel = FakeChannel(5)
        self.answers = ["<@10>"]
        await self.bot.on_message(make_message(1, ZENOBI, "siema", channel, mentions=[BOT]))
        self.assertEqual(channel.sent, ["no i sie zesralo"])
        await self.bot.on_message(make_message(2, BOT, channel.sent[0], channel))
        self.assertEqual([turn.message_id for turn in self.bot.channel_history[5]], [1])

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

    async def test_small_talk_sends_no_tools_and_question_about_past_searches_memory(self) -> None:
        channel = FakeChannel(5)
        await self.bot.memory.add_lore(GUILD, "dlug", "Filip wisi cipkowi pięćdziesiąt złotych", ["30"])
        entries = await self.bot.memory.search_lore(GUILD, "złotych")
        await self.bot.memory.mark_used(entries, "filip wisi pięćdziesiąt złotych")
        self.answers = ["no elo", "filip"]
        await self.bot.on_message(make_message(1, ZENOBI, "siema", channel, mentions=[BOT]))
        self.assertNotIn("tools", self.requests[0])
        await self.bot.on_message(make_message(2, ZENOBI, "kto ci wisi te złotych", channel, mentions=[BOT]))
        self.assertIn("Filip wisi cipkowi", self.requests[1]["messages"][0]["content"])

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
        payload = SimpleNamespace(emoji="⭐", guild_id=GUILD, channel_id=5, message_id=2)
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
            responses.append(content if content is not None else kwargs.get("embed"))

        async def defer(**_kwargs) -> None: ...

        return SimpleNamespace(
            author=author, guild=channel.guild, channel=channel, respond=respond, defer=defer,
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

        await self.bot.get_command("zapomnij").callback(ctx, str(entry.id), None)
        await self.bot.get_command("zapomnij").callback(ctx, "wszystko", KLAKSON)
        self.assertEqual(ctx.responses[1:], ["zapominac moze tylko admin bota"] * 2)
        self.assertIsNotNone(await self.bot.memory.get_profile("20"))

        admin = SimpleNamespace(id=self.bot.config.admin_user_id, display_name="admin", bot=False)
        ctx = self._ctx(admin, channel)
        await self.bot.get_command("zapomnij").callback(ctx, str(entry.id), None)
        await self.bot.get_command("zapomnij").callback(ctx, "wszystko", KLAKSON)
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

if __name__ == "__main__":
    unittest.main()
