import json
import unittest
from types import SimpleNamespace
from unittest import mock

from cipereusz_premium.tools import create_default_tools, picked_tool
from cipereusz_premium.tools_bench import CASES, offered_tools, used_tools


def matches_page(*rows: tuple[str, str]) -> str:
    """Tabela meczow jak na bilard.kranus.pro, z naglowkiem w <th>."""
    cells = "".join(
        f"<tr><td>2026-12-02 16:04</td><td>multifrutti</td><td>{players}</td><td>{winner}</td></tr>"
        for players, winner in rows
    )
    head = "<tr><th>Data</th><th>Rodzaj</th><th>Gracze</th><th>Wygrał</th></tr>"
    return f"<table><thead>{head}</thead><tbody>{cells}</tbody></table>"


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

    async def test_ranking_names_matches_and_wins(self) -> None:
        page = (
            "<table><tr><th>#</th><th>Gracz</th><th>Mecze</th><th>Wygrane</th><th>Win ratio</th></tr>"
            "<tr><td>1</td><td>rafał</td><td>64</td><td>43</td><td>67.2%</td></tr></table>"
        )
        self.assertEqual(
            await self.call("bilard_stats", page, scope="ranking"), "ranking: 1. rafał, mecze: 64, wygrane: 43 (67.2%)"
        )

    async def test_match_list_has_no_header_row(self) -> None:
        result = await self.call("bilard_stats", matches_page(("<a>ala</a>, <a>ola</a> vs <a>jan</a>", "<a>jan</a>")), scope="matches")
        self.assertEqual(result, "mecze: 2026-12-02 16:04, ala, ola vs jan, wygrał: jan")

    async def test_player_counts_all_matches_of_exactly_that_person(self) -> None:
        page = matches_page(
            *[("karol vs jan", "karol")] * 6, ("karolina vs jan", "jan"), ("jan, karol vs ola, ela", "ola, ela"),
            ("karol vs jan", ""),
        )
        self.assertEqual(
            await self.call("bilard_stats", page, scope="player", player="Karol"),
            "gracz karol, mecze: 8, wygrane: 6, przegrane: 1, remisy: 1",
        )

    async def test_player_by_part_of_the_nick(self) -> None:
        page = matches_page(("rafał malczyk vs jan kowal", "jan kowal"), ("jan nowak vs rafał malczyk", "jan nowak"))
        self.assertIn("gracz rafał malczyk, mecze: 2,", await self.call("bilard_stats", page, scope="player", player="rafal"))
        self.assertEqual(
            await self.call("bilard_stats", page, scope="player", player="jan"), "ktory gracz: jan kowal, jan nowak"
        )
        self.assertEqual(await self.call("bilard_stats", page, scope="player", player="zenek"), "nie ma gracza zenek")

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
