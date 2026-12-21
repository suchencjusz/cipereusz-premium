import io
import unittest
import wave
from array import array
from types import SimpleNamespace
from unittest import mock

try:
    from cipereusz_premium.voice import STT_PROMPT, SpeechCollector, VoiceSession, addresses_bot, to_wav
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


class TestVoiceSession(unittest.IsolatedAsyncioTestCase):
    def _session(self, heard: str) -> VoiceSession:
        bot = SimpleNamespace(
            config=SimpleNamespace(voice_stt_language="pl"),
            llm=SimpleNamespace(transcribe_audio=mock.AsyncMock(return_value=heard)),
            reply_to_voice=mock.AsyncMock(),
        )
        return VoiceSession(bot, SimpleNamespace(id=1), text_channel_id=5)

    async def test_replies_only_when_addressed(self) -> None:
        session = self._session("cipereuszu co sądzisz o pizzy")
        await session.handle_speech(ZENOBI, pcm(1, 3000))
        session.bot.reply_to_voice.assert_awaited_once_with(session, ZENOBI, "cipereuszu co sądzisz o pizzy")
        self.assertEqual(session.bot.llm.transcribe_audio.call_args.kwargs["prompt"], STT_PROMPT)
        self.assertFalse(session.busy)

        for heard in ("no i co z tą pizzą", STT_PROMPT):
            session = self._session(heard)
            await session.handle_speech(ZENOBI, pcm(1, 3000))
            session.bot.reply_to_voice.assert_not_awaited()

    async def test_busy_bot_does_not_even_transcribe(self) -> None:
        session = self._session("cipek")
        session.busy = True
        await session.handle_speech(ZENOBI, pcm(1, 3000))
        session.bot.llm.transcribe_audio.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
