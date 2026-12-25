import random
import unittest

from cipereusz_premium.ideas import (
    IDEAS_PROMPT,
    MAX_TOKENS,
    METHODS,
    SERVER_SOURCES,
    SOURCES,
    WORLD_SOURCES,
    build_request,
    describe,
    drop_repeats,
    parse_ideas,
    pick,
)

BODY = (
    "**Co robi:** Pobiera poziomy rzek i rysuje mapę.\n**Liczy:** Odchylenie od normy.\n"
    "**Niewiadoma:** Jutro może spaść deszcz.\n**Użycie:** /rzeka -> Wisła +2,1σ\n"
    "**Trudność:** średnie, najtrudniejsze jest zebranie historii."
)


class TestParse(unittest.TestCase):
    def test_long_idea_is_kept_whole(self) -> None:
        # wczesniej wszystko powyzej 900 znakow bylo ucinane przy zapisie, w pol zdania
        body = BODY.replace("rysuje mapę.", "rysuje mapę. " + "Potem liczy dalej. " * 40).replace(". \n", ".\n")
        self.assertGreater(len(body), 900)
        self.assertEqual(parse_ideas(f"## Rzeczny świr\n{body}"), [("Rzeczny świr", body)])

    def test_unfinished_ideas_are_dropped(self) -> None:
        cut = BODY.removesuffix(" zebranie historii.")
        self.assertEqual([title for title, _ in parse_ideas(f"## Bez kropki\n{cut}\n## Ucięty\n{cut}")], ["Bez kropki"])
        self.assertEqual(parse_ideas("## Ucięty wcześniej\n" + BODY.split("**Użycie")[0]), [])
        self.assertEqual(parse_ideas(f"## Za długi\n{BODY}{' Bla.' * 500}"), [])
        # sama trudnosc bez kropki jest w porzadku
        self.assertEqual(len(parse_ideas("## Krótki\n" + BODY.split("średnie")[0] + "średnie")), 1)

    def test_copied_template_is_not_a_name(self) -> None:
        self.assertEqual(parse_ideas(f"## krótka nazwa modułu\nLaboratorium Kina (LK)\n{BODY}"), [("Laboratorium Kina (LK)", BODY)])
        self.assertEqual(parse_ideas(f"## <krótka nazwa modułu>\n{BODY}"), [])
        self.assertEqual(parse_ideas(f"## 2. **Nazwa: Rzeczny świr**\n{BODY}"), [("Rzeczny świr", BODY)])


class TestRepeats(unittest.TestCase):
    def test_same_idea_under_similar_name_is_dropped(self) -> None:
        known = ["Detektor Zdrajców Kina", "Radar \"Kiwik\" i Telefonu Babilońskiego", "sejsmograf"]
        ideas = [(title, BODY) for title in (
            "Radar Zdrajców Kina", "Radar „Kiwik” i Telefonu Babilońskiego", "Sejsmograf Czatu", "Wodny Totolotek", "Totolotek wodny",
        )]
        self.assertEqual([title for title, _ in drop_repeats(ideas, known)], ["Wodny Totolotek"])


class TestPick(unittest.TestCase):
    def test_sources_rotate_and_pairs_do_not_repeat(self) -> None:
        rng = random.Random(1)
        history: list[str] = []
        for _ in range(60):
            pairs = pick(history, rng)
            sources = [pair.split("/")[0] for pair in pairs]
            self.assertEqual(len(set(sources)), 3)
            self.assertEqual(len(set(sources) & set(SERVER_SOURCES)), 2, "wiekszosc pomyslow ma byc o serwerze")
            recent = {pair.split("/")[0] for pair in history[-6:]}
            self.assertFalse(recent & set(sources), "te same dane wrocily po mniej niz trzech wymyslaniach")
            history += pairs
        self.assertEqual({pair.split("/")[0] for pair in history}, set(SOURCES))

    def test_every_method_exists_and_is_used(self) -> None:
        self.assertFalse(set(SERVER_SOURCES) & set(WORLD_SOURCES))
        used = {method for _, methods in SOURCES.values() for method in methods}
        self.assertEqual(used, set(METHODS))

    def test_request_fits_in_local_model_context(self) -> None:
        sets = "\n".join(max((describe([f"{source}/{method}"]) for source, (_, methods) in SOURCES.items() for method in methods), key=len) for _ in range(3))
        request = build_request(["x" * 300] * 50, "", ["n" * 30] * 200, sets, "x" * 500)
        # ok. 2,5 znaku na token w polskim tekscie; 1000 tokenow na liste umiejetnosci i 1000 na myslenie
        self.assertLess((len(IDEAS_PROMPT) + len(request)) / 2.5 + MAX_TOKENS + 2000, 8192)


if __name__ == "__main__":
    unittest.main()
