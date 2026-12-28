import json
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest import mock
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from cipereusz_premium.tools import create_default_tools, picked_tool
from cipereusz_premium.tools_bench import CASES, offered_tools, used_tools


def bilard_match(date: str, winners: list[str], losers: list[str]) -> dict:
    return {"date": date, "winners": [{"nick": nick, "elo_change": 10.5} for nick in winners],
            "losers": [{"nick": nick, "elo_change": -10.5} for nick in losers]}


def bilard_players(*nicks: str) -> str:
    return json.dumps({"players": [{"nick": nick, "elo": 1154.8, "matches": 64, "wins": 43, "win_ratio": 67.2} for nick in nicks]})


def names(schemas: list[dict]) -> set[str]:
    return {schema["function"]["name"] for schema in schemas}


def all_tools() -> list[dict]:
    fitting, spare = offered_tools("")
    return [*fitting, *spare]


class TestToolChoice(unittest.TestCase):
    def test_every_question_gets_its_tool_in_the_first_round(self) -> None:
        for text, expected in CASES.items():
            fitting, spare = offered_tools(text)
            with self.subTest(text=text):
                self.assertLessEqual(expected, names(fitting))
                # nic nie ginie: czego nie ma w calosci, to jest na krotkiej liscie
                self.assertEqual(names(fitting) | names(spare), names(all_tools()))
                self.assertFalse(names(fitting) & names(spare))

    def test_chatter_carries_only_the_search(self) -> None:
        for text in ("jaki jesteś głupi", "co tam mordo", "nudzi mi się", "dzięki, idę spać"):
            with self.subTest(text=text):
                self.assertEqual(names(offered_tools(text)[0]), {"search_web"})

    def test_tool_without_trigger_waits_on_the_list(self) -> None:
        registry = create_default_tools()
        registry.register(name="nowe", description="Robi nowe. Użyj przy: „nowe”.")(lambda _args: "ok")
        spare = registry.select("nowe")[1]
        self.assertIn("nowe", names(spare))
        self.assertIn(f"{len(spare)}. Robi nowe", registry.more_tools(spare)["function"]["description"])

    def test_short_list_numbers_lead_to_tools(self) -> None:
        spare = offered_tools("siema")[1]
        for number, schema in enumerate(spare, 1):
            self.assertIs(picked_tool(spare, {"numer": str(number)}), schema)
        for wrong in ({}, {"numer": 0}, {"numer": -1}, {"numer": len(spare) + 1}, {"numer": "x"}):
            self.assertIsNone(picked_tool(spare, wrong))
        call = SimpleNamespace(function=SimpleNamespace(name="wez_narzedzie", arguments='{"numer": 2}'))
        self.assertEqual(used_tools([call], spare), {spare[1]["function"]["name"]})


class TestToolDescriptions(unittest.TestCase):
    def test_every_tool_says_what_it_does_and_when_to_use_it(self) -> None:
        for schema in all_tools():
            function = schema["function"]
            with self.subTest(name=function["name"]):
                self.assertRegex(function["description"], r"^[A-Z][^„]+\. Użyj.*„.+”")

    def test_summaries_are_first_sentences(self) -> None:
        summaries = create_default_tools().summaries()
        self.assertIn("Podaje kurs kryptowaluty", summaries)
        self.assertFalse([text for text in summaries if "Użyj" in text])

    def test_bench_covers_every_offered_tool(self) -> None:
        self.assertEqual(set().union(*CASES.values()), names(all_tools()))


class TestToolResults(unittest.IsolatedAsyncioTestCase):
    async def call(self, name: str, page: str, **args) -> str:
        with mock.patch("cipereusz_premium.tools._fetch_url", return_value=page) as self.fetch:
            return await create_default_tools().call(name, args)

    async def test_weather_has_now_and_three_days(self) -> None:
        def hour(time: str, rain: str) -> dict:
            return {"time": time, "tempC": "3", "chanceofrain": rain, "chanceofsnow": "0", "weatherDesc": [{"value": "Mist"}]}

        page = json.dumps({
            "current_condition": [{
                "temp_C": "4", "FeelsLikeC": "2", "windspeedKmph": "8", "precipMM": "0.0", "lang_pl": [{"value": "Mżawka"}],
            }],
            "weather": [
                {"date": f"2026-12-{day}", "mintempC": "-1", "maxtempC": "5", "hourly": [
                    hour("0", "99"), hour("900", str(day)), hour("1500", "50"), hour("2100", "60"),
                ]} for day in (25, 26, 27)
            ],
        })
        result = await self.call("get_weather", page, location="Kraków")
        self.assertIn("Kraków: teraz Mżawka, 4°C, odczuwalna 2°C", result)
        self.assertIn("dziś (2026-12-25)", result)
        self.assertIn("jutro (2026-12-26) od -1 do 5°C: rano Mist 3°C (deszcz 26%, śnieg 0%), po południu", result)
        self.assertIn("pojutrze (2026-12-27)", result)
        url, agent = self.fetch.call_args.args[0], self.fetch.call_args.kwargs["user_agent"]
        self.assertIn("wttr.in/Krak%C3%B3w?", url)
        self.assertNotIn("Mozilla", agent)

    async def test_weather_never_returns_page_source(self) -> None:
        self.assertEqual(await self.call("get_weather", "<!DOCTYPE html><html>"), "blad pogody")

    async def test_bilard_ranking(self) -> None:
        self.assertEqual(
            await self.call("bilard_stats", bilard_players("rafał"), scope="ranking"),
            "ranking: 1. rafał, elo: 1154.8, mecze: 64, wygrane: 43 (67.2%)",
        )
        self.assertEqual(self.fetch.call_args.args[0], "https://bilard.kranus.pro/api/players")

    async def test_bilard_matches(self) -> None:
        page = json.dumps({"matches": [bilard_match("2026-12-02T16:04:00", ["ala", "ola"], ["jan"])]})
        self.assertEqual(
            await self.call("bilard_stats", page, scope="matches"), "mecze: 2026-12-02 16:04, ala, ola vs jan, wygrał: ala, ola"
        )

    async def test_bilard_today_skips_older_matches(self) -> None:
        today = datetime.now(ZoneInfo("Europe/Warsaw")).date().isoformat()
        old = bilard_match("2024-12-10T16:41:00", ["ola"], ["jan"])
        page = json.dumps({"matches": [bilard_match(f"{today}T00:00:00", ["ala"], ["jan"]), old]})
        self.assertEqual(
            await self.call("bilard_stats", page, scope="today"),
            f"dzisiaj meczy: 1, ostatnie: {today} 00:00, ala vs jan, wygrał: ala",
        )
        self.assertEqual(await self.call("bilard_stats", json.dumps({"matches": [old]}), scope="today"), "dzisiaj 0 meczy")

    async def bilard(self, players: str, matches: list[dict], **args) -> str:
        """Pytanie o gracza: osobno lista graczy, osobno mecze, stronami po dwa."""
        def fetch(url: str) -> str:
            self.urls.append(url)
            if url.endswith("/players"):
                return players
            start = int(parse_qs(urlsplit(url).query).get("offset", ["0"])[0])
            return json.dumps({"total": len(matches), "matches": matches[start:start + 2]})

        self.urls: list[str] = []
        with mock.patch("cipereusz_premium.tools._fetch_url", side_effect=fetch):
            return await create_default_tools().call("bilard_stats", {"scope": "player", **args})

    async def test_bilard_player_has_balance_and_form(self) -> None:
        matches = [bilard_match("2026-12-02T16:04:00", ["karol", "ola"], ["jan"]), bilard_match("2026-12-01T16:04:00", ["karol"], ["jan"])]
        self.assertEqual(
            await self.bilard(bilard_players("karolina", "karol"), matches, player="Karol"),
            "gracz karol, miejsce: 2, elo: 1154.8, mecze: 64, wygrane: 43 (67.2%), przegrane: 21, "
            "forma z ostatnich 2 meczy: wygrane 2, elo +21.0",
        )
        self.assertIn("player=karol&limit=10", self.urls[-1])

    async def test_bilard_player_by_part_of_the_nick(self) -> None:
        players = bilard_players("rafał malczyk", "jan kowal", "jan nowak")
        self.assertIn("gracz rafał malczyk, miejsce: 1,", await self.bilard(players, [], player="rafal"))
        self.assertIn("player=rafa%C5%82+malczyk&", self.urls[-1])
        self.assertEqual(await self.bilard(players, [], player="jan"), "ktory gracz: jan kowal, jan nowak")
        self.assertEqual(await self.bilard(players, [], player="zenek"), "nie ma gracza zenek")
        self.assertEqual(await self.bilard(players, [], player="rafal", rival="zenek"), "nie ma gracza zenek")

    async def test_bilard_duel_counts_every_page(self) -> None:
        players = bilard_players("ala", "jan")
        matches = [bilard_match(f"2026-12-0{day}T16:04:00", *sides) for day, sides in (
            (3, (["ala"], ["jan"])), (2, (["jan"], ["ala"])), (1, (["ala"], ["jan"])),
        )]
        result = await self.bilard(players, matches, player="ala", rival="jan")
        self.assertTrue(result.startswith("pojedynek ala vs jan: 2:1, ostatnie: 2026-12-03 16:04, ala vs jan, wygrał: ala |"), result)
        self.assertEqual(await self.bilard(players, [], player="ala", rival="jan"), "ala i jan jeszcze ze soba nie grali")

    async def test_bilard_habits(self) -> None:
        page = json.dumps({
            "total": 6,
            "hours": [{"day": 0, "hour": 18, "matches": 2}, {"day": 1, "hour": 18, "matches": 3}, {"day": 0, "hour": 12, "matches": 1}],
            "rivals": [{"players": ["ala", "jan"], "matches": 6}],
        })
        self.assertEqual(
            await self.call("bilard_stats", page, scope="habits"),
            "wszystkich meczy: 6 | dni: poniedziałek (3), wtorek (3) | godziny: 18:00 (5), 12:00 (1) | pary: ala vs jan (6)",
        )

    async def test_bilard_without_json_is_an_error(self) -> None:
        self.assertEqual(await self.call("bilard_stats", "<!DOCTYPE html>", scope="ranking"), "blad pobierania")

    async def test_crypto_understands_symbols_and_names(self) -> None:
        def get(url: str, params: dict, timeout: int) -> SimpleNamespace:
            if url.endswith("/search"):
                found = {"BTC": [{"id": "bitcoin", "name": "Bitcoin"}, {"id": "ebtc-2", "name": "eBTC"}]}
                data = {"coins": found.get(params["query"], [])}
            else:
                data = {params["ids"]: {"usd": 48484, "pln": 200249}}
            return SimpleNamespace(status_code=200, json=lambda: data)

        with mock.patch("requests.get", side_effect=get):
            tools = create_default_tools()
            self.assertEqual(
                await tools.call("sprawdz_krypto", {"coin_id": "BTC"}), "aktualna cena Bitcoin: 48484 usd 200249 pln"
            )
            self.assertEqual(await tools.call("sprawdz_krypto", {"coin_id": "nic"}), "nie znalazlem krypto o nazwie nic")


if __name__ == "__main__":
    unittest.main()
