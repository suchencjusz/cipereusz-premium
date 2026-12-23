import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

import cipereusz_premium.persona as persona_module
from cipereusz_premium.persona import (
    BASE_PERSONA_DAY,
    NIGHT_PERSONA,
    TIMEZONE,
    build_persona,
    get_active_persona,
    get_persona_status,
)


class TestGetActivePersona(unittest.TestCase):
    def setUp(self) -> None:
        persona_module._last_mode = None

    def test_schedule_hours(self) -> None:
        tz = ZoneInfo(TIMEZONE)
        cases = [
            (21, 59, BASE_PERSONA_DAY),
            (22, 0, NIGHT_PERSONA),
            (23, 30, NIGHT_PERSONA),
            (0, 0, NIGHT_PERSONA),
            (3, 0, NIGHT_PERSONA),
            (5, 59, NIGHT_PERSONA),
            (6, 0, BASE_PERSONA_DAY),
            (10, 59, BASE_PERSONA_DAY),
            (15, 0, BASE_PERSONA_DAY),
        ]

        for hour, minute, expected in cases:
            with self.subTest(hour=hour, minute=minute):
                dt = datetime(2026, 12, 10, hour, minute, tzinfo=tz)
                self.assertEqual(get_active_persona(dt), expected)

    def test_logs_only_on_mode_change(self) -> None:
        tz = ZoneInfo(TIMEZONE)
        with self.assertLogs(persona_module.log, level="INFO") as captured:
            get_active_persona(datetime(2026, 12, 10, 21, 59, tzinfo=tz))
            get_active_persona(datetime(2026, 12, 10, 15, 0, tzinfo=tz))
            get_active_persona(datetime(2026, 12, 10, 22, 0, tzinfo=tz))
            get_active_persona(datetime(2026, 12, 10, 23, 30, tzinfo=tz))
            get_active_persona(datetime(2026, 12, 10, 11, 0, tzinfo=tz))

        self.assertEqual(
            [record.getMessage() for record in captured.records],
            ["persona: day", "persona: night", "persona: day"],
        )


class TestBuildPersona(unittest.TestCase):
    day = datetime(2026, 12, 10, 15, 0, tzinfo=ZoneInfo(TIMEZONE))
    night = datetime(2026, 12, 10, 23, 0, tzinfo=ZoneInfo(TIMEZONE))

    def test_topics_appear_only_when_message_is_about_them(self) -> None:
        self.assertIn("szlifierkę", build_persona("oddawaj kasę", now=self.day))
        self.assertIn("korki", build_persona("zaraz dostaniesz bana", now=self.day))
        for text in ("co tam mordo", "zjadłem banana", "byłem w banku", ""):
            with self.subTest(text=text):
                self.assertNotIn("TWÓJ KONIK", build_persona(text, now=self.day))

    def test_question_about_abilities_is_answered_instead_of_deflected(self) -> None:
        for now in (self.day, self.night):
            for text in ("jakie masz toole?", "jakie masz narzędzia", "co ty w ogóle umiesz", "co potrafisz"):
                with self.subTest(text=text):
                    prompt = build_persona(text, now=now)
                    self.assertIn("KTOŚ PYTA, CO UMIESZ", prompt)
                    self.assertNotIn("TWÓJ KONIK", prompt)
            prompt = build_persona("co tam", now=now)
            self.assertIn("PYTANIA I PROŚBY", prompt)
            self.assertNotIn("CO UMIESZ", prompt)
            self.assertIn("oskarżenie o bycie botem", build_persona("jesteś botem", now=now))

    def test_night_always_has_limits_and_backs_off(self) -> None:
        self.assertIn("niepełnoletnich", build_persona("siema", now=self.night))
        self.assertIn("ktoś ma dość", build_persona("przestań już", now=self.night))

    def test_drunk_santa_disappears_at_noon_on_christmas(self) -> None:
        tz = ZoneInfo(TIMEZONE)
        for moment in (datetime(2026, 12, 24, 23, 30, tzinfo=tz), datetime(2026, 12, 25, 11, 59, tzinfo=tz)):
            prompt = build_persona("siema", hits=[("noc", "stary hit")], now=moment)
            self.assertIn("ho ho ho", prompt)
            self.assertNotIn("stary hit", prompt)
            # mikolaj od dzieci i zboczona nocna persona nie moga sie spotkac
            self.assertNotIn("napalon", prompt)
            self.assertEqual(get_persona_status(moment)[0], "santa")
        for moment, mode in ((datetime(2026, 12, 25, 12, 0, tzinfo=tz), "day"), (datetime(2026, 12, 25, 23, 0, tzinfo=tz), "night")):
            self.assertNotIn("ho ho ho", build_persona("siema", now=moment))
            self.assertEqual(get_persona_status(moment)[0], mode)

    def test_starred_replies_come_first(self) -> None:
        prompt = build_persona("siema", hits=[("pytanie", "hit z gwiazdką")], now=self.day)
        self.assertIn("pytanie -> hit z gwiazdką", prompt)
        self.assertIn("czwartek, 2026-12-10 15:00", prompt)


if __name__ == "__main__":
    unittest.main()
