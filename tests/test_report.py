from __future__ import annotations

import unittest
from collections import Counter
from datetime import datetime, timezone
from types import SimpleNamespace

from cipereusz_premium.report import build_embeds, pack_embeds, parse_report

ANSWER = """
## 🌡️ KLIMAT
opuszczony dom po imprezie
## **Tematy:**
- 🍾 nalewka: suchy proponuje picie
## CYTATY
- a: b: no elo
- "sam cytat"
## OSOBY
### a: b | 🧹 | stary odkurzacz
wciąga kurz
i krzyczy
### x | y | 🐕 | wściekły pies
szczeka
### pusty | 🐟 | bez opisu
## NAGRODY
- 🏆 a: b: za hałas
"""


def embeds_for(text: str, authors: dict) -> list:
    now = datetime(2026, 12, 23, tzinfo=timezone.utc)
    report = parse_report(text)
    assert report is not None
    return build_embeds(
        report, channel_name="ogolny", counts=Counter({name: 3 for name in authors}), authors=authors, first=now, last=now
    )


class TestReport(unittest.TestCase):
    def test_sections_and_people(self) -> None:
        report = parse_report(ANSWER)
        self.assertEqual(report.mood, ["opuszczony dom po imprezie"])
        self.assertEqual(report.topics, ["🍾 nalewka: suchy proponuje picie"])
        self.assertEqual([(p.name, p.emoji, p.title, p.text) for p in report.people], [
            ("a: b", "🧹", "stary odkurzacz", "wciąga kurz i krzyczy"), ("x | y", "🐕", "wściekły pies", "szczeka"),
        ])
        self.assertEqual(report.awards, ["🏆 a: b: za hałas"])
        self.assertIsNone(parse_report("raport bez zadnych sekcji\nsuchy gadal"))

    def test_cards_have_avatars_and_signed_quotes(self) -> None:
        author = SimpleNamespace(display_avatar=SimpleNamespace(url="https://cdn.example/a.png"))
        _main, quotes, first, second, awards = embeds_for(ANSWER, {"A: b": author})
        self.assertEqual(quotes.description, "> no elo\n-# — A: b\n\n> sam cytat")
        self.assertEqual(first.author.icon_url, "https://cdn.example/a.png")
        self.assertFalse(second.author.icon_url)
        self.assertIn("za hałas", awards.description)

    def test_huge_report_fits_discord_limits(self) -> None:
        words = "słowo " * 600
        people = "".join(f"### n{i} | 🐟 | {words}\n{words}\n" for i in range(30))
        lines = f"- {words}\n" * 20
        text = f"## KLIMAT\n{words}\n## TEMATY\n{lines}## CYTATY\n{lines}## OSOBY\n{people}## NAGRODY\n{lines}"
        messages = pack_embeds(embeds_for(text, {f"{i}" * 32: None for i in range(40)}))
        for message in messages:
            self.assertLessEqual(len(message), 10)
            self.assertLessEqual(sum(len(embed) for embed in message), 6000)
            for embed in message:
                self.assertLessEqual(len(embed.description or ""), 4096)
                self.assertTrue(all(0 < len(f.value) <= 1024 and len(f.name) <= 256 for f in embed.fields))


if __name__ == "__main__":
    unittest.main()
