import io
import os
import random
import tempfile
import time
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

try:
    from PIL import Image

    from cipereusz_premium import seismo
    from cipereusz_premium.archive import ArchivedMessage
    from cipereusz_premium.bot import CipekBot
    from cipereusz_premium.config import load_config
except ImportError as exc:
    raise unittest.SkipTest(f"brak zaleznosci: {exc}")

from tests.test_bot import GUILD, ZENOBI, FakeChannel

UTC = timezone.utc
DAY = seismo.SLOTS_PER_DAY
# polnoc utc
START = 20_000 * DAY
USGS = (
    "time,latitude,longitude,depth,mag,magType,place\n"
    '2026-12-23T00:05:05.160Z,-22.3,-66.1,266.6,4.7,mb,"62 km NW of Abra Pampa, Argentina"\n'
    "2026-12-23T07:10:52.179Z,-23.7,179.9,521.7,6.1,mww,south of the Fiji Islands\n"
)


def bursts(days: int, seed: int = 1) -> dict[int, dict[int, int]]:
    """Co dobe wybuch o losowej porze i sile, potem wygasanie jak 1 / (1 + t)."""
    rng = random.Random(seed)
    windows: dict[int, dict[int, int]] = {}
    for day in range(days):
        first, size = START + day * DAY + rng.randrange(DAY - 20), 10 * rng.paretovariate(1.5)
        for lag in range(19):
            count = round(size / (1 + lag))
            if count:
                windows[first + lag] = {5: count}
    return windows


class TestSeismo(unittest.TestCase):
    def test_magnitude_five_happens_once_a_month(self) -> None:
        windows = bursts(300)
        result = seismo.study(windows, START, START + 300 * DAY, UTC)
        big = [t for t in result.tremors(windows) if t.magnitude >= seismo.BIG and t.slot in result.mainshocks]
        self.assertEqual(len(big), 10)

    def test_alarm_level_is_reached_eight_times_a_year(self) -> None:
        windows = bursts(365)
        result = seismo.study(windows, START, START + 365 * DAY, UTC)
        loud = [t for t in result.tremors(windows) if t.magnitude >= result.alarm and t.slot in result.mainshocks]
        self.assertEqual(len(loud), 8)

    def test_the_same_traffic_is_a_tremor_only_when_unusual(self) -> None:
        # w poludnie zawsze 20 wiadomosci, w nocy nic
        windows = {START + day * DAY + 72: {5: 20} for day in range(60)}
        windows |= {START + day * DAY + 73 + i: {5: 20} for day in range(60) for i in range(5)}
        windows |= {START + day * DAY + 18: {5: 40, 6: 2} for day in (10, 40)}
        result = seismo.study(windows, START, START + 60 * DAY, UTC)
        self.assertIsNone(result.tremor(START + 72, {5: 20}))
        night = result.tremor(START + 18, {5: 9, 6: 11})
        self.assertEqual((night.messages, night.channel_id), (20, 6))

    def test_short_or_silent_history_gives_nothing(self) -> None:
        self.assertIsNone(seismo.study(bursts(29), START, START + 29 * DAY, UTC))
        self.assertIsNone(seismo.study({}, START, START + 90 * DAY, UTC))

    def test_b_value_is_recovered(self) -> None:
        rng = random.Random(3)
        # amplitudy o rozkladzie potegowym z wykladnikiem b = 1
        strengths = [seismo.TREMOR * rng.paretovariate(1.0) for _ in range(5000)]
        self.assertAlmostEqual(seismo._b_value(strengths), 1.0, delta=0.05)
        self.assertIsNone(seismo._b_value(strengths[:5]))

    def test_decay_after_burst_is_recovered(self) -> None:
        excess = [0.0] * 1000
        for index in range(0, 1000, 100):
            for lag in range(19):
                excess[index + lag] = 60 / (1 + lag) ** 1.5
        decay = seismo._decay(excess, range(0, 1000, 100))
        self.assertAlmostEqual(decay.p, 1.5)
        self.assertAlmostEqual(decay.after_30, 1 / 8)
        self.assertIsNone(seismo._decay(excess, [0, 100]))

    def test_coupling_sees_real_link_and_ignores_chance(self) -> None:
        result = seismo.study(bursts(200), START, START + 200 * DAY, UTC)
        causes = [seismo.Quake((slot - 1) * seismo.SLOT, 5.0, "x") for slot in result.mainshocks]
        linked = seismo.coupling(result, causes)
        self.assertEqual(linked.hits, linked.mainshocks)
        self.assertLess(linked.p_value, 0.01)

        rng = random.Random(5)
        chances = []
        for _ in range(40):
            quakes = [seismo.Quake((START + rng.random() * 200 * DAY) * seismo.SLOT, 5.0, "x") for _ in range(4000)]
            chances.append(seismo.coupling(result, quakes).p_value)
        # bez zwiazku wynik ponizej 5% ma byc rzadki, a szanse rozlozone po calej skali
        self.assertLessEqual(sum(chance < 0.05 for chance in chances), 6)
        self.assertGreater(max(chances), 0.7)

    def test_quake_after_the_burst_does_not_count(self) -> None:
        result = seismo.study(bursts(60), START, START + 60 * DAY, UTC)
        late = [seismo.Quake((slot + 1) * seismo.SLOT, 5.0, "x") for slot in result.mainshocks[:1]]
        self.assertEqual(seismo.coupling(result, late).hits, 0)

    def test_usgs_csv(self) -> None:
        quakes = seismo.parse_quakes(USGS)
        self.assertEqual([quake.magnitude for quake in quakes], [4.7, 6.1])
        self.assertEqual(quakes[0].place, "62 km NW of Abra Pampa, Argentina")
        self.assertAlmostEqual(quakes[0].at, datetime(2026, 12, 23, 0, 5, 5, 160000, UTC).timestamp(), places=2)

    def test_chart_draws_with_and_without_data(self) -> None:
        tremor = seismo.Tremor(START - 10, 5.4, 60, 2.0, 5)
        quake = seismo.Quake((START - 50) * seismo.SLOT, 7.8, "x")
        for tremors, quakes in (([tremor], [quake]), ([], []), ([], None)):
            image = Image.open(io.BytesIO(seismo.render(tremors, quakes, START, UTC)))
            self.assertEqual(image.size, (1100, 720))


class TestBotSeismo(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = {"TOKEN_DISCORD": "x", "GROQ_API_KEY": "x", "DATABASE_PATH": f"{directory.name}/db.sqlite3", "RANDOM_CHANNEL_ID": "0"}
        with mock.patch.dict(os.environ, env):
            self.bot = CipekBot(load_config())
        await self.bot.memory.open()
        await self.bot.archive.open()
        self.addAsyncCleanup(self.bot.memory.close)
        self.addAsyncCleanup(self.bot.archive.close)
        self.addAsyncCleanup(self.bot.llm.client.close)
        self.end = int(time.time() // seismo.SLOT)
        self.channel = FakeChannel(5)
        self.bot._last_channel[GUILD] = 5
        self.guild = SimpleNamespace(id=GUILD, text_channels=[self.channel])
        patcher = mock.patch.object(self.bot, "get_channel", return_value=self.channel)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.next_id = 1

    async def write(self, slot: int, count: int, channel: int = 5) -> None:
        rows = []
        for i in range(count):
            rows.append(ArchivedMessage(self.next_id, GUILD, channel, ZENOBI.id, ZENOBI.display_name, slot * seismo.SLOT + i, "x"))
            self.next_id += 1
        await self.bot.archive.add(rows)

    async def history(self) -> None:
        for day in range(60, 1, -1):
            await self.write(self.end - day * DAY, 5 + day % 20)

    async def test_big_tremor_is_announced_rarely_and_without_names(self) -> None:
        await self.history()
        self.assertFalse(await self.bot._seismo_alarm(self.guild))
        await self.write(self.end - 1, 200, channel=77)
        self.assertTrue(await self.bot._seismo_alarm(self.guild))
        self.assertFalse(await self.bot._seismo_alarm(self.guild))
        self.assertEqual(len(self.channel.sent), 1)
        key = f"sejsmograf:{GUILD}"
        for days, announced in ((13, False), (15, True)):
            await self.bot.memory.set_setting(key, str(time.time() - days * 86400))
            self.assertEqual(await self.bot._seismo_alarm(self.guild), announced)
        self.assertIn("epicentrum <#77>", self.channel.sent[0])
        self.assertNotIn(ZENOBI.display_name, self.channel.sent[0])
        self.assertIn("magnituda to siła wstrząsu", self.channel.sent[0])

    async def test_monthly_tremor_stays_silent(self) -> None:
        await self.history()
        await self.write(self.end - 30 * DAY - 40, 100)
        await self.write(self.end - 1, 30)
        # taki jak raz na miesiac, ale daleko mu do rekordu
        result = await self.bot._seismo_study(GUILD)
        self.assertGreaterEqual((await self.bot._seismo_tremors(GUILD, result, 2))[0].magnitude, seismo.BIG)
        self.assertFalse(await self.bot._seismo_alarm(self.guild))
        self.assertEqual(self.channel.sent, [])

    async def test_command_reply(self) -> None:
        self.assertIn("za mało historii", (await self.bot._seismo_reply(GUILD))["content"])
        await self.history()
        await self.write(self.end - 1, 30)
        quake = datetime.fromtimestamp((self.end - 3) * seismo.SLOT, UTC)
        answer = f"time,mag,place\n{quake:%Y-%m-%dT%H:%M:%S}.000Z,6.1,Fiji\n"
        with mock.patch("cipereusz_premium.features.seismo._fetch_url", return_value=answer) as fetch:
            reply = await self.bot._seismo_reply(GUILD)
            await self.bot._seismo_reply(GUILD)
        self.assertEqual(fetch.call_count, 1)
        fields = {item.name: item.value for item in reply["embed"].fields}
        self.assertIn("epicentrum <#5>", fields["czat, ostatnia doba"])
        self.assertIn("6,1", fields["Ziemia, ostatnia doba"])
        self.assertIn("sam traf", fields["czy to przez Ziemię?"])
        for word in ("magnituda", "epicentrum", "dolny"):
            self.assertIn(word, reply["embed"].description)
        self.assertEqual(reply["file"].filename, "sejsmograf.png")

    async def test_command_works_when_usgs_is_down(self) -> None:
        await self.history()
        with mock.patch("cipereusz_premium.features.seismo._fetch_url", side_effect=OSError("lezy")):
            reply = await self.bot._seismo_reply(GUILD)
        self.assertIn("USGS nie odpowiada", {item.name: item.value for item in reply["embed"].fields}["czy to przez Ziemię?"])


if __name__ == "__main__":
    unittest.main()
