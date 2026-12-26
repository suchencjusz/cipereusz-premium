from __future__ import annotations

import asyncio
import html
import inspect
import json
import logging
import re
import time
import urllib.error
import urllib.request
import urllib.parse
from html.parser import HTMLParser
from typing import Any, Awaitable, Callable, Collection

from .text import fold

log = logging.getLogger(__name__)

ToolCallable = Callable[[dict[str, Any]], Any | Awaitable[Any]]


class _CoinLimit(Exception):
    """Coingecko odmowil, bo pytan bylo za duzo."""


class _TableParser(HTMLParser):
    """Wiersze tabel z komorek <td>; naglowki <th> pomija."""

    def __init__(self) -> None:
        super().__init__()
        self._in_table = False
        self._in_row = False
        self._in_cell = False
        self.tables: list[list[list[str]]] = []
        self._current_table: list[list[str]] = []
        self._current_row: list[str] = []
        self._current_cell: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "table":
            self._in_table = True
            self._current_table = []
        elif tag == "tr" and self._in_table:
            self._in_row = True
            self._current_row = []
        elif tag == "td" and self._in_row:
            self._in_cell = True
            self._current_cell = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "td" and self._in_cell:
            text = html.unescape("".join(self._current_cell))
            text = re.sub(r"\s+", " ", text).strip()
            self._current_row.append(text)
            self._in_cell = False
        elif tag == "tr" and self._in_row:
            if any(cell for cell in self._current_row):
                self._current_table.append(self._current_row)
            self._in_row = False
        elif tag == "table" and self._in_table:
            if self._current_table:
                self.tables.append(self._current_table)
            self._in_table = False

    def handle_data(self, data: str) -> None:
        if self._in_cell:
            self._current_cell.append(data)


_BROWSER = (
    "Mozilla/5.0 (Linux; Android 7.1.2; TX2) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/77.0.3865.73 Safari/537.36"
)


def _fetch_url(url: str, timeout: int = 10, user_agent: str = _BROWSER) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": user_agent})

    with urllib.request.urlopen(req, timeout=timeout) as response:
        return response.read().decode("utf-8", errors="ignore")


def _weather_text(payload: str) -> str:
    """Pogoda teraz i prognoza na trzy dni z odpowiedzi wttr.in (format j1)."""
    def sky(entry: dict[str, Any]) -> str:
        return (entry.get("lang_pl") or entry["weatherDesc"])[0]["value"].strip()

    data = json.loads(payload)
    now = data["current_condition"][0]
    parts = [
        f"teraz {sky(now)}, {now['temp_C']}°C, odczuwalna {now['FeelsLikeC']}°C, "
        f"wiatr {now['windspeedKmph']} km/h, opady {now['precipMM']} mm"
    ]
    for name, day in zip(("dziś", "jutro", "pojutrze"), data["weather"]):
        hours = {hour["time"]: hour for hour in day["hourly"]}
        times = ", ".join(
            f"{part} {sky(hours[at])} {hours[at]['tempC']}°C "
            f"(deszcz {hours[at]['chanceofrain']}%, śnieg {hours[at]['chanceofsnow']}%)"
            for part, at in (("rano", "900"), ("po południu", "1500"), ("wieczorem", "2100"))
        )
        parts.append(f"{name} ({day['date']}) od {day['mintempC']} do {day['maxtempC']}°C: {times}")
    return " | ".join(parts)


def _parse_first_table_rows(html_text: str) -> list[list[str]]:
    parser = _TableParser()
    parser.feed(html_text)
    if not parser.tables:
        return []
    return parser.tables[0]


def _limit_rows(rows: list[list[str]], limit: int) -> list[list[str]]:
    return rows[: max(1, limit)]


def _match_text(row: list[str]) -> str:
    return f"{row[0]}, {row[2].replace(' ,', ',')}, wygrał: {row[3].replace(' ,', ',') or 'remis'}"


def _player_stats(rows: list[list[str]], wanted: str) -> str:
    """Bilans gracza ze wszystkich meczow; wystarczy fragment nicku, jesli pasuje do jednej osoby."""
    results = [
        (re.split(r"\s*,\s*|\s+vs\s+", row[2]), re.split(r"\s*,\s*", row[3])) for row in rows if len(row) >= 4
    ]
    names = sorted({name for players, _ in results for name in players})
    found = [name for name in names if fold(name) == fold(wanted)]
    found = found or [name for name in names if fold(wanted) in fold(name)]
    if not found:
        return f"nie ma gracza {wanted}"
    if len(found) > 1:
        return f"ktory gracz: {', '.join(found[:10])}"
    player = found[0]
    played = [(players, winners) for players, winners in results if player in players]
    wins = sum(player in winners for _, winners in played)
    draws = sum(not set(winners) & set(players) for players, winners in played)
    return (
        f"gracz {player}, mecze: {len(played)}, wygrane: {wins}, "
        f"przegrane: {len(played) - wins - draws}, remisy: {draws}"
    )


MORE_TOOLS = "wez_narzedzie"


def picked_tool(spare: list[dict[str, Any]], arguments: dict[str, Any]) -> dict[str, Any] | None:
    """Narzedzie, o ktore model poprosil przez more_tools; None, gdy podal zly numer."""
    try:
        number = int(arguments.get("numer") or 0)
    except (TypeError, ValueError):
        return None
    return spare[number - 1] if 1 <= number <= len(spare) else None


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, ToolCallable] = {}
        self._schemas: list[dict[str, Any]] = []
        self._triggers: dict[str, str] = {}
        self._shorts: dict[str, str] = {}

    def register(
        self, name: str, description: str, parameters: dict[str, Any] | None = None, *,
        trigger: str = r"(?!)", short: str = "",
    ):
        """description: pierwsze zdanie mowi, co narzedzie robi, i trafia tez na liste "co umiesz".

        Potem 2-3 przyklady tak, jak ludzie pisza na czacie, i ewentualnie kiedy narzedzia nie uzywac.

        trigger: regex na wiadomosc po fold(); gdy pasuje, model od razu dostaje pelny opis. Moze byc szeroki, bo za duzo
        kosztuje tylko tokeny. Bez niego narzedzie jest na krotkiej liscie i model siega po nie runde pozniej.
        short: 2-5 slow na te liste, bez niego idzie pierwsze zdanie opisu.
        """
        def decorator(func: ToolCallable) -> ToolCallable:
            self._tools[name] = func
            self._triggers[name] = trigger
            self._shorts[name] = short or description.partition(". ")[0]
            schema = {
                "type": "function",
                "function": {
                    "name": name,
                    "description": description,
                    "parameters": parameters
                    or {
                        "type": "object",
                        "properties": {},
                        "additionalProperties": False,
                    },
                },
            }
            self._schemas.append(schema)
            return func

        return decorator

    def schema(self, name: str) -> dict[str, Any]:
        return next(schema for schema in self._schemas if schema["function"]["name"] == name)

    def select(self, text: str, *, without: Collection[str] = ()) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Narzedzia pasujace do wiadomosci i cala reszta, ktora model dostaje tylko jako krotka liste."""
        folded = fold(text)
        fitting, spare = [], []
        for schema in self._schemas:
            name = schema["function"]["name"]
            if name not in without:
                (fitting if re.search(self._triggers[name], folded) else spare).append(schema)
        return fitting, spare

    def more_tools(self, spare: list[dict[str, Any]]) -> dict[str, Any]:
        """Narzedzie, ktorym model dobiera pelny opis czegos z krotkiej listy.

        Lista ma numery zamiast nazw, bo wywolanie narzedzia spoza zapytania groq odrzuca bledem.
        """
        listed = "; ".join(f"{number}. {self._shorts[schema['function']['name']]}" for number, schema in enumerate(spare, 1))
        return {
            "type": "function",
            "function": {
                "name": MORE_TOOLS,
                "description": f"Daje ci narzędzie z listy, gdy żadne inne nie pasuje do prośby. {listed}",
                "parameters": {
                    "type": "object",
                    "properties": {"numer": {"type": "integer"}},
                    "required": ["numer"],
                    "additionalProperties": False,
                },
            },
        }

    def summaries(self) -> list[str]:
        """Pierwsze zdania opisow, czyli co bot umie."""
        return [schema["function"]["description"].partition(". ")[0] for schema in self._schemas]

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        handler = self._tools.get(name)
        if handler is None:
            log.warning("wywolano nieznane narzedzie: %s args=%s", name, arguments)
            return "unknown_tool"

        log.info("tool_call name=%s args=%s", name, arguments)
        started = time.monotonic()

        try:
            result = handler(arguments)
            if inspect.isawaitable(result):
                result = await result
        except Exception as exc:
            elapsed = time.monotonic() - started
            log.exception("blad narzedzia %s (czas=%.3fs)", name, elapsed)
            return f"tool_error:{type(exc).__name__}"

        elapsed = time.monotonic() - started
        text_result = result if isinstance(result, str) else str(result)
        log.info("tool_result name=%s czas=%.3fs wynik=%r", name, elapsed, text_result[:200])

        return text_result


def create_default_tools() -> ToolRegistry:
    registry = ToolRegistry()

    @registry.register(
        name="search_web",
        trigger=r"",
        description=(
            "Szuka w internecie. "
            "Użyj, gdy ktoś pyta o fakt, osobę, newsa, wynik, cenę albo premierę, których nie jesteś pewien: „opowiedz o Tusku”, „co tam w Sejmie”. "
            "Nie do pytań o ludzi z tego czatu."
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string"},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    )
    async def search_web(args: dict[str, Any]) -> str:
        query = str(args.get("query", "")).strip()
        
        if not query:
            return "brak query"
        
        max_results = int(args.get("max_results", 3) or 3)
        max_results = max(1, min(5, max_results))

        def _do_search() -> list[dict[str, str]]:
            from ddgs import DDGS

            out: list[dict[str, str]] = []
            with DDGS() as ddgs:
                for item in ddgs.text(query, max_results=max_results):
                    if not isinstance(item, dict):
                        continue
                    title = str(item.get("title", "")).strip()
                    url = str(item.get("href", item.get("url", ""))).strip()
                    body = str(item.get("body", item.get("snippet", ""))).strip()
                    if title or url or body:
                        out.append({"title": title, "url": url, "body": body})
            return out

        try:
            results = await asyncio.to_thread(_do_search)
        except Exception:
            return "blad szukania"

        if not results:
            return "nic nie znalazlem"
        
        lines: list[str] = []
        
        for item in results[:max_results]:
            title = item.get("title", "")
            url = item.get("url", "")
            body = item.get("body", "")
            line = " - ".join(part for part in [title, url, body] if part)
            if line:
                lines.append(line)
        
        text = " | ".join(lines)
        
        return text[:1200]

    @registry.register(
        name="wikipedia_lookup",
        short="hasło z Wikipedii",
        trigger=r"\b(?:kim\b|czym\b|co (?:to|znaczy|oznacza)|kto (?:to|byl)|(?:wy|ob)jasni|(?:wy)?tlumacz|definicj|wiki|opowiedz|histori)",
        description=(
            "Streszcza hasło z Wikipedii. "
            "Użyj przy: „kto to był Piłsudski”, „wytłumacz fotosyntezę”. "
            "Świeże sprawy sprawdzaj w search_web."
        ),
        parameters={
            "type": "object",
            "properties": {
                "topic": {"type": "string"},
            },
            "required": ["topic"],
            "additionalProperties": False,
        },
    )
    async def wikipedia_lookup(args: dict[str, Any]) -> str:
        topic = str(args.get("topic", "")).strip()
        if not topic:
            return "brak tematu"

        lang = str(args.get("lang", "pl")).strip() or "pl"
        if lang not in ("pl", "en"):
            lang = "pl"

        def _do_lookup() -> str:
            search_url = (
                f"https://{lang}.wikipedia.org/w/api.php?action=opensearch&format=json"
                f"&limit=1&namespace=0&search={urllib.parse.quote(topic)}"
            )
            raw = _fetch_url(search_url, timeout=8)
            data = json.loads(raw)
            titles = data[1] if isinstance(data, list) and len(data) > 1 else []
            if not titles:
                return ""
            title = titles[0]

            summary_url = f"https://{lang}.wikipedia.org/api/rest_v1/page/summary/{urllib.parse.quote(title)}"
            raw_summary = _fetch_url(summary_url, timeout=8)
            summary_data = json.loads(raw_summary)
            extract = str(summary_data.get("extract", "")).strip()
            return extract

        try:
            extract = await asyncio.to_thread(_do_lookup)
        except Exception:
            return "blad wikipedii"

        if not extract:
            return "nic nie znalazlem na wikipedii"

        return extract[:1200]

    @registry.register(
        name="get_weather",
        short="pogoda i prognoza",
        trigger=(
            r"\b(?:pogod|prognoz|deszcz|(?:po)?pada\b|padal|(?:u|na)?leje\b|lalo\b|lac\b|snieg|temperatur|stopni|ciepl|zimn|mroz|(?:z)?marzn"
            r"|goraco|upal|burz|wiatr|wieje|slon(?:ce|eczn)|parasol|kurtk|czapk|jutr|pojutrz|weekend|na dworze|na zewnatrz|na polu)"
        ),
        description=(
            "Podaje aktualną pogodę oraz prognozę na dziś, jutro i pojutrze. "
            "Użyj też, gdy słowo „pogoda” nie pada: „leje u was?”, „brać kurtkę?”, „jak na jutro i pojutrze?”."
        ),
        parameters={
            "type": "object",
            "properties": {
                "location": {"type": "string", "description": "miasto w mianowniku, domyslnie Katowice"},
            },
            "additionalProperties": False,
        },
    )
    async def get_weather(args: dict[str, Any]) -> str:
        location = str(args.get("location", "Katowice")).strip() or "Katowice"

        url = f"https://wttr.in/{urllib.parse.quote(location)}?format=j1&lang=pl"

        try:
            return f"{location}: {_weather_text(await asyncio.to_thread(_fetch_url, url, 10, user_agent='curl/8.5.0'))}"
        except Exception:
            log.warning("pogoda: wttr.in nie odpowiada albo odeslal cos innego niz dane", exc_info=True)
            return "blad pogody"

    @registry.register(
        name="sprawdz_krypto",
        short="kurs krypto",
        trigger=r"\b(?:krypt|bit(?:ek|k|coin)|btc|eth|doge|solan|sol\b|xrp|coin|kurs|token)",
        description=(
            "Podaje kurs kryptowaluty. "
            "Użyj przy: „po ile bitek”, „doge rośnie?”. "
            "Nie do zwykłych walut i akcji."
        ),
        parameters={
            "type": "object",
            "properties": {
                "coin_id": {
                    "type": "string",
                    "description": "nazwa albo symbol, np. bitcoin, BTC",
                }
            },
            "additionalProperties": False,
        },
    )
    async def sprawdz_krypto(args: dict[str, Any]) -> str:
        coin_id = str(args.get("coin_id", "bitcoin")).strip() or "bitcoin"

        def _fetch() -> str:
            import requests

            def get(path: str, **params: str) -> Any:
                response = requests.get(f"https://api.coingecko.com/api/v3/{path}", params=params, timeout=5)
                if response.status_code == 429:
                    raise _CoinLimit
                if response.status_code != 200:
                    raise ValueError(f"status {response.status_code}")
                return response.json()

            try:
                # cennik zna tylko id, a wyszukiwarka takze symbole i nazwy, od najwiekszej waluty
                coins = get("search", query=coin_id)["coins"]
                if not coins:
                    return f"nie znalazlem krypto o nazwie {coin_id}"
                coin = coins[0]
                price = get("simple/price", ids=coin["id"], vs_currencies="usd,pln")[coin["id"]]
                return f"aktualna cena {coin['name']}: {price['usd']} usd {price['pln']} pln"
            except _CoinLimit:
                return "limit zapytan do api osiagniety sprobuj za minute"
            except Exception:
                log.warning("krypto: coingecko nie odpowiada", exc_info=True)
                return "blad polaczenia z rynkiem krypto"

        return await asyncio.to_thread(_fetch)

    @registry.register(
        name="bilard_stats",
        short="wyniki bilarda",
        trigger=r"\b(?:bilard|bil[aey]?\b|kij|stol|ranking|mecz|krol|kranus|(?:za)?gra(?:l|ja|li)|wymiat|wygr|przegr|ogra)",
        description=(
            "Podaje wyniki i ranking bilarda ekipy (Kranus Pro). "
            "Użyj przy: „kto wymiata w bila”, „kto dziś grał”."
        ),
        parameters={
            "type": "object",
            "properties": {
                "scope": {
                    "type": "string",
                    "enum": ["today", "matches", "ranking", "players", "player"],
                    "description": "ranking: kto jest krolem, today: dzisiejsze mecze, player: jedna osoba",
                },
                "player": {"type": "string", "description": "nick, tylko dla scope=player"},
            },
            "required": ["scope"],
            "additionalProperties": False,
        },
    )
    def bilard_stats(args: dict[str, Any]) -> str:
        scope = str(args.get("scope", "")).strip()
        raw_limit = args.get("limit", 5)

        try:
            limit = int(raw_limit)  # Groq sometimes emits "5" as a string
        except (TypeError, ValueError):
            limit = 5
            
        limit = max(1, min(50, limit))
        base = "https://bilard.kranus.pro"

        try:
            if scope == "today":
                html_text = _fetch_url(base)
                if "Brak meczy dzisiaj" in html_text:
                    return "dzisiaj 0 meczy"
                rows = _parse_first_table_rows(html_text)
                rows = _limit_rows(rows, limit)
                return "dzisiaj: " + " | ".join(
                    _match_text(row) for row in rows if len(row) >= 4
                )

            if scope == "matches":
                html_text = _fetch_url(f"{base}/matches")
                rows = _parse_first_table_rows(html_text)
                rows = _limit_rows(rows, limit)
                return "mecze: " + " | ".join(
                    _match_text(row) for row in rows if len(row) >= 4
                )

            if scope == "ranking":
                html_text = _fetch_url(f"{base}/ranking")
                rows = _parse_first_table_rows(html_text)
                rows = _limit_rows(rows, limit)
                return "ranking: " + " | ".join(
                    f"{row[0]}. {row[1]}, mecze: {row[2]}, wygrane: {row[3]} ({row[4]})" for row in rows if len(row) >= 5
                )

            if scope == "players":
                html_text = _fetch_url(f"{base}/players")
                rows = _parse_first_table_rows(html_text)
                rows = _limit_rows(rows, limit)
                return "gracze: " + ", ".join(row[1] for row in rows if len(row) >= 2)

            if scope == "player":
                player = str(args.get("player", "")).strip()
                if not player:
                    return "brak gracza"
                rows = _parse_first_table_rows(_fetch_url(f"{base}/matches"))
                return _player_stats(rows, player)
        except urllib.error.URLError:
            return "blad pobierania"

        return "nieznany scope"

    @registry.register(
        name="filmweb_ostatnie_filmy",
        short="oceny z Filmwebu",
        trigger=r"\b(?:filmweb|film|serial|(?:o|obe)?glada|ocen)",
        description=(
            "Pokazuje ostatnie oceny z Filmwebu. "
            "Użyj przy: „zobacz, co oglądał jan123”. "
            "Bez loginu najpierw o niego zapytaj."
        ),
        parameters={
            "type": "object",
            "properties": {
                "username": {"type": "string", "description": "login na filmwebie"},
            },
            "required": ["username"],
            "additionalProperties": False,
        },
    )
    async def filmweb_ostatnie_filmy(args: dict[str, Any]) -> str:
        username = str(args.get("username", "")).strip()
        if not username:
            return "brak nicku"

        try:
            limit = int(args.get("limit", 5) or 5)
        except (TypeError, ValueError):
            limit = 5
        limit = max(1, min(10, limit))

        def _do_lookup() -> str:
            headers = {"User-Agent": _BROWSER}

            def _get_json(url: str, timeout: int = 8) -> Any:
                req = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    return json.loads(resp.read().decode("utf-8", errors="ignore"))

            id_url = f"https://www.filmweb.pl/api/v1/users/{urllib.parse.quote(username)}/id"
            try:
                id_data = _get_json(id_url)
            except Exception:
                return "nie znalazlem takiego uzytkownika na filmweb (zly nick albo prywatny profil)"

            user_id = id_data.get("userId") if isinstance(id_data, dict) else None
            if user_id is None:
                return "nie znalazlem takiego uzytkownika na filmweb"

            votes_url = f"https://www.filmweb.pl/api/v1/users/{user_id}/votes/film"
            try:
                votes_data = _get_json(votes_url)
            except Exception:
                return "profil prywatny albo brak ocenionych filmow"

            if isinstance(votes_data, list):
                votes = votes_data
            elif isinstance(votes_data, dict):
                votes = votes_data.get("votes", [])
            else:
                votes = []

            if not votes:
                return f"{username} nic jeszcze nie ocenil na filmweb"

            def _vote_movie_id(vote: Any) -> Any:
                entry = vote.get("id") if isinstance(vote, dict) else None
                if isinstance(entry, dict):
                    return entry.get("id")
                return entry

            entries: list[str] = []
            # bierzemy zapas, bo pojedyncze zapytania o tytul moga sie nie udac
            for vote in votes[: limit * 2]:
                if len(entries) >= limit:
                    break
                movie_id = _vote_movie_id(vote)
                if movie_id is None:
                    continue
                rate = vote.get("rate") if isinstance(vote, dict) else None

                title = None
                try:
                    info_data = _get_json(f"https://www.filmweb.pl/api/v1/title/{movie_id}/info", timeout=6)
                    if isinstance(info_data, dict):
                        title = info_data.get("title") or info_data.get("originalTitle") or info_data.get("name")
                except Exception:
                    title = None

                label = str(title) if title else f"film o id {movie_id}"
                entries.append(f"{label} ({rate}/10)" if rate else label)

            if not entries:
                return "nie udalo sie pobrac szczegolow ocenionych filmow"

            return f"ostatnio na filmweb ({username}): " + " | ".join(entries)

        try:
            return await asyncio.to_thread(_do_lookup)
        except Exception:
            return "blad polaczenia z filmweb"

    return registry
