"""Kiedy przypomniec: "za 15min", "za 3 dni", "jutro 18:00", "24.12 18:00" albo "4 osoby" (bez zaleznosci od discorda)."""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

from .text import fold

MAX_DAYS = 5 * 366
MAX_PEOPLE = 99
# sama data bez godziny, np. "24.12"
DEFAULT_HOUR = 9
EXAMPLES = "za 15min, za 3 dni, jutro 18:00, 24.12.2027 18:00 albo 4 osoby"

_WORDS = {
    "pol": 0.5, "poltorej": 1.5, "poltora": 1.5, "jeden": 1, "jedna": 1, "jedno": 1, "dwa": 2, "dwie": 2, "dwoch": 2,
    "trzy": 3, "trzech": 3, "cztery": 4, "czterech": 4, "piec": 5, "pieciu": 5, "szesc": 6, "szesciu": 6,
    "siedem": 7, "siedmiu": 7, "osiem": 8, "osmiu": 8, "dziewiec": 9, "dziewieciu": 9, "dziesiec": 10, "dziesieciu": 10,
}
_NUMBER = r"\d+(?:[.,]\d+)?|" + "|".join(_WORDS)
_UNITS = {
    "minutes": r"min\w*|m",
    "quarters": r"kwadrans\w*",
    "hours": r"godz\w*|h",
    "seconds": r"sek\w*|s",
    "days": r"dni|dzien|dnia|dob[aey]|d",
    "weeks": r"tydzien|tygodni\w*|tyg",
    "months": r"miesiac\w*|miesiec\w*|mies",
    "years": r"rok|roku|lata?",
}
_AMOUNT = rf"(?:({_NUMBER})\s*)?({'|'.join(_UNITS.values())})(?![a-z])\.?"
_AMOUNT_RE = re.compile(_AMOUNT)
_NEXT_AMOUNT_RE = re.compile(rf"\s*(?:,|\bi\b)?\s*{_AMOUNT}")
_PEOPLE_RE = re.compile(rf"\b({_NUMBER})\s*(?:os(?:ob\w*)?|ludzi\w*|typ\w*|chlop\w*|graczy|nas)\b|\bnas\s+({_NUMBER})\b(?!\s*(?:{'|'.join(_UNITS.values())})\b)")
_REPEAT_RE = re.compile(r"\bcodzien|\bco\s+(?:\d+\s*)?(?:min|godz|dzien|dni|tydzien|tyg|miesi|rok)")
_ISO_RE = re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})(?:t(?=\d))?")
# "o 18.05" to godzina, a nie 18 maja
_DATE_RE = re.compile(r"(?<!\bo )(?<![\d.:])(\d{1,2})[./-](\d{1,2})(?:[./-](\d{4}|\d{2}))?(?![\d:])")
_MONTHS = ("sty", "lut", "mar", "kwi", "maj", "cze", "lip", "sie", "wrz", "paz", "lis", "gru")
_NAMED_DATE_RE = re.compile(
    r"\b(\d{1,2})\s+(stycz|lut|mar[zc]|kwie|maj|czerw|lip|sierp|wrze|paz|listop|grud)\w*(?:\s+(\d{4})\b)?"
)
# "o osiemnastej"; dluzsze najpierw, zeby "dwudziestej" nie zjadlo "dwudziestej pierwszej"
_HOURS = {
    **{f"dwudziestej {name}": 21 + index for index, name in enumerate(("pierwszej", "drugiej", "trzeciej"))},
    **{name: index for index, name in enumerate((
        "pierwszej", "drugiej", "trzeciej", "czwartej", "piatej", "szostej", "siodmej", "osmej", "dziewiatej", "dziesiatej",
        "jedenastej", "dwunastej", "trzynastej", "czternastej", "pietnastej", "szesnastej", "siedemnastej", "osiemnastej",
        "dziewietnastej", "dwudziestej",
    ), 1)},
}
_HOUR_RE = re.compile(rf"\b(?:o|po|na)\s+({'|'.join(_HOURS)})\b(?:\s+(\d{{2}})\b)?")
_DAYTIME = ((r"rano|z rana", 8), (r"po poludniu|popoludniu", 16), (r"(?:w )?poludnie", 12), (r"wieczor\w*", 20), (r"polnoc\w*", 0))
_LATE_RE = re.compile(r"\b(?:wieczor\w*|po poludniu|popoludniu)\b")
_CLOCK_RE = re.compile(r"(?<!\d)(\d{1,2}):(\d{2})(?!\d)|\b(?:o|na(?=\s+\d+(?:\s+(?:o|ze|zeby)\b|$)))\s+(\d{1,2})(?:\.(\d{2}))?(?![\d:])")
_WEEKDAYS = (r"poniedzial\w+", r"wtor\w+", r"srod\w", r"czwart(?:ek|ku)", r"piat(?:ek|ku)", r"sobot\w", r"niedziel\w")


class BadWhen(ValueError):
    """Tekst bledu idzie prosto do rozmowcy."""


@dataclass(frozen=True, slots=True)
class When:
    """Dokladnie jedno z dwojga: chwila albo liczba osob na kanale glosowym."""

    at: datetime | None = None
    people: int | None = None


def _number(text: str | None) -> float:
    if text is None:
        return 1
    return _WORDS[text] if text in _WORDS else float(text.replace(",", "."))


def _add_months(day: datetime, months: int) -> datetime:
    year, month = divmod(day.year * 12 + day.month - 1 + months, 12)
    return day.replace(year=year, month=month + 1, day=min(day.day, calendar.monthrange(year, month + 1)[1]))


def _amounts(text: str) -> tuple[dict[str, float], str] | None:
    """Odstep czasu i reszta tekstu; bez "za" tylko na poczatku i z liczba, np. "15min"."""
    start = re.search(r"\bza\s+(?:(?:jakies|okolo|ok\.?|gdzies)\s+)?", text)
    match = _AMOUNT_RE.match(text, start.end() if start else 0)
    if match is None or (start is None and match[1] is None):
        return None
    total: dict[str, float] = {}
    end = 0
    while match is not None:
        unit = next(name for name, pattern in _UNITS.items() if re.fullmatch(pattern, match[2]))
        total[unit] = total.get(unit, 0) + _number(match[1])
        end = match.end()
        match = _NEXT_AMOUNT_RE.match(text, end)
        if match is not None and match[1] is None:
            break
    return total, text[end:]


def _clock(text: str) -> time | None:
    match = _CLOCK_RE.search(text)
    if match is not None:
        hour, minute = int(match[1] or match[3]), int(match[2] or match[4] or 0)
    else:
        match = _HOUR_RE.search(text)
        if match is None:
            found = [hour for pattern, hour in _DAYTIME if re.search(rf"\b(?:{pattern})\b", text)]
            return time(found[0]) if found else None
        hour, minute = _HOURS[match[1]], int(match[2] or 0)
    # "o 8 wieczorem"
    return time(hour + 12 if 0 < hour < 12 and _LATE_RE.search(text) else hour, minute)


def _after(now: datetime, total: dict[str, float], clock: time | None) -> datetime:
    months = total.get("months", 0) + 12 * total.get("years", 0)
    if months != int(months):
        raise BadWhen("miesiące i lata podaj w całych liczbach")
    # dni ida po kalendarzu (ta sama godzina po zmianie czasu), a minuty i godziny naprawde uplywaja
    day = _add_months(now, int(months)) + timedelta(days=total.get("days", 0), weeks=total.get("weeks", 0))
    if clock is not None:
        if total.keys() & {"seconds", "minutes", "quarters", "hours"}:
            raise BadWhen("podaj albo odstęp, albo godzinę")
        return datetime.combine(day.date(), clock, now.tzinfo)
    minutes = total.get("minutes", 0) + 15 * total.get("quarters", 0)
    span = timedelta(hours=total.get("hours", 0), minutes=minutes, seconds=total.get("seconds", 0))
    return (day.astimezone(timezone.utc) + span).astimezone(now.tzinfo)


def _day(text: str, today: date) -> tuple[date | None, bool, str]:
    """Dzien, czy moze przejsc na nastepny termin, gdy juz minal (rok albo tydzien), i reszta tekstu."""
    match = _ISO_RE.search(text)
    if match is not None:
        return date(*map(int, match.groups())), False, text[:match.start()] + " " + text[match.end():]
    match = _NAMED_DATE_RE.search(text)
    month = 0
    if match is not None:
        month = next(number for number, name in enumerate(_MONTHS, 1) if match[2].startswith(name))
    else:
        match = _DATE_RE.search(text)
        if match is not None:
            month = int(match[2])
    if match is not None:
        year = int(match[3]) if match[3] else today.year
        day = date(year + 2000 if year < 100 else year, month, int(match[1]))
        return day, match[3] is None, text[:match.start()] + " " + text[match.end():]
    for word, days in (("pojutrze", 2), ("jutro", 1), ("dzis", 0), ("dzisiaj", 0)):
        if re.search(rf"\b{word}\b", text):
            return today + timedelta(days=days), False, text
    for number, pattern in enumerate(_WEEKDAYS):
        if re.search(rf"\b{pattern}\b", text):
            return today + timedelta(days=(number - today.weekday()) % 7), True, text
    return None, False, text


def _on_day(text: str, now: datetime) -> datetime | None:
    day, may_move, rest = _day(text, now.date())
    clock = _clock(rest)
    if day is None:
        if clock is None:
            return None
        at = datetime.combine(now.date(), clock, now.tzinfo)
        return at if at > now else at + timedelta(days=1)
    at = datetime.combine(day, clock or time(DEFAULT_HOUR), now.tzinfo)
    if at <= now and may_move:
        weekday = any(re.search(rf"\b{pattern}\b", text) for pattern in _WEEKDAYS)
        at = at + timedelta(days=7) if weekday else _add_months(at, 12)
    return at


def parse_when(text: str, now: datetime) -> When:
    """now z lokalna strefa czasowa: godziny w tekscie sa w tej samej strefie."""
    text = " ".join(fold(text).split())
    if _REPEAT_RE.search(text):
        raise BadWhen("powtarzać nie umiem, przypominam tylko raz")
    try:
        match = _PEOPLE_RE.search(text)
        if match is not None:
            people = _number(match[1] or match[2])
            if people != int(people) or not 1 <= people <= MAX_PEOPLE:
                raise BadWhen(f"liczba osób musi być od 1 do {MAX_PEOPLE}")
            rest = text[:match.start()] + " " + text[match.end():]
            if _amounts(rest) is not None or _on_day(rest, now) is not None:
                raise BadWhen("wybierz jedno: czas albo liczbę osób")
            return When(people=int(people))
        amounts = _amounts(text)
        at = _after(now, amounts[0], _clock(amounts[1])) if amounts is not None else _on_day(text, now)
        if at is None:
            raise BadWhen(f"nie rozumiem kiedy, napisz np. {EXAMPLES}")
        if at <= now:
            raise BadWhen("ta chwila już minęła")
        if at - now > timedelta(days=MAX_DAYS):
            raise BadWhen("to za daleko, najwyżej 5 lat")
    except BadWhen:
        raise
    except (ValueError, OverflowError):
        raise BadWhen("nie ma takiej daty albo godziny") from None
    return When(at=at)
