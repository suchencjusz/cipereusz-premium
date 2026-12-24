"""Analizy archiwum: model pisze zapytanie SQL, bot liczy je na kopii tylko do odczytu, model komentuje liczby.

Model widzi tylko widok `wiadomosci` z jednego serwera. Baza jest otwarta tylko do odczytu,
autoryzator wpuszcza wylacznie czytanie tabeli z wiadomosciami, a zapytanie ma limit czasu i wierszy.
"""

from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

MAX_ROWS = 15
TIMEOUT = 5.0
_CELL_MAX = 60

SQL_PROMPT = """
Piszesz jedno zapytanie SQLite, które odpowie na pytanie o czat grupy znajomych z Discorda.

{schema}

ZASADY:
- tylko jedno zapytanie SELECT (może zaczynać się od WITH), tylko do tabeli wiadomosci
- wynik najwyżej 15 wierszy: zawsze ORDER BY i LIMIT; kolumny nazwij po polsku (AS ...)
- treści wiadomości nie wypisuj w całości, licz je albo szukaj w nich słów przez LIKE
- LIKE ignoruje wielkość liter tylko bez polskich znaków, więc szukaj np. '%kebab%' i '%kebab%' w obu formach, gdy trzeba
- odpowiedz samym zapytaniem w bloku ```sql, bez wyjaśnień
""".strip()

QUESTIONS_PROMPT = """
Przeglądasz archiwum czatu grupy znajomych z Discorda. Wymyśl {count} ciekawe pytania o zwyczaje całej grupy,
na które da się odpowiedzieć liczbami z tej tabeli:

{schema}

ZASADY:
- pytania o całą grupę: pory, dni tygodnia, kanały, długość wiadomości, słowa, zmiany w czasie
- porównywać osoby można tylko w neutralnych rzeczach (kto pisze najdłuższe wiadomości, kto pisze najpóźniej w nocy)
- nigdy o jedną konkretną osobę i nic, co kogoś ośmiesza albo wytyka
- każde pytanie inne niż te z listy JUŻ BYŁO
- po jednym pytaniu w linii, bez numerów i bez niczego więcej

JUŻ BYŁO: {asked}
""".strip()

SUMMARY_PROMPT = """
Jesteś komentatorem statystyk czatu grupy znajomych z Discorda. Dostajesz pytanie i tabelę z wynikiem.
Napisz 2-3 zdania po polsku: zabawnie, z charakterem, ale liczby podawaj dokładnie tak, jak są w tabeli.
Nie zmyślaj niczego, czego nie ma w wyniku, i nikogo nie obrażaj. Gdy wynik jest pusty, powiedz to wprost.
Napisz sam komentarz.
""".strip()

_WEEKDAYS = ("niedziela", "poniedziałek", "wtorek", "środa", "czwartek", "piątek", "sobota")
_FORBIDDEN = re.compile(r"\b(messages|pokes|voice_hours|complete_channels|sqlite_\w*|pragma|attach)\b", re.IGNORECASE)
_OTHER_TABLES = {"pokes", "voice_hours", "complete_channels"}
_ALLOWED_ACTIONS = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}


class QueryError(Exception):
    """Zapytanie odrzucone albo nieudane; tresc trafia z powrotem do modelu."""


@dataclass(slots=True)
class Analysis:
    question: str
    sql: str
    columns: list[str]
    rows: list[tuple[Any, ...]]
    summary: str = ""

    @property
    def table(self) -> str:
        return format_table(self.columns, self.rows)

    def to_json(self) -> dict[str, Any]:
        return {"question": self.question, "sql": self.sql, "columns": self.columns,
                "rows": [list(row) for row in self.rows], "summary": self.summary}

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> "Analysis":
        return cls(data["question"], data["sql"], list(data["columns"]),
                   [tuple(row) for row in data["rows"]], data.get("summary", ""))


def schema(count: int, first: str, last: str) -> str:
    return (
        "Tabela wiadomosci, jedna wiadomość człowieka w wierszu (bez botów):\n"
        "- id: numer wiadomości\n"
        "- kanal: nazwa kanału\n"
        "- autor: nick autora\n"
        "- kiedy: data i godzina jako tekst 'RRRR-MM-DD GG:MM:SS', czas polski\n"
        "- dzien: data jako tekst 'RRRR-MM-DD'\n"
        "- godzina: liczba 0-23\n"
        f"- dzien_tygodnia: tekst, jeden z: {', '.join(_WEEKDAYS[1:] + _WEEKDAYS[:1])}\n"
        "- tresc: tekst wiadomości\n"
        "- dlugosc: liczba znaków wiadomości\n"
        f"Dane od {first} do {last}, razem {count} wiadomości."
    )


def extract_sql(text: str) -> str:
    match = re.search(r"```(?:sql)?\s*(.*?)```", text, re.DOTALL | re.IGNORECASE)
    sql = (match[1] if match else text).strip()
    return sql.rstrip(";").strip()


def check_sql(sql: str) -> None:
    if not re.match(r"(?is)^\s*(select|with)\b", sql):
        raise QueryError("zapytanie musi zaczynać się od SELECT albo WITH")
    if ";" in sql:
        raise QueryError("tylko jedno zapytanie, bez średników")
    found = _FORBIDDEN.search(sql)
    if found:
        raise QueryError(f"nie wolno używać {found[0]}, jest tylko tabela wiadomosci")


def _wrap(sql: str, channels: int) -> str:
    """Doklejka widoku wiadomosci przed zapytanie modelu (tez gdy samo zaczyna sie od WITH)."""
    values = ", ".join("(?, ?)" for _ in range(channels)) if channels else ""
    known = f"kanaly(channel_id, nazwa) AS (VALUES {values})" if channels else (
        "kanaly(channel_id, nazwa) AS (SELECT NULL, NULL WHERE 0)"
    )
    weekday = " ".join(f"WHEN '{index}' THEN '{name}'" for index, name in enumerate(_WEEKDAYS))
    view = (
        "wiadomosci AS (SELECT m.id AS id, COALESCE(k.nazwa, 'inny') AS kanal, m.author AS autor, "
        "datetime(m.at, 'unixepoch', 'localtime') AS kiedy, date(m.at, 'unixepoch', 'localtime') AS dzien, "
        "CAST(strftime('%H', m.at, 'unixepoch', 'localtime') AS INTEGER) AS godzina, "
        f"CASE strftime('%w', m.at, 'unixepoch', 'localtime') {weekday} END AS dzien_tygodnia, "
        "m.content AS tresc, length(m.content) AS dlugosc "
        "FROM messages m LEFT JOIN kanaly k ON k.channel_id = m.channel_id WHERE m.guild_id = ?)"
    )
    match = re.match(r"(?is)^\s*with\s+(recursive\s+)?", sql)
    if match:
        return f"WITH {match[1] or ''}{known}, {view}, {sql[match.end():]}"
    return f"WITH {known}, {view} {sql}"


def run_query(path: str, guild_id: int, channels: Mapping[int, str], sql: str) -> tuple[list[str], list[tuple]]:
    """Liczy zapytanie na bazie tylko do odczytu. Rzuca QueryError z powodem po polsku."""
    check_sql(sql)
    params: list[Any] = [value for item in channels.items() for value in item] + [guild_id]
    connection = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True, check_same_thread=False)
    deadline = time.monotonic() + TIMEOUT

    def authorize(action: int, table: str | None, *_: Any) -> int:
        if action not in _ALLOWED_ACTIONS:
            return sqlite3.SQLITE_DENY
        # rekurencyjne with tez zglaszaja sie jako czytanie "tabeli", wiec blokada dotyczy prawdziwych tabel
        if action == sqlite3.SQLITE_READ and (table in _OTHER_TABLES or (table or "").startswith("sqlite_")):
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    try:
        connection.set_authorizer(authorize)
        connection.set_progress_handler(lambda: int(time.monotonic() > deadline), 10_000)
        cursor = connection.execute(_wrap(sql, len(channels)), params)
        rows = cursor.fetchmany(MAX_ROWS)
        columns = [column[0] for column in cursor.description or ()]
    except sqlite3.Error as exc:
        reason = "liczyło się za długo, uprość zapytanie" if "interrupt" in str(exc).lower() else str(exc)
        raise QueryError(reason) from exc
    finally:
        connection.close()
    return columns, [tuple(_cell(value) for value in row) for row in rows]


def _cell(value: Any) -> Any:
    if isinstance(value, float):
        return round(value, 2)
    if isinstance(value, str) and len(value) > _CELL_MAX:
        return value[: _CELL_MAX - 1] + "…"
    return value


def format_table(columns: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    if not rows:
        return "(pusto)"
    cells = [[str(column) for column in columns]] + [["" if value is None else str(value) for value in row] for row in rows]
    widths = [min(30, max(len(row[index]) for row in cells)) for index in range(len(columns))]
    lines = [" | ".join(value[:width].ljust(width) for value, width in zip(row, widths)).rstrip() for row in cells]
    lines.insert(1, "-+-".join("-" * width for width in widths))
    return "\n".join(lines)


def parse_questions(text: str, limit: int) -> list[str]:
    questions = []
    for line in text.splitlines():
        line = re.sub(r"^\s*(?:[-*•]|\d+[.)])\s*", "", line).strip(" *")
        if line.endswith("?") and 10 <= len(line) <= 200:
            questions.append(line)
    return questions[:limit]
