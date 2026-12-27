"""Bylo!: rozpoznaje ten sam link wrzucony drugi raz i liczy okres rozpadu powtorek.

Powtorka to link, ktory wczesniej wrzucil ktos inny; wlasnego linku nikt nie powtarza.
Okres rozpadu: po jakim czasie wraca polowa linkow, ktore w ogole wracaja. Kazdy link liczy sie raz, od pierwszego
wrzucenia do pierwszej powtorki, i kazdy ma na powrot tyle samo dni, bo swieze nie mialy jeszcze kiedy wrocic.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from statistics import median
from typing import Iterable
from urllib.parse import parse_qsl, urlencode, urlsplit

from .archive import ArchivedMessage

WINDOW_DAYS = 90
MIN_RETURNS = 20
_DAY = 86400

_LINK_RE = re.compile(r"https?://[^\s<>|]+", re.IGNORECASE)
# gify zamiast reakcji, sam discord, spotkania i wyszukiwarki: to sie powtarza, ale nic nie znaczy
_BORING_HOSTS = (
    "tenor.com", "giphy.com", "klipy.com", "discord.com", "discord.gg", "discordapp.com", "discordapp.net",
    "meet.google.com", "zoom.us", "teams.microsoft.com", "duckduckgo.com",
)
_SEARCH_RE = re.compile(r"(?:google\.[a-z.]+|bing\.com)/(?:search|url)$")
_TRACKING_RE = re.compile(r"utm_\w+|fbclid|gclid|igsh|igshid|si|feature|ref_src|ref_url|mibextid", re.IGNORECASE)
_SUBDOMAIN_RE = re.compile(r"^(?:www|m|mobile|old|music)\.")
# te same strony pod innym adresem, zwykle po to, zeby discord pokazal podglad
_SAME_HOST = {
    "twitter.com": "x.com", "fxtwitter.com": "x.com", "vxtwitter.com": "x.com", "fixupx.com": "x.com",
    "fixvx.com": "x.com", "ddinstagram.com": "instagram.com", "kkinstagram.com": "instagram.com",
    "vxtiktok.com": "tiktok.com", "vxreddit.com": "reddit.com", "rxddit.com": "reddit.com",
}
# strona -> po czym poznac wpis; reszta adresu (nick, tytul, numer zdjecia) nie ma znaczenia
_POSTS = {
    "youtube.com": (re.compile(r"/(?:shorts|live|embed|v)/([\w-]+)"), "watch?v="),
    "x.com": (re.compile(r"/status/(\d+)"), "i/status/"),
    "instagram.com": (re.compile(r"/(?:p|reels?|tv)/([\w-]+)"), "p/"),
    "tiktok.com": (re.compile(r"/(?:video|photo)/(\d+)"), "video/"),
    "reddit.com": (re.compile(r"/comments/(\w+)/?(?:[^/]*/?)$"), "comments/"),
}


def normalize(url: str) -> str:
    """Wspolna postac adresow prowadzacych w to samo miejsce; pusty tekst, gdy linku nie warto pilnowac."""
    try:
        parts = urlsplit(url)
        host = _SUBDOMAIN_RE.sub("", (parts.hostname or "").lower())
    except ValueError:
        return ""
    host, path = _SAME_HOST.get(host, host), parts.path.rstrip("/")
    query = parse_qsl(parts.query, keep_blank_values=True)
    if host == "youtu.be":
        host, path = "youtube.com", f"/v{path}" if path else ""
    if host == "youtube.com" and path == "/watch":
        path = f"/v/{dict(query).get('v', '')}"
    if host in _POSTS:
        pattern, prefix = _POSTS[host]
        if match := pattern.search(path):
            return f"{host}/{prefix}{match[1]}"
    if "." not in host or any(host == boring or host.endswith(f".{boring}") for boring in _BORING_HOSTS):
        return ""
    if _SEARCH_RE.fullmatch(host + path) or path.lower().endswith(".gif"):
        return ""
    query = sorted((name, value) for name, value in query if not _TRACKING_RE.fullmatch(name))
    # na niektorych stronach podstrona siedzi dopiero za #
    fragment = f"#{parts.fragment}" if parts.fragment.startswith(("/", "!")) else ""
    if not (path or query or fragment):
        return ""
    return host + path + (f"?{urlencode(query)}" if query else "") + fragment


def links(text: str) -> list[str]:
    """Linki z wiadomosci w postaci do porownywania, bez powtorzen."""
    found = []
    for url in _LINK_RE.findall(text):
        url = url.rstrip(".,!?;:\"'*_`]")
        # nawias zamykajacy nalezy do adresu tylko wtedy, gdy jest tez otwierajacy, jak w wikipedii
        while url.endswith(")") and url.count(")") > url.count("("):
            url = url[:-1].rstrip(".,!?;:\"'*_`]")
        found.append(normalize(url))
    return [key for key in dict.fromkeys(found) if key]


@dataclass(slots=True)
class Link:
    key: str
    first: ArchivedMessage
    repeats: list[ArchivedMessage] = field(default_factory=list)


@dataclass(slots=True, frozen=True)
class Decay:
    # ile linkow wrocilo w okienku i ile w ogole bylo na tyle starych, zeby liczyc
    returned: int
    links: int
    half_seconds: float
    # jaka czesc wrocila po dwoch okresach; None, gdy okres jest za dlugi na takie porownanie
    after_two: float | None


def trace(messages: Iterable[ArchivedMessage]) -> dict[str, Link]:
    """Kazdy link z pierwszym wrzuceniem i powtorkami; wiadomosci od najstarszej."""
    found: dict[str, Link] = {}
    for message in messages:
        for key in links(message.content):
            link = found.get(key)
            if link is None:
                found[key] = Link(key, message)
            elif message.author_id != link.first.author_id:
                link.repeats.append(message)
    return found


def ranking(found: dict[str, Link], limit: int = 10) -> list[Link]:
    repeated = [link for link in found.values() if link.repeats]
    return sorted(repeated, key=lambda link: (-len(link.repeats), -link.repeats[-1].at))[:limit]


def decay(found: dict[str, Link], now: float) -> Decay:
    window = WINDOW_DAYS * _DAY
    old = [link for link in found.values() if link.first.at <= now - window]
    waits = [link.repeats[0].at - link.first.at for link in old if link.repeats]
    waits = [wait for wait in waits if wait <= window]
    if not waits:
        return Decay(0, len(old), 0.0, None)
    half = median(waits)
    # przy dluzszym okresie okienko ucina ogon i 75% przestaje byc dobra miara
    after_two = sum(wait <= 2 * half for wait in waits) / len(waits) if 4 * half <= window else None
    return Decay(len(waits), len(old), half, after_two)
