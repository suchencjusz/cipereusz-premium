import io
import json
import os
import tempfile
import unittest
from unittest import mock

try:
    from PIL import Image

    from cipereusz_premium import storm
    from cipereusz_premium.bot import CipekBot
    from cipereusz_premium.config import load_config
except ImportError as exc:
    raise unittest.SkipTest(f"brak zaleznosci: {exc}")

# o 21:00 NOAA zaczyna nowe okno i liczy od zera
NOAA = json.dumps([
    {"time_tag": "2026-12-24T17:50:00", "kp_index": 7, "estimated_kp": 7.0, "kp": "7Z"},
    {"time_tag": "2026-12-24T20:55:00", "kp_index": 6, "estimated_kp": 5.67, "kp": "6M"},
    {"time_tag": "2026-12-24T21:01:00", "kp_index": 0, "estimated_kp": 0.33, "kp": "0P"},
    {"time_tag": "2026-12-24T21:02:00", "kp_index": None, "estimated_kp": None, "kp": None},
])


class TestStorm(unittest.TestCase):
    def test_highest_reading_of_last_3_hours(self) -> None:
        self.assertEqual(storm.parse_kp(NOAA), storm.Reading(5.67, 1798146060))
        with self.assertRaises(ValueError):
            storm.parse_kp("[]")

    def test_noaa_scale(self) -> None:
        for kp, text in ((0, "spokój"), (4.33, "niespokojnie"), (4.67, "G1"), (5.33, "G1"), (7, "G3"), (8.67, "G4"), (9, "G5")):
            self.assertIn(text, storm.describe(kp))

    def test_stronger_storm_means_more_chaos(self) -> None:
        shares = [storm.chaos(kp) for kp in (0, 3, 5, 9)]
        self.assertEqual(shares, sorted(shares))
        self.assertLess(shares[0], 0.05)
        self.assertGreater(shares[-1], 0.7)

    def test_calm_is_green_and_storm_is_red(self) -> None:
        with mock.patch.object(storm, "SIZE", 100):
            calm, wild = (Image.open(io.BytesIO(storm.render(kp))) for kp in (0, 9))
        self.assertEqual(calm.size, (100, 100))
        red, green, _ = calm.resize((1, 1), Image.Resampling.BOX).getpixel((0, 0))
        self.assertGreater(green, red)
        red, green, _ = wild.resize((1, 1), Image.Resampling.BOX).getpixel((0, 0))
        self.assertGreater(red, green)


class TestBotStorm(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = {"TOKEN_DISCORD": "x", "GROQ_API_KEY": "x", "DATABASE_PATH": f"{directory.name}/db.sqlite3"}
        with mock.patch.dict(os.environ, env):
            self.bot = CipekBot(load_config())
        self.addAsyncCleanup(self.bot.llm.client.close)
        patcher = mock.patch.object(storm, "SIZE", 100)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_current_reading(self) -> None:
        with mock.patch("cipereusz_premium.features.storm._fetch_url", return_value=NOAA):
            reply = await self.bot._storm_reply()
        field = reply["embed"].fields[0]
        self.assertEqual(field.name, "Kp 5,67")
        self.assertIn("<t:1798146060:t>", field.value)
        self.assertEqual(reply["file"].filename, "fraktal.png")

    async def test_noaa_down_but_own_kp_works(self) -> None:
        with mock.patch("cipereusz_premium.features.storm._fetch_url", side_effect=OSError("lezy")):
            self.assertIn("NOAA nie odpowiada", (await self.bot._storm_reply())["content"])
            reply = await self.bot._storm_reply(9)
        self.assertEqual(reply["embed"].fields[0].name, "Kp 9")
        self.assertIn("nie jest aktualny", reply["embed"].fields[0].value)


if __name__ == "__main__":
    unittest.main()
