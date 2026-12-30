import io
import unittest
import wave
from array import array
from types import SimpleNamespace
from unittest import mock

try:
    import discord

    from cipereusz_premium.stt import STT_PROMPT, SpeechToText, addresses_bot, tells_to_leave, told_aloud_to_leave, to_wav, to_whisper_audio
    from cipereusz_premium.voice import SpeechCollector, VoiceSession
except ImportError as exc:
    raise unittest.SkipTest(f"brak zaleznosci: {exc}")

ZENOBI = SimpleNamespace(id=10, display_name="Zenobi", bot=False)


def pcm(seconds: float, level: int) -> bytes:
    """Stereo 48 kHz o stalej glosnosci."""
    return array("h", [level, -level] * int(48000 * seconds)).tobytes()


class TestAddressesBot(unittest.TestCase):
    def test_only_direct_address(self) -> None:
        for text in ("cipereuszu co tam", "hej cipuś", "Cipek, powiedz coś", "cypereusz słyszysz",
                     "cipusiu", "dzięki cipku", "Cipereusz!"):
            with self.subTest(text=text):
                self.assertTrue(addresses_bot(text))
        for text in ("ale cipka", "co za cipa", "precyzyjny", "", "dziękuję za obejrzenie"):
            with self.subTest(text=text):
                self.assertFalse(addresses_bot(text))


class TestTellsToLeave(unittest.TestCase):
    def test_only_when_told_to_leave(self) -> None:
        for text in ("cipek wypierdalaj", "Cipek, wyjdź!", "cipek wyjdź z kanału", "wypierdalaj cipku", "cipek spierdalaj stąd",
                     "cipek wypad", "cipek wypad z kanału", "cipek no to wypad stąd", "Cipek, wypad z głosowego", "wypad cipek", "cipek mam dość, wyjdź"):
            with self.subTest(text=text):
                self.assertTrue(tells_to_leave(text))
        for text in ("wypierdalaj", "wyjdź", "cipek nie wychodź", "cipek nie wypierdalaj", "cipek kiedy wyjdziesz",
                     "cipek jak był wypad", "cipek planuję wypad w góry", "cipek, wypad na piwo?", "cipek elo"):
            with self.subTest(text=text):
                self.assertFalse(tells_to_leave(text))


    def test_forgives_misheard_words(self) -> None:
        # tak lokalny whisper zapisal te rozkazy z syntezatora
        for text in ("Cipek wypierdalej.", "Cipereusz wypierdala.", "Cipek spier dalej.", "Cipek, wejdź.",
                     "Cipek, wyjść z kanału.", "Cipek, wyć z kanału.", "Cipek, gwypad.", "Cipek wypierdala istą."):
            with self.subTest(text=text):
                self.assertTrue(told_aloud_to_leave(text))
        for text in ("Cipek, nie wypierdalej.", "cipek co ty odpierdalasz", "cipek ona odpierdala", "cipek wejdź na stronę",
                     "cipek, jak wyjść z długów", "cipek elo", "wypierdalej", "cipek pierdolisz"):
            with self.subTest(text=text):
                self.assertFalse(told_aloud_to_leave(text))


class TestSpeechCollector(unittest.TestCase):
    def test_cuts_speech_after_silence_and_skips_noise(self) -> None:
        collector = SpeechCollector()
        collector.feed(ZENOBI, pcm(0.3, 50), now=0.0)  # szum przed mowa nie zaczyna wypowiedzi
        self.assertEqual(collector.ready(5.0), [])

        for step in range(50):  # sekunda mowy w ramkach po 20 ms
            collector.feed(ZENOBI, pcm(0.02, 3000), now=step * 0.02)
        self.assertEqual(collector.ready(1.2), [])  # jeszcze za krotka cisza
        [(user, audio)] = collector.ready(2.0)
        self.assertIs(user, ZENOBI)
        self.assertAlmostEqual(len(audio) / (48000 * 4), 1.0, places=2)

    def test_too_short_is_dropped_and_too_long_is_cut(self) -> None:
        collector = SpeechCollector()
        collector.feed(ZENOBI, pcm(0.3, 3000), now=0.0)
        self.assertEqual(collector.ready(2.0), [])
        collector.feed(ZENOBI, pcm(16, 3000), now=10.0)
        self.assertEqual(len(collector.ready(10.0)), 1)

    def test_zeros_mean_broken_decryption(self) -> None:
        collector = SpeechCollector()
        collector.feed(ZENOBI, pcm(20, 0), now=0.0)
        self.assertTrue(collector.looks_encrypted())

    def test_wav_is_mono(self) -> None:
        with wave.open(io.BytesIO(to_wav(pcm(1, 1000)))) as wav:
            self.assertEqual((wav.getnchannels(), wav.getframerate(), wav.getnframes()), (1, 48000, 48000))


class TestSpeechToText(unittest.IsolatedAsyncioTestCase):
    def _stt(self, mode: str, local: str, groq: str | Exception) -> SpeechToText:
        config = SimpleNamespace(
            voice_stt=mode, voice_stt_language="pl", voice_stt_local_model="base",
            voice_stt_threads=2, voice_stt_model_dir="/tmp",
        )
        groq_mock = mock.AsyncMock(side_effect=groq) if isinstance(groq, Exception) else mock.AsyncMock(return_value=groq)
        stt = SpeechToText(config, SimpleNamespace(transcribe_audio=groq_mock))
        if stt.local is not None:
            stt.local.transcribe = mock.AsyncMock(return_value=local)
        return stt

    async def test_hybrid_sends_to_groq_only_speech_for_bot(self) -> None:
        stt = self._stt("hybrid", local="no i co z tą pizzą", groq="nie powinno")
        self.assertEqual(await stt.hear(pcm(1, 3000)), "")
        stt.llm.transcribe_audio.assert_not_awaited()

        stt = self._stt("hybrid", local="cipereuszu co ty na pizze", groq="Cipereuszu, co ty na pizzę?")
        self.assertEqual(await stt.hear(pcm(1, 3000)), "Cipereuszu, co ty na pizzę?")
        self.assertEqual(stt.llm.transcribe_audio.call_args.kwargs["prompt"], STT_PROMPT)

        stt = self._stt("hybrid", local="cipek co tam", groq=RuntimeError("limit"))
        self.assertEqual(await stt.hear(pcm(1, 3000)), "cipek co tam")

    async def test_leaving_needs_no_groq_unless_the_name_is_unclear(self) -> None:
        stt = self._stt("hybrid", local="Cipek wypierdalej.", groq="nie powinno")
        self.assertEqual(await stt.hear(pcm(1, 3000), only_leave=True), "Cipek wypierdalej.")
        stt.llm.transcribe_audio.assert_not_awaited()

        stt = self._stt("hybrid", local="Wypierdala i cipe.", groq="Wypierdalaj, cipek!")
        self.assertEqual(await stt.hear(pcm(1, 3000), only_leave=True), "Wypierdalaj, cipek!")
        stt = self._stt("hybrid", local="Wypierdala i cipe.", groq="wypierdalaj, cipo")
        self.assertEqual(await stt.hear(pcm(1, 3000)), "")

        stt = self._stt("hybrid", local="Cipek, wepak.", groq="Cipek, wypad!")
        self.assertEqual(await stt.hear(pcm(1, 3000), only_leave=True), "Cipek, wypad!")

        stt = self._stt("hybrid", local="cipek a co ty w ogóle sądzisz o pizzy", groq="nie powinno")
        self.assertEqual(await stt.hear(pcm(1, 3000), only_leave=True), "")
        stt.llm.transcribe_audio.assert_not_awaited()

    async def test_local_and_groq_modes(self) -> None:
        stt = self._stt("local", local="cipek co tam", groq="nie powinno")
        self.assertEqual(await stt.hear(pcm(1, 3000)), "cipek co tam")
        stt.llm.transcribe_audio.assert_not_awaited()

        stt = self._stt("groq", local="", groq="cipku słyszysz")
        self.assertIsNone(stt.local)
        self.assertEqual(await stt.hear(pcm(1, 3000)), "cipku słyszysz")

        for heard in ("no i co", STT_PROMPT):
            stt = self._stt("groq", local="", groq=heard)
            self.assertEqual(await stt.hear(pcm(1, 3000)), "")

    def test_whisper_audio_is_16khz_mono(self) -> None:
        audio = to_whisper_audio(pcm(1, 16384))
        self.assertEqual(len(audio), 16000)
        self.assertAlmostEqual(float(abs(audio).max()), 0.5, places=3)


class TestVoiceSession(unittest.IsolatedAsyncioTestCase):
    def _session(self, heard: str) -> VoiceSession:
        bot = SimpleNamespace(stt=SimpleNamespace(hear=mock.AsyncMock(return_value=heard)), reply_to_voice=mock.AsyncMock(),
                              leave_when_told=mock.AsyncMock())
        return VoiceSession(bot, SimpleNamespace(id=1), text_channel_id=5)

    async def test_replies_only_when_addressed(self) -> None:
        session = self._session("cipereuszu co sądzisz o pizzy")
        await session.handle_speech(ZENOBI, pcm(1, 3000))
        session.bot.reply_to_voice.assert_awaited_once_with(session, ZENOBI, "cipereuszu co sądzisz o pizzy")
        self.assertFalse(session.busy)

        session = self._session("")
        await session.handle_speech(ZENOBI, pcm(1, 3000))
        session.bot.reply_to_voice.assert_not_awaited()

    async def test_unknown_speaker_gets_a_name(self) -> None:
        session = self._session("cipek elo")
        session.guild = SimpleNamespace(get_member=lambda _id: None, fetch_member=mock.AsyncMock(return_value=ZENOBI))
        await session.handle_speech(discord.Object(id=10), pcm(1, 3000))
        session.guild.fetch_member.assert_awaited_once_with(10)
        session.bot.reply_to_voice.assert_awaited_once_with(session, ZENOBI, "cipek elo")

    async def test_busy_bot_only_listens_for_being_told_to_leave(self) -> None:
        session = self._session("cipek co tam")
        session.busy = True
        await session.handle_speech(ZENOBI, pcm(1, 3000))
        session.bot.reply_to_voice.assert_not_awaited()
        session.bot.leave_when_told.assert_not_awaited()

        session = self._session("cipek wypierdalaj")
        session.busy = True
        await session.handle_speech(ZENOBI, pcm(1, 3000))
        session.bot.stt.hear.assert_awaited_once_with(mock.ANY, only_leave=True)
        session.bot.leave_when_told.assert_awaited_once_with(session, ZENOBI, "cipek wypierdalaj")


if __name__ == "__main__":
    unittest.main()
