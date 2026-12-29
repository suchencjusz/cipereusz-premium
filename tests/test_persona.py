import unittest
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import cipereusz_premium.persona as persona_module
from cipereusz_premium.persona import (
    BASE_PERSONA_DAY,
    NIGHT_PERSONA,
    TIMEZONE,
    build_persona,
    force_mode,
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
                    prompt = build_persona(text, now=now, abilities="- Robi mema")
                    self.assertIn("KTOŚ PYTA, CO UMIESZ", prompt)
                    self.assertIn("- Robi mema", prompt)
                    self.assertNotIn("TWÓJ KONIK", prompt)
            prompt = build_persona("co tam", now=now, abilities="- Robi mema")
            self.assertNotIn("Robi mema", prompt)
            self.assertIn("PYTANIA I PROŚBY", prompt)
            self.assertNotIn("CO UMIESZ", prompt)
            self.assertIn("oskarżenie o bycie botem", build_persona("jesteś botem", now=now))

    def test_knows_the_old_cipereusz_only_when_asked(self) -> None:
        for now in (self.day, self.night):
            for text in (
                "czym był stary cipereusz?", "jak działał stary cipek", "opowiedz o starym cipereuszu", "kto to CIPEK OG",
                "co wiesz o swoim poprzedniku", "czym się różnisz od starego bota", "kto tu był przed tobą",
                "jak działała stara wersja", "co to łańcuchy Markowa",
            ):
                with self.subTest(text=text):
                    self.assertIn("STARY CIPEREUSZ", build_persona(text, now=now))
            for text in ("siema stary", "stara cipka", "twoja stara to bot", "cipek co tam", "jesteś botem", "stary, bot się zaciął", "dawno cipka nie było", "uciekam przed tobą", ""):
                with self.subTest(text=text):
                    self.assertNotIn("STARY CIPEREUSZ", build_persona(text, now=now))
        follow_up = build_persona("a w czym był napisany?", now=self.day, topic="czym był stary cipereusz? a w czym był napisany?")
        self.assertIn("C++", follow_up)

    def test_night_always_has_limits_and_backs_off(self) -> None:
        self.assertIn("niepełnoletnich", build_persona("siema", now=self.night))
        self.assertIn("ktoś ma dość", build_persona("przestań już", now=self.night))

    def test_topol_owes_money_day_and_night(self) -> None:
        for now in (self.day, self.night):
            for text in ("oddaj długi", "nie mam pieniędzy", "pożycz stówę", "robota na budowie", "wisisz mi piwo"):
                with self.subTest(now=now, text=text):
                    self.assertIn("ksywie Topol", build_persona(text, now=now))
            self.assertNotIn("ksywie Topol", build_persona("lubię wisienki", now=now))

    def test_admin_can_force_a_mode(self) -> None:
        self.addCleanup(force_mode, "auto")
        tz = ZoneInfo(TIMEZONE)
        noon, after = datetime(2026, 12, 24, 12, 0, tzinfo=tz), datetime(2026, 12, 26, 12, 0, tzinfo=tz)
        for mode in ("santa", "day", "night"):
            force_mode(mode)
            self.assertEqual(get_persona_status(noon)[0], mode)
        # nocny w srodku dnia nie udaje nocy
        self.assertEqual(get_persona_status(after)[0], "night")
        self.assertIn("nie udawaj, że jest noc", build_persona("siema", now=after))
        # zostawiony mikolaj i tak znika po swietach
        force_mode("santa")
        self.assertEqual(get_persona_status(after)[0], "day")
        self.assertNotIn("mikołajem", build_persona("siema", now=after).lower())

    def test_moods_are_drawn_until_the_end_of_christmas(self) -> None:
        tz = ZoneInfo(TIMEZONE)
        slots = [datetime(2026, 12, 23, 0, 5, tzinfo=tz) + timedelta(minutes=30 * i) for i in range(144)]
        moods = {mood: [slot for slot in slots if get_persona_status(slot)[0] == mood] for mood in ("santa", "day", "night")}
        self.assertTrue(all(30 <= len(found) <= 66 for found in moods.values()), {k: len(v) for k, v in moods.items()})

        santa = build_persona("siema", hits=[("noc", "stary hit")], now=moods["santa"][0])
        self.assertIn("mikołajem", santa.lower())
        # mikolaj od dzieci i zboczona nocna persona nie moga sie spotkac
        self.assertNotIn("napalon", santa)
        self.assertNotIn("stary hit", santa)
        freaky = build_persona("siema", now=moods["night"][0])
        self.assertIn("napalon", freaky)
        self.assertIn("ani słowa o dzieciach", freaky)
        self.assertNotIn("PRZEBIERANY", freaky.upper())

        for moment, mode in ((datetime(2026, 12, 26, 0, 0, tzinfo=tz), "night"), (datetime(2026, 12, 26, 12, 0, tzinfo=tz), "day")):
            self.assertEqual(get_persona_status(moment)[0], mode)
            self.assertNotIn("NASTRÓJ:", build_persona("siema", now=moment))

    def test_starred_replies_come_first(self) -> None:
        prompt = build_persona("siema", hits=[("pytanie", "hit z gwiazdką")], now=self.day)
        self.assertIn("pytanie -> hit z gwiazdką", prompt)
        self.assertIn("czwartek, 2026-12-10 15:00", prompt)


if __name__ == "__main__":
    unittest.main()
