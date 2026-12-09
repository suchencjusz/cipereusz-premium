import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

import cipereusz_premium.persona as persona_module
from cipereusz_premium.persona import (
    BASE_PERSONA_DAY,
    NIGHT_PERSONA,
    TIMEZONE,
    get_active_persona,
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
            (10, 59, NIGHT_PERSONA),
            (11, 0, BASE_PERSONA_DAY),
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


if __name__ == "__main__":
    unittest.main()
