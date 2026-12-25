import json
import unittest
from types import SimpleNamespace
from unittest import mock

from cipereusz_premium.tools import create_default_tools


def matches_page(*rows: tuple[str, str]) -> str:
    """Tabela meczow jak na bilard.kranus.pro, z naglowkiem w <th>."""
    cells = "".join(
        f"<tr><td>2026-12-02 16:04</td><td>multifrutti</td><td>{players}</td><td>{winner}</td></tr>"
        for players, winner in rows
    )
    head = "<tr><th>Data</th><th>Rodzaj</th><th>Gracze</th><th>Wygrał</th></tr>"
    return f"<table><thead>{head}</thead><tbody>{cells}</tbody></table>"


class TestToolSelection(unittest.TestCase):
    def test_only_matching_tools_are_offered(self) -> None:
        tools = create_default_tools()
        cases = {
            "co tam kotku": set(),
            "ty ciulu": set(),
            "jaka jest pogoda": {"get_weather", "search_web"},
            "podaj prognozę na jutro": {"get_weather"},
            "zapodaj jakąś ciekaeostkę": {"search_web"},
            "ile stoi bitcoin": {"search_web", "sprawdz_krypto"},
            "sprawdź mnie na filmwebie": {"search_web", "filmweb_ostatnie_filmy"},
            "kim jest Orwell": {"wikipedia_lookup"},
            "kto jest królem bilarda": {"search_web", "bilard_stats"},
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                names = {schema["function"]["name"] for schema in tools.schemas_for(text)}
                self.assertEqual(names, expected)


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
