import unittest

from cipereusz_premium.text import (
    ChatTurn,
    build_history,
    clean_reply,
    content_words,
    count_shared,
    drop_name_pings,
    fold,
    mentions_name,
    speech_text,
    split_message,
    truncate_words,
    worth_learning,
)


class TestCleanReply(unittest.TestCase):
    def test_keeps_style_and_protected_tokens(self) -> None:
        cases = {
            "*Łapie się za serce* no dobra, dobra 💀.": "*Łapie się za serce* no dobra, dobra 💀.",
            "Masz <:KEKW_pl:123456789012345678> Elo": "Masz <:KEKW_pl:123456789012345678> Elo",
            "Patrz https://tenor.com/view/Cat_Dance-AbC": "Patrz https://tenor.com/view/Cat_Dance-AbC",
            "cipek: No i co?!": "No i co?!",
            "**Cipereusz:** *wzdycha* no": "*wzdycha* no",
            "Pierwsza linia.\n\n- druga": "Pierwsza linia.\n\n- druga",
            "<think>hmm</think>\"Dupa.\"": "Dupa.",
            "*wzdycha*": "*wzdycha*",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(clean_reply(raw), expected)

    def test_speech_text(self) -> None:
        self.assertEqual(
            speech_text("*wzdycha* no elo 💀👍🏽 <:KEKW:123456789012345678> https://a.b/c.gif"), "wzdycha no elo"
        )


class TestNames(unittest.TestCase):
    def test_drop_name_pings(self) -> None:
        names = ["Klakson", "Marchew from hit game balatro :)", "Ala"]
        cases = {
            "@klakson @Klakson co to ma być": "co to ma być",
            "@Marchew from hit game balatro :) stop": "stop",
            "słuchaj @Klakson weź": "słuchaj Klakson weź",
            "@alamakota siema": "@alamakota siema",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(drop_name_pings(raw, names), expected)

    def test_mentions_name_handles_inflection(self) -> None:
        self.assertTrue(mentions_name(fold("co tam u drutka"), "drutek"))
        self.assertTrue(mentions_name(fold("marchewowi odbiło"), "Marchew from hit game balatro :)"))
        self.assertFalse(mentions_name(fold("co tam słychać"), "drutek"))
        self.assertFalse(mentions_name(fold("alarm"), "Ala"))


class TestHistory(unittest.TestCase):
    def test_roles_and_merging(self) -> None:
        turns = [
            ChatTurn(1, "Zenobi", "elo"),
            ChatTurn(2, "Pasztet", "siema"),
            ChatTurn(3, "cipek", "spadaj", is_self=True),
            ChatTurn(4, "Zenobi", "sam spadaj"),
        ]
        self.assertEqual(
            build_history(turns[:3]),
            [
                {"role": "user", "content": "Zenobi: elo\nPasztet: siema"},
                {"role": "assistant", "content": "spadaj"},
            ],
        )

    def test_history_drops_oldest_when_too_long(self) -> None:
        turns = [ChatTurn(i, "A", str(i) * 10) for i in range(1, 6)]
        self.assertEqual(build_history(turns, max_chars=25)[0]["content"], "A: 4444444444\nA: 5555555555")

    def test_worth_learning(self) -> None:
        for text in ("xd", "ok no", "HAHAHA", "https://tenor.com/view/dlugi-link-do-gifa", "<:KEKW:123456789012345678>", "dupa"):
            with self.subTest(text=text):
                self.assertFalse(worth_learning(text))
        for text in ("sprzedaliśmy mikrofalę", "jutro kino o 20"):
            with self.subTest(text=text):
                self.assertTrue(worth_learning(text))

    def test_truncate_words(self) -> None:
        self.assertEqual(truncate_words("zimny prysznic o trzeciej", 22), "zimny prysznic o")

    def test_word_matching_handles_inflection(self) -> None:
        for first, second in (
            ("grzaniec", "grzańca"), ("drutek", "drutkowi"), ("film", "filmem"),
            ("bilard", "bilarda"), ("długi", "długów"), ("lodówka", "lodówce"),
        ):
            with self.subTest(first=first):
                self.assertEqual(count_shared(content_words(first), content_words(second)), 1)
        self.assertEqual(count_shared(content_words("grzaniec"), content_words("minecraft")), 0)



class TestSplitMessage(unittest.TestCase):
    def test_every_chunk_fits_and_nothing_is_lost(self) -> None:
        text = "krótka linia\n" + "słowo " * 600 + "\n" + "x" * 2500
        chunks = split_message(text, limit=1900)
        self.assertTrue(all(0 < len(chunk) <= 1900 for chunk in chunks))
        self.assertEqual("".join(chunks).replace(" ", "").replace("\n", ""),
                         text.replace(" ", "").replace("\n", ""))
        self.assertEqual(split_message("  \n "), [])

if __name__ == "__main__":
    unittest.main()
