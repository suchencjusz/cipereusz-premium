import unittest

from cipereusz_premium.tools import create_default_tools


class TestToolSelection(unittest.TestCase):
    def test_only_matching_tools_are_offered(self) -> None:
        tools = create_default_tools()
        cases = {
            "co tam kotku": set(),
            "ty ciulu": set(),
            "jaka jest pogoda": {"get_weather", "search_web"},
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


if __name__ == "__main__":
    unittest.main()
