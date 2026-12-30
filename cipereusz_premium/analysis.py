"""Analizy archiwum: model pisze zapytanie SQL, bot liczy je na kopii tylko do odczytu, model komentuje liczby.

Model widzi tylko widoki jednego serwera: `wiadomosci` i, gdy dziala dziennik glosowego, `glosowy`.
Baza jest otwarta tylko do odczytu, autoryzator wpuszcza wylacznie czytanie tabel z wiadomosciami i wizytami, a zapytanie ma limit czasu i wierszy.
"""

from __future__ import annotations

import random
import re
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

MAX_ROWS = 15
TIMEOUT = 5.0
_CELL_MAX = 60

SQL_PROMPT = """
Piszesz jedno zapytanie SQLite, które odpowie na pytanie o czat grupy znajomych z Discorda.

{schema}

ZASADY:
- tylko jedno zapytanie SELECT (może zaczynać się od WITH), tylko do tabel opisanych wyżej; krótkie, do 25 linii
- wynik najwyżej 15 wierszy: zawsze ORDER BY i LIMIT; kolumny nazwij po polsku (AS ...)
- treści wiadomości nie wypisuj w całości, licz je albo szukaj w nich słów: lower(tresc) LIKE '%slowo%'
- lower() nie zmienia polskich wielkich liter (Ż, Ł, Ś), więc słowa szukaj bez polskich znaków, gdy się da
- liczby z przecinkiem zaokrąglaj: ROUND(..., 1); procenty licz jako 100.0 * SUM(warunek) / COUNT(*)
- obok procentu podaj w osobnej kolumnie liczby, z których powstał; na pytanie "kto" wypisz nicki
- na dniach i godzinach działają date(), julianday(), strftime(); okna typu LAG() OVER (ORDER BY kiedy) też
- treść mówi tylko o tym, co ktoś napisał: nie zgaduj z niej, co robił ani gdzie był
- gdy opisane kolumny nie zawierają tego, o co jest pytanie, zamiast zapytania napisz: BRAK DANYCH: krótki powód
- odpowiedz samym zapytaniem w bloku ```sql, bez wyjaśnień

PRZYKŁADY DOBRYCH ZAPYTAŃ:
{examples}
""".strip()

QUESTIONS_PROMPT = """
Przeglądasz archiwum czatu grupy znajomych z Discorda. Wymyśl {count} ciekawe pytania o zwyczaje całej grupy,
na które da się odpowiedzieć liczbami z tej tabeli:

{schema}

KLOCKI: każda linia to zestaw do złożenia w jedno pytanie (co liczyć, w podziale na co, dla czego).
Ułóż z nich pytania, które brzmią ciekawie, możesz klocki zmieniać i łączyć po swojemu:
{pieces}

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

# klocki do pytan: co liczyc, w podziale na co i zawezenie; bot losuje z nich zestawy na kazda noc
MEASURES = (
    "liczba wiadomości", "liczba różnych osób", "średnia długość wiadomości", "odsetek wiadomości z pytajnikiem",
    "odsetek wiadomości z wykrzyknikiem", "odsetek wiadomości z linkiem", "odsetek śmiechów (xd, haha)",
    "liczba aktywnych dni", "średnio wiadomości na aktywny dzień", "najdłuższa wiadomość",
    "odsetek bardzo krótkich wiadomości (do 5 znaków)", "średni odstęp między wiadomościami",
)
DIMENSIONS = (
    "godzina", "dzień tygodnia", "kanał", "miesiąc", "rok", "pora dnia (noc, rano, popołudnie, wieczór)",
    "weekend czy tydzień", "autor (tylko neutralne porównania)", "długość wiadomości (krótkie, średnie, długie)",
)
SCOPES = (
    "tylko noc (0-5)", "tylko weekend", "ostatnie 30 dni", "ostatni rok", "tylko długie wiadomości (ponad 100 znaków)",
    "porównanie: ten miesiąc i poprzedni", "porównanie: pierwszy rok archiwum i ostatni",
)
# gotowe pytania, ktore wymagaja sprytniejszego zapytania
SPECIALS = (
    "najdłuższe cisze na czacie i kto je przerwał",
    "rekordowe dni: kiedy napisaliście najwięcej",
    "kto najczęściej zaczyna dzień (pierwsza wiadomość po 6 rano)",
    "kto najczęściej ma ostatnie słowo przed północą",
    "o której godzinie czat najszybciej się rozkręca (najkrótsze odstępy między wiadomościami)",
    "który kanał umarł: gdzie kiedyś pisaliście dużo, a teraz prawie nic",
    "w jakie dni tygodnia zdarzają się najdłuższe rozmowy w nocy",
    "jak zmieniała się liczba wiadomości miesiąc po miesiącu",
)
# wzory zapytan sprawdzone na prawdziwym widoku (testy uruchamiaja kazdy), model uczy sie z nich skladni
EXAMPLES = (
    ("O której godzinie piszemy najwięcej?",
     "SELECT godzina, COUNT(*) AS wiadomosci FROM wiadomosci GROUP BY godzina ORDER BY wiadomosci DESC LIMIT 5"),
    ("Czy w weekend piszemy więcej niż w tygodniu?",
     "SELECT CASE WHEN dzien_tygodnia IN ('sobota', 'niedziela') THEN 'weekend' ELSE 'tydzień' END AS kiedy_pisane, "
     "ROUND(COUNT(*) * 1.0 / COUNT(DISTINCT dzien), 1) AS srednio_dziennie FROM wiadomosci GROUP BY 1 ORDER BY 2 DESC"),
    ("Jak często pada słowo kebab miesiąc po miesiącu?",
     "SELECT substr(dzien, 1, 7) AS miesiac, COUNT(*) AS ile FROM wiadomosci "
     "WHERE lower(tresc) LIKE '%kebab%' GROUP BY miesiac ORDER BY miesiac DESC LIMIT 12"),
    ("Jakie były najdłuższe cisze i kto je przerwał?",
     "WITH odstepy AS (SELECT kiedy, autor, (julianday(kiedy) - julianday(LAG(kiedy) OVER (ORDER BY kiedy))) * 24 "
     "AS godziny FROM wiadomosci) SELECT kiedy AS przerwana, autor AS kto_przerwal, ROUND(godziny, 1) AS godziny_ciszy "
     "FROM odstepy WHERE godziny IS NOT NULL ORDER BY godziny DESC LIMIT 5"),
    ("Kto najczęściej zaczyna dzień?",
     "WITH pierwsze AS (SELECT autor, ROW_NUMBER() OVER (PARTITION BY dzien ORDER BY kiedy) AS nr "
     "FROM wiadomosci WHERE godzina >= 6) SELECT autor, COUNT(*) AS dni FROM pierwsze WHERE nr = 1 "
     "GROUP BY autor ORDER BY dni DESC LIMIT 5"),
    ("Na którym kanale najczęściej zadajemy pytania?",
     "SELECT kanal, ROUND(100.0 * SUM(tresc LIKE '%?%') / COUNT(*), 1) AS procent_pytan, COUNT(*) AS wiadomosci "
     "FROM wiadomosci GROUP BY kanal HAVING COUNT(*) >= 50 ORDER BY procent_pytan DESC LIMIT 5"),
    ("O jakiej porze dnia piszemy najdłuższe wiadomości?",
     "SELECT CASE WHEN godzina < 6 THEN 'noc' WHEN godzina < 12 THEN 'rano' WHEN godzina < 18 THEN 'popołudnie' "
     "ELSE 'wieczór' END AS pora, ROUND(AVG(dlugosc), 1) AS srednia_dlugosc, COUNT(*) AS wiadomosci "
     "FROM wiadomosci GROUP BY pora ORDER BY srednia_dlugosc DESC"),
    ("Ile pisaliśmy w ostatnich 30 dniach w porównaniu z poprzednimi 30?",
     "SELECT CASE WHEN dzien >= date('now', '-30 days') THEN 'ostatnie 30 dni' ELSE 'poprzednie 30 dni' END AS okres, "
     "COUNT(*) AS wiadomosci, COUNT(DISTINCT autor) AS osoby FROM wiadomosci "
     "WHERE dzien >= date('now', '-60 days') GROUP BY okres ORDER BY okres"),
)
# tylko gdy jest dziennik glosowego
VOICE_EXAMPLES = (
    ("Kto pisze, siedząc na głosowym, i jaki to procent wszystkich piszących?",
     "WITH osoby AS (SELECT MAX(autor) AS autor, SUM(na_glosowym) AS ile FROM wiadomosci "
     "WHERE na_glosowym IS NOT NULL GROUP BY osoba_id) SELECT autor AS kto, ile AS wiadomosci_z_glosowego, "
     "(SELECT SUM(ile > 0) || ' z ' || COUNT(*) FROM osoby) AS ile_osob, "
     "(SELECT ROUND(100.0 * SUM(ile > 0) / COUNT(*), 1) FROM osoby) AS procent_osob "
     "FROM osoby WHERE ile > 0 ORDER BY ile DESC LIMIT 15"),
    ("Na którym kanale głosowym siedzimy najdłużej?",
     "SELECT kanal, ROUND(SUM(minuty) / 60, 1) AS osobogodziny, COUNT(DISTINCT osoba_id) AS osoby "
     "FROM glosowy GROUP BY kanal ORDER BY osobogodziny DESC LIMIT 5"),
)

_WEEKDAYS = ("niedziela", "poniedziałek", "wtorek", "środa", "czwartek", "piątek", "sobota")
_FORBIDDEN = re.compile(r"\b(messages|visits|pokes|science_\w+|voice_hours|complete_channels|sqlite_\w*|pragma|attach)\b", re.IGNORECASE)
_OTHER_TABLES = {"pokes", "science_studies", "science_trials", "voice_hours", "complete_channels"}
_ALLOWED_ACTIONS = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}


@dataclass(slots=True)
class Voice:
    """Dziennik glosowego: plik bazy, pierwsza zapisana chwila i kanaly, ktorych nie widzi caly serwer."""

    path: str
    since: float
    hidden: frozenset[int] = frozenset()


class QueryError(Exception):
    """Zapytanie odrzucone albo nieudane; tresc trafia z powrotem do modelu."""


@dataclass(slots=True)
class Analysis:
    question: str
    sql: str
    columns: list[str]
    rows: list[tuple[Any, ...]]
    summary: str = ""
    # odrzucone wczesniej zapytania i powody, do testow admina
    rejected: list[tuple[str, str]] = field(default_factory=list)
    # zastrzezenie do liczb, np. od kiedy sa dane
    note: str = ""

    @property
    def table(self) -> str:
        return format_table(self.columns, self.rows)

    def to_json(self) -> dict[str, Any]:
        return {"question": self.question, "sql": self.sql, "columns": self.columns,
                "rows": [list(row) for row in self.rows], "summary": self.summary,
                "rejected": [list(pair) for pair in self.rejected], "note": self.note}

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> "Analysis":
        return cls(data["question"], data["sql"], list(data["columns"]), [tuple(row) for row in data["rows"]],
                   data.get("summary", ""), [tuple(pair) for pair in data.get("rejected", [])],
                   data.get("note", ""))


def schema(count: int, first: str, last: str, voice_since: str = "") -> str:
    """voice_since: od kiedy jest dziennik glosowego, puste, gdy go nie ma."""
    text = (
        "Tabela wiadomosci, jedna wiadomość człowieka w wierszu (bez botów):\n"
        "- id: numer wiadomości\n"
        "- kanal: nazwa kanału\n"
        "- autor: nick autora\n"
        "- osoba_id: stały numer autora\n"
        "- kiedy: data i godzina jako tekst 'RRRR-MM-DD GG:MM:SS', czas polski\n"
        "- dzien: data jako tekst 'RRRR-MM-DD'\n"
        "- godzina: liczba 0-23\n"
        f"- dzien_tygodnia: tekst, jeden z: {', '.join(_WEEKDAYS[1:] + _WEEKDAYS[:1])}\n"
        "- tresc: tekst wiadomości\n"
        "- dlugosc: liczba znaków wiadomości\n"
        f"Dane od {first} do {last}, razem {count} wiadomości."
    )
    if not voice_since:
        return f"{text}\nO tym, kto siedział na kanale głosowym, nie ma żadnych danych."
    return (
        f"{text}\n"
        "Dodatkowa kolumna w wiadomosci:\n"
        "- na_glosowym: 1, gdy autor w chwili pisania siedział na kanale głosowym, 0, gdy nie, "
        f"NULL przed {voice_since}, bo wtedy tego nie zapisywano; pytając o głosowy, "
        "zawsze dodaj WHERE na_glosowym IS NOT NULL\n\n"
        "Tabela glosowy, jeden pobyt osoby na kanale głosowym w wierszu:\n"
        "- osoba_id: ten sam numer co w wiadomosci\n"
        "- autor: nick osoby\n"
        "- kanal: nazwa kanału głosowego\n"
        "- wejscie, wyjscie: tekst 'RRRR-MM-DD GG:MM:SS', czas polski\n"
        "- dzien: dzień wejścia 'RRRR-MM-DD'\n"
        "- minuty: długość pobytu\n"
        f"Dane o głosowym są dopiero od {voice_since}, bez kanału afk i bez kanałów prywatnych."
    )


def examples_text(count: int = 5, rng: random.Random | None = None, *, voice: bool = False) -> str:
    """Kilka przykladow na raz; pierwsze trzy (proste) zawsze, reszta losowa, zeby prompt nie puchl."""
    rng = rng or random.Random()
    chosen = list(EXAMPLES[:3]) + rng.sample(EXAMPLES[3:], max(0, min(count, len(EXAMPLES)) - 3))
    if voice:
        chosen += VOICE_EXAMPLES
    return "\n\n".join(f"-- {question}\n{sql}" for question, sql in chosen)


def pieces_text(words: Iterable[str] = (), channels: Iterable[str] = (), count: int = 6, rng: random.Random | None = None) -> str:
    """Losowe zestawy klockow; slowa serwera i nazwy kanalow ida jako zawezenia."""
    rng = rng or random.Random()
    scopes = [*SCOPES, *(f"tylko wiadomości ze słowem „{word}”" for word in words),
              *(f"tylko kanał #{name}" for name in channels)]
    lines = []
    for _ in range(max(1, count - 2)):
        line = f"- {rng.choice(MEASURES)} | w podziale na: {rng.choice(DIMENSIONS)}"
        if rng.random() < 0.6:
            line += f" | {rng.choice(scopes)}"
        lines.append(line)
    lines += [f"- {special}" for special in rng.sample(SPECIALS, 2)]
    return "\n".join(lines)


def extract_sql(text: str) -> str:
    # bez konca bloku tez, zeby model dostal z powrotem samo zapytanie
    match = re.search(r"```(?:sql)?\s*(.*?)(?:```|$)", text, re.DOTALL | re.IGNORECASE)
    sql = (match[1] if match else text).strip()
    return sql.rstrip(";").strip()


def is_cut(text: str) -> bool:
    """Otwarty i niezamkniety blok kodu: modelowi skonczyly sie tokeny w polowie zapytania."""
    return text.count("```") % 2 == 1


def no_data(text: str) -> str | None:
    """Powod, gdy model przyznal, ze w tabelach nie ma tego, o co pytano."""
    match = re.match(r"\W*brak danych\b[\s:*.,-]*(.*)", text, re.DOTALL | re.IGNORECASE)
    return " ".join(match[1].replace("`", "").split()) if match else None


def uses_voice(sql: str) -> bool:
    return re.search(r"\b(na_glosowym|glosowy)\b", sql, re.IGNORECASE) is not None


def check_sql(sql: str) -> None:
    if not re.match(r"(?is)^\s*(select|with)\b", sql):
        raise QueryError("zapytanie musi zaczynać się od SELECT albo WITH")
    if ";" in sql:
        raise QueryError("tylko jedno zapytanie, bez średników")
    found = _FORBIDDEN.search(sql)
    if found:
        raise QueryError(f"nie wolno używać {found[0]}, są tylko tabele z opisu")


def _wrap(sql: str, channels: int, voice: Voice | None = None) -> str:
    """Doklejka widokow przed zapytanie modelu (tez gdy samo zaczyna sie od WITH)."""
    values = ", ".join("(?, ?)" for _ in range(channels)) if channels else ""
    known = f"kanaly(channel_id, nazwa) AS (VALUES {values})" if channels else (
        "kanaly(channel_id, nazwa) AS (SELECT NULL, NULL WHERE 0)"
    )
    weekday = " ".join(f"WHEN '{index}' THEN '{name}'" for index, name in enumerate(_WEEKDAYS))
    on_voice, visits = "NULL", ""
    if voice is not None:
        shown = "v.public AND NOT v.afk AND v.channel_id NOT IN ({})".format(", ".join(str(int(i)) for i in voice.hidden))
        # wizyty jednej osoby nie zachodza na siebie, wiec wystarczy ostatnia zaczeta przed wiadomoscia
        on_voice = (
            f"CASE WHEN m.at >= {float(voice.since)!r} THEN COALESCE((SELECT v.end >= m.at AND {shown} "
            "FROM dziennik.visits v WHERE v.guild_id = m.guild_id AND v.user_id = m.author_id AND v.start <= m.at "
            "ORDER BY v.start DESC LIMIT 1), 0) END"
        )
        visits = (
            ", glosowy AS (SELECT v.user_id AS osoba_id, v.name AS autor, v.channel AS kanal, "
            "datetime(v.start, 'unixepoch', 'localtime') AS wejscie, datetime(v.end, 'unixepoch', 'localtime') AS wyjscie, "
            "date(v.start, 'unixepoch', 'localtime') AS dzien, (v.end - v.start) / 60.0 AS minuty "
            f"FROM dziennik.visits v WHERE v.guild_id = ? AND {shown})"
        )
    view = (
        "wiadomosci AS (SELECT m.id AS id, COALESCE(k.nazwa, 'inny') AS kanal, m.author AS autor, m.author_id AS osoba_id, "
        "datetime(m.at, 'unixepoch', 'localtime') AS kiedy, date(m.at, 'unixepoch', 'localtime') AS dzien, "
        "CAST(strftime('%H', m.at, 'unixepoch', 'localtime') AS INTEGER) AS godzina, "
        f"CASE strftime('%w', m.at, 'unixepoch', 'localtime') {weekday} END AS dzien_tygodnia, "
        "m.content AS tresc, length(m.content) AS dlugosc, "
        f"{on_voice} AS na_glosowym "
        "FROM messages m LEFT JOIN kanaly k ON k.channel_id = m.channel_id WHERE m.guild_id = ?)" + visits
    )
    match = re.match(r"(?is)^\s*with\s+(recursive\s+)?", sql)
    if match:
        return f"WITH {match[1] or ''}{known}, {view}, {sql[match.end():]}"
    return f"WITH {known}, {view} {sql}"


def run_query(
    path: str, guild_id: int, channels: Mapping[int, str], sql: str, voice: Voice | None = None
) -> tuple[list[str], list[tuple]]:
    """Liczy zapytanie na bazie tylko do odczytu. Rzuca QueryError z powodem po polsku."""
    check_sql(sql)
    params: list[Any] = [value for item in channels.items() for value in item] + [guild_id]
    if voice is not None:
        params.append(guild_id)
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
        if voice is not None:
            connection.execute("ATTACH ? AS dziennik", (f"{Path(voice.path).resolve().as_uri()}?mode=ro",))
        connection.set_authorizer(authorize)
        connection.set_progress_handler(lambda: int(time.monotonic() > deadline), 10_000)
        cursor = connection.execute(_wrap(sql, len(channels), voice), params)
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
