"""Raport z dziennika glosowego: jeden plik html, ktory dziala bez internetu."""

from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timedelta, tzinfo
from html import escape

from .voicelog import Stats, duration

_WEEKDAYS = ("pon", "wt", "śr", "czw", "pt", "sob", "nd")
_TOP = 15
# przy dluzszym okresie slupek to tydzien albo miesiac, inaczej bylyby cienkie jak wlos
_MAX_DAYS, _MAX_WEEKS = 62, 60

_STYLE = """
:root{color-scheme:light;--page:#f9f9f9;--card:#fff;--ink:#191919;--muted:#666;--line:#e7e7e7;--bar:#257de0;
--h0:#efefef;--h1:#cce3fd;--h2:#9dc8f7;--h3:#519ced;--h4:#2370cd;--h5:#0e3d7e}
@media(prefers-color-scheme:dark){:root{color-scheme:dark;--page:#0b0b0b;--card:#191919;--ink:#efefef;--muted:#9c9c9c;
--line:#303030;--bar:#338ced;--h0:#262626;--h1:#0e3d7e;--h2:#1757ac;--h3:#257de0;--h4:#6aabf1;--h5:#cce3fd}}
*{box-sizing:border-box}
body{margin:0;background:var(--page);color:var(--ink);font:15px/1.45 system-ui,sans-serif}
main{max-width:1000px;margin:auto;padding:24px 16px 48px}
h1{font-size:26px;margin:0}h2{font-size:16px;margin:0 0 12px}
p{margin:4px 0 20px;color:var(--muted)}
.tiles,.two{display:grid;gap:16px;margin-bottom:16px}
.tiles{grid-template-columns:repeat(auto-fit,minmax(205px,1fr))}
.two{grid-template-columns:repeat(auto-fit,minmax(min(100%,400px),1fr))}
section,.tile{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px;min-width:0}
section{margin-bottom:16px}.two section{margin:0}
.tile b{display:block;font-size:24px;font-weight:600;line-height:1.25}.tile span,.note{color:var(--muted);font-size:13px}
.row{display:grid;grid-template-columns:minmax(80px,40%) 1fr;gap:10px;align-items:center;padding:4px 0}
.row>span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.track{display:flex;align-items:center;gap:8px;padding-right:62px}
.track i{height:16px;min-width:2px;border-radius:0 4px 4px 0;background:var(--bar);flex:none}
.track em{font-style:normal;font-size:13px;white-space:nowrap}
.columns{display:flex;align-items:flex-end;gap:2px;height:160px;margin-top:10px;border-bottom:1px solid var(--line)}
.columns div{flex:1;height:100%;display:flex;align-items:flex-end;justify-content:center}
.columns i{width:100%;max-width:24px;border-radius:4px 4px 0 0;background:var(--bar)}
.ends{display:flex;justify-content:space-between;color:var(--muted);font-size:13px;padding-top:4px}
.scroll{overflow-x:auto}
.heat{border-collapse:separate;border-spacing:2px;width:100%;min-width:560px;table-layout:fixed}
.heat th{font-weight:400;font-size:12px;color:var(--muted);padding:0;text-align:center}
.heat tr>th:first-child{width:36px;text-align:left}.heat td{height:22px;padding:0;border-radius:3px}
.key{display:flex;gap:4px;align-items:center;color:var(--muted);font-size:13px;margin-top:8px}
.key i{width:18px;height:12px;border-radius:3px}
[data-tip]:hover,[data-tip]:focus-visible{filter:brightness(1.12);outline:2px solid var(--ink);outline-offset:1px}
.people{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}
.people th,.people td{padding:7px 10px;border-bottom:1px solid var(--line);text-align:right;white-space:nowrap}
.people th{font-weight:400;color:var(--muted);font-size:13px}
.people th:nth-child(2),.people td:nth-child(2){text-align:left;max-width:220px;overflow:hidden;text-overflow:ellipsis}
#tip{position:fixed;pointer-events:none;background:var(--ink);color:var(--page);padding:5px 9px;border-radius:6px;font-size:13px;
display:none;max-width:260px;z-index:1}
"""

_SCRIPT = """
const tip=document.getElementById('tip');
function show(el,x,y){tip.textContent=el.dataset.tip;tip.style.display='block';
tip.style.left=Math.max(4,Math.min(x+12,innerWidth-tip.offsetWidth-8))+'px';tip.style.top=Math.max(4,y-tip.offsetHeight-10)+'px'}
addEventListener('pointermove',e=>{const el=e.target.closest('[data-tip]');if(el)show(el,e.clientX,e.clientY);else tip.style.display='none'});
addEventListener('focusin',e=>{const el=e.target.closest('[data-tip]');if(el){const r=el.getBoundingClientRect();show(el,r.left,r.top)}});
addEventListener('focusout',()=>tip.style.display='none');
"""


def _hours(seconds: float) -> str:
    hours = seconds / 3600
    return (f"{hours:.1f}" if hours < 100 else f"{hours:.0f}").replace(".", ",") + " h"


def _tip(text: str) -> str:
    return f'tabindex="0" data-tip="{escape(text)}" aria-label="{escape(text)}"'


def _bars(title: str, rows: list[tuple[str, float]], note: str = "") -> str:
    top = max((seconds for _, seconds in rows), default=0)
    lines = "".join(
        f'<div class="row"><span title="{escape(name)}">{escape(name)}</span><div class="track" {_tip(f"{name}: {duration(seconds)}")}>'
        f'<i style="width:{seconds / top:.1%}"></i><em>{_hours(seconds)}</em></div></div>'
        for name, seconds in rows
    )
    return (
        f"<section><h2>{escape(title)}</h2>{lines or '<span class=note>jeszcze nic</span>'}"
        + (f'<div class="note">{escape(note)}</div>' if note else "") + "</section>"
    )


def _columns(days: Counter[date], since: date, until: date) -> str:
    """Godziny wszystkich osob razem; dni bez nikogo tez widac."""
    span = (until - since).days + 1
    unit = "dzień" if span <= _MAX_DAYS else "tydzień" if span <= _MAX_WEEKS * 7 else "miesiąc"

    def bucket(day: date) -> date:
        if unit == "dzień":
            return day
        return day - timedelta(days=day.weekday()) if unit == "tydzień" else day.replace(day=1)

    sums: dict[date, float] = {}
    for offset in range(span):
        day = since + timedelta(days=offset)
        sums[bucket(day)] = sums.get(bucket(day), 0) + days[day]
    top = max(sums.values(), default=0) or 1

    def label(start: date) -> str:
        return {"dzień": f"{start:%d.%m.%Y}", "tydzień": f"tydzień od {start:%d.%m.%Y}", "miesiąc": f"{start:%m.%Y}"}[unit]

    after = {"dzień": "dniu", "tydzień": "tygodniu", "miesiąc": "miesiącu"}[unit]
    columns = "".join(
        f'<div {_tip(f"{label(start)}: {duration(seconds) if seconds else 0}")}><i style="height:{seconds / top:.1%}"></i></div>'
        for start, seconds in sums.items()
    )
    return (
        f"<section><h2>Godziny na głosowym, {unit} po {after}</h2>"
        f'<div class="note">najwyższy słupek: {_hours(max(sums.values(), default=0))}, wszystkie osoby razem</div>'
        f'<div class="columns">{columns}</div><div class="ends"><span>{since:%d.%m.%Y}</span><span>{until:%d.%m.%Y}</span></div></section>'
    )


def _heat(week: Counter[tuple[int, int]]) -> str:
    top = max(week.values(), default=0) or 1
    head = "".join(f"<th>{hour}</th>" for hour in range(24))
    rows = ""
    for day, name in enumerate(_WEEKDAYS):
        cells = ""
        for hour in range(24):
            seconds = week[day, hour]
            level = min(5, 1 + int(seconds / top * 5)) if seconds else 0
            tip = f"{name} {hour}:00-{(hour + 1) % 24}:00: {duration(seconds) if seconds else 'nikogo'}"
            cells += f'<td style="background:var(--h{level})" {_tip(tip)}></td>'
        rows += f"<tr><th>{name}</th>{cells}</tr>"
    key = "".join(f'<i style="background:var(--h{level})"></i>' for level in range(6))
    return (
        f'<section><h2>Kiedy siedzicie</h2><div class="scroll"><table class="heat"><tr><th></th>{head}</tr>{rows}</table></div>'
        f'<div class="key">nikogo {key} najwięcej</div></section>'
    )


def render(title: str, stats: Stats, since: float, until: float, tz: tzinfo) -> bytes:
    """stats musza miec co najmniej jedna osobe."""
    def when(at: float) -> str:
        return f"{datetime.fromtimestamp(at, tz):%d.%m.%Y %H:%M}"

    def tile(label: str, value: str, about: str) -> str:
        return f'<div class="tile"><span>{escape(label)}</span><b>{escape(value)}</b><span>{escape(about)}</span></div>'

    names = stats.names
    first, last = (datetime.fromtimestamp(at, tz).date() for at in (since, until))
    tiles = [tile("Razem na głosowym", _hours(stats.people.total()), f"osoby: {len(stats.people)}, czas wszystkich zsumowany")]
    sitting, longest, biggest = stats.longest_sitting, stats.longest_gathering, stats.biggest_gathering
    if sitting is not None:
        tiles.append(tile("Najdłużej bez przerwy", duration(sitting.seconds), f"{names[sitting.user_id]}, {when(sitting.start)}"))
    if longest is not None and biggest is not None:
        tiles.append(tile("Najdłuższa posiadówka 3+ osób", duration(longest.seconds), when(longest.start)))
        tiles.append(tile("Najwięcej osób naraz", str(biggest.peak), when(biggest.start)))

    sittings: dict[int, list[float]] = {}
    for one in stats.sittings:
        sittings.setdefault(one.user_id, []).append(one.seconds)
    table = "".join(
        f"<tr><td>{place}</td><td>{escape(names[user_id])}</td><td>{duration(seconds)}</td><td>{len(sittings[user_id])}</td>"
        f"<td>{duration(max(sittings[user_id]))}</td><td>{stats.alone[user_id] / seconds:.0%}</td></tr>"
        for place, (user_id, seconds) in enumerate(stats.people.most_common(), 1)
    )
    people = [(names[user_id], seconds) for user_id, seconds in stats.people.most_common(_TOP)]
    pairs = [(f"{names[a]} + {names[b]}", seconds) for (a, b), seconds in stats.pairs.most_common(_TOP)]
    channels = [(stats.channel_names[channel_id], seconds) for channel_id, seconds in stats.channels.most_common(_TOP)]
    page = (
        f'<!doctype html><html lang="pl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>Głosowy: {escape(title)}</title><style>{_STYLE}</style></head><body><main>"
        f"<h1>Głosowy: {escape(title)}</h1><p>od {when(since)} do {when(until)}, bez kanału AFK</p>"
        f'<div class="tiles">{"".join(tiles)}</div>'
        f'<div class="two">{_bars("Kto ile siedzi", people)}{_bars("Kto z kim", pairs, "czas razem na jednym kanale")}</div>'
        f"{_columns(stats.days, first, last)}{_heat(stats.week)}{_bars('Kanały', channels, 'czas wszystkich osób zsumowany')}"
        '<section><h2>Wszyscy</h2><div class="scroll"><table class="people"><tr><th>#</th><th>osoba</th><th>razem</th>'
        f"<th>posiedzenia</th><th>najdłuższe</th><th>samotnie</th></tr>{table}</table></div></section>"
        f'</main><div id="tip"></div><script>{_SCRIPT}</script></body></html>'
    )
    return page.encode()
