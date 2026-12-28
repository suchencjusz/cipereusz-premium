from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import time
import urllib.request
import urllib.parse
from collections import Counter
from datetime import datetime
from typing import Any, Awaitable, Callable, Collection
from zoneinfo import ZoneInfo

from .persona import TIMEZONE
from .text import fold

log = logging.getLogger(__name__)

ToolCallable = Callable[[dict[str, Any]], Any | Awaitable[Any]]


class _CoinLimit(Exception):
    """Coingecko odmowil, bo pytan bylo za duzo."""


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


_BILARD_API = "https://bilard.kranus.pro/api"


def _bilard_match(match: dict[str, Any]) -> str:
    winners, losers = (", ".join(player["nick"] for player in match[side]) for side in ("winners", "losers"))
    return f"{match['date'][:16].replace('T', ' ')}, {winners} vs {losers}, wygrał: {winners}"


def _bilard_find(players: list[dict[str, Any]], wanted: str) -> dict[str, Any] | str:
    """Gracz o tym nicku albo jego fragmencie, jesli pasuje do jednej osoby; inaczej odpowiedz, czemu go nie ma."""
    found = [player for player in players if fold(player["nick"]) == fold(wanted)]
    found = found or [player for player in players if fold(wanted) in fold(player["nick"])]
    if not found:
        return f"nie ma gracza {wanted}"
    if len(found) > 1:
        return f"ktory gracz: {', '.join(player['nick'] for player in found[:10])}"
    return found[0]


def _bilard_won(match: dict[str, Any], nick: str) -> bool:
    return any(player["nick"] == nick for player in match["winners"])


def _bilard_form(matches: list[dict[str, Any]], nick: str) -> str:
    change = sum(
        player["elo_change"] for match in matches for player in match["winners"] + match["losers"] if player["nick"] == nick
    )
    wins = sum(_bilard_won(match, nick) for match in matches)
    return f"forma z ostatnich {len(matches)} meczy: wygrane {wins}, elo {change:+.1f}"


def _bilard_habits(stats: dict[str, Any]) -> str:
    """Kiedy ekipa gra najczesciej i kto gra przeciwko komu."""
    days = ("poniedziałek", "wtorek", "środa", "czwartek", "piątek", "sobota", "niedziela")
    per_day: Counter[str] = Counter()
    per_hour: Counter[str] = Counter()
    for slot in stats["hours"]:
        per_day[days[slot["day"]]] += slot["matches"]
        per_hour[f"{slot['hour']}:00"] += slot["matches"]

    def top(counts: Counter[str]) -> str:
        return ", ".join(f"{name} ({count})" for name, count in counts.most_common(3))

    pairs = Counter({" vs ".join(pair["players"]): pair["matches"] for pair in stats["rivals"]})
    return f"wszystkich meczy: {stats['total']} | dni: {top(per_day)} | godziny: {top(per_hour)} | pary: {top(pairs)}"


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
        trigger=r"\b(?:bilard|bil[aey]?\b|kij|stol|ranking|mecz|krol|kranus|(?:za)?gra(?:l|ja|li)|wymiat|wygr|przegr|ogra|pojedyn|w formie)",
        description=(
            "Podaje wyniki i ranking bilarda ekipy (Kranus Pro). "
            "Użyj przy: „kto wymiata w bila”, „kto dziś grał”, „jak stoi jan z olą”."
        ),
        parameters={
            "type": "object",
            "properties": {
                "scope": {
                    "type": "string",
                    "enum": ["today", "matches", "ranking", "players", "player", "habits"],
                    "description": (
                        "ranking: kto jest krolem, today: dzisiejsze mecze, player: bilans i forma osoby albo pojedynek dwoch, "
                        "habits: kiedy i kto z kim gra najczesciej"
                    ),
                },
                "player": {"type": "string", "description": "nick, tylko dla scope=player"},
                "rival": {"type": "string", "description": "nick przeciwnika, gdy pytaja o pojedynek dwoch osob"},
            },
            "required": ["scope"],
            "additionalProperties": False,
        },
    )
    async def bilard_stats(args: dict[str, Any]) -> str:
        scope = str(args.get("scope", "")).strip()

        try:
            limit = int(args.get("limit", 5))  # Groq sometimes emits "5" as a string
        except (TypeError, ValueError):
            limit = 5
        limit = max(1, min(50, limit))

        async def get(path: str) -> Any:
            return json.loads(await asyncio.to_thread(_fetch_url, f"{_BILARD_API}/{path}"))

        try:
            if scope == "today":
                # api nie filtruje po dacie, a 200 najnowszych meczow z zapasem pokrywa jeden dzien
                today = datetime.now(ZoneInfo(TIMEZONE)).date().isoformat()
                matches = [match for match in (await get("matches?limit=200"))["matches"] if match["date"].startswith(today)]
                if not matches:
                    return "dzisiaj 0 meczy"
                return f"dzisiaj meczy: {len(matches)}, ostatnie: " + " | ".join(map(_bilard_match, matches[:limit]))

            if scope == "matches":
                return "mecze: " + " | ".join(map(_bilard_match, (await get(f"matches?limit={limit}"))["matches"]))

            if scope == "ranking":
                return "ranking: " + " | ".join(
                    f"{place}. {player['nick']}, elo: {player['elo']}, mecze: {player['matches']}, "
                    f"wygrane: {player['wins']} ({player['win_ratio']}%)"
                    for place, player in enumerate((await get("players"))["players"][:limit], 1)
                )

            if scope == "players":
                return "gracze: " + ", ".join(player["nick"] for player in (await get("players"))["players"])

            if scope == "habits":
                return _bilard_habits(await get("stats"))

            if scope == "player":
                wanted = str(args.get("player") or "").strip()
                if not wanted:
                    return "brak gracza"
                players = (await get("players"))["players"]
                player = _bilard_find(players, wanted)
                if isinstance(player, str):
                    return player
                nick = player["nick"]

                rival_wanted = str(args.get("rival") or "").strip()
                if not rival_wanted:
                    query = urllib.parse.urlencode({"player": nick, "limit": 10})
                    form = _bilard_form((await get(f"matches?{query}"))["matches"], nick)
                    return (
                        f"gracz {nick}, miejsce: {players.index(player) + 1}, elo: {player['elo']}, "
                        f"mecze: {player['matches']}, wygrane: {player['wins']} ({player['win_ratio']}%), "
                        f"przegrane: {player['matches'] - player['wins']}, {form}"
                    )

                rival = _bilard_find(players, rival_wanted)
                if isinstance(rival, str):
                    return rival
                duels: list[dict[str, Any]] = []
                while True:
                    query = urllib.parse.urlencode(
                        {"player": nick, "rival": rival["nick"], "limit": 200, "offset": len(duels)}
                    )
                    page = await get(f"matches?{query}")
                    duels += page["matches"]
                    if not page["matches"] or len(duels) >= page["total"]:
                        break
                if not duels:
                    return f"{nick} i {rival['nick']} jeszcze ze soba nie grali"
                wins = sum(_bilard_won(match, nick) for match in duels)
                return (
                    f"pojedynek {nick} vs {rival['nick']}: {wins}:{len(duels) - wins}, ostatnie: "
                    + " | ".join(map(_bilard_match, duels[:limit]))
                )
        except (OSError, ValueError):
            log.warning("bilard: api nie odpowiada", exc_info=True)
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
