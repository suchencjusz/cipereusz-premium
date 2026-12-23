from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from cipereusz_premium.radio import (
    Segment, asks_sponsor, describe_weather, new_sponsor, parse_script, stops_radio, wants_radio, write_jingle,
)
from cipereusz_premium.voice import VoiceSession

SCRIPT = """
## WIADOMOŚCI
tu radio cipereusz. zenobi zjadł karpia.
## **Pogoda**
zimno
i mokro
## SPORT
## SPONSOR:
żabka, bo tak
## POŻEGNANIE
pa
"""


class TestRadio(unittest.TestCase):
    def test_requests_in_plain_words(self) -> None:
        for text in ("cipek puść radio", "cipku włącz nam to radio", "chcę radio", "cipek chcesz puścić radio",
                     "dawaj radio cipereusz", "radio proszę", "zrób audycję w radiu, włącz radio"):
            with self.subTest(text=text):
                self.assertTrue(wants_radio(text))
        for text in ("słuchałem radia w aucie", "cipek wyłącz radio", "nie chcę radia", "nie puszczaj radia", "co tam"):
            with self.subTest(text=text):
                self.assertFalse(wants_radio(text))
        self.assertTrue(stops_radio("cipek wyłącz to radio"))
        self.assertFalse(stops_radio("puść radio"))

    def test_sponsor_in_plain_words(self) -> None:
        for text, name in (
            ("cipek ustaw sponsora Żabka", "Żabka"),
            ("cipek zmień sponsora radia na Budex u Topola!", "Budex u Topola"),
            ("ustaw mi sponsora: kebab u Zenka", "kebab u Zenka"),
            ("od dziś sponsorem radia jest Biedronka", "Biedronka"),
            ("niech sponsorem będzie mój stary.", "mój stary"),
            ("kto jest sponsorem radia?", ""), ("sponsor mi nie zapłacił", ""), ("ustaw budzik", ""),
        ):
            with self.subTest(text=text):
                self.assertEqual(new_sponsor(text), name)
        self.assertTrue(asks_sponsor("cipek kto jest sponsorem radia"))
        self.assertLessEqual(len(new_sponsor("ustaw sponsora " + "bardzo długa nazwa " * 50)), 153)

    def test_script_sections_have_their_voices(self) -> None:
        segments = parse_script(SCRIPT)
        self.assertEqual([s.text for s in segments], ["tu radio cipereusz. zenobi zjadł karpia.", "zimno i mokro", "żabka, bo tak", "pa"])
        self.assertIsNone(segments[0].voice)
        self.assertEqual(len({s.voice for s in segments}), 3)
        self.assertEqual(parse_script("nie umiem"), [])

    def test_weather_and_jingle(self) -> None:
        payload = {
            "current_condition": [{"lang_pl": [{"value": "Zamglenie"}], "temp_C": "3", "FeelsLikeC": "0", "windspeedKmph": "10"}],
            "weather": [{}, {"mintempC": "-2", "maxtempC": "4"}],
        }
        self.assertEqual(
            describe_weather(json.dumps(payload)),
            "teraz: Zamglenie, 3 stopni C, odczuwalna 0, wiatr 10 km/h; jutro od -2 do 4 stopni C",
        )
        with tempfile.NamedTemporaryFile(suffix=".wav") as file:
            write_jingle(file.name)
            with wave.open(file.name) as wav:
                self.assertGreater(wav.getnframes() / wav.getframerate(), 1)


class TestBroadcast(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.played: list[str] = []

        async def synthesize(text: str, voice: str | None = None) -> str:
            path = self.directory / f"{text}-{voice}"
            path.write_text("x")
            return str(path)

        bot = SimpleNamespace(tts=SimpleNamespace(synthesize=synthesize), llm=SimpleNamespace(stats=mock.MagicMock()))
        self.session = VoiceSession(bot, SimpleNamespace(id=1), 5)
        self.session.voice_client = SimpleNamespace(play=self._play, stop=lambda: None)
        patcher = mock.patch("cipereusz_premium.voice.discord.FFmpegPCMAudio", lambda path, options=None: path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.stop_after = ""

    def _play(self, path: str, after) -> None:
        name = Path(path).name
        self.played.append(name)
        if name == self.stop_after:
            self.session.stop_broadcast()
        after(None)

    async def _broadcast(self) -> bool:
        jingle = self.directory / "dzyngiel"
        jingle.write_text("x")
        return await self.session.broadcast([Segment("", "a", None), Segment("", "b", "gosia"), Segment("", "c", None)], str(jingle))

    async def test_plays_everything_in_order_and_cleans_up(self) -> None:
        self.assertTrue(await self._broadcast())
        self.assertEqual(self.played, ["dzyngiel", "a-None", "b-gosia", "c-None"])
        self.assertEqual((self.session.busy, self.session.on_air), (False, False))
        self.assertEqual(list(self.directory.iterdir()), [])

    async def test_can_be_stopped(self) -> None:
        self.stop_after = "a-None"
        await self._broadcast()
        await asyncio.sleep(0.05)
        self.assertEqual(self.played, ["dzyngiel", "a-None"])
        self.assertEqual(list(self.directory.iterdir()), [])
        self.assertFalse(self.session.stop_broadcast())


if __name__ == "__main__":
    unittest.main()
