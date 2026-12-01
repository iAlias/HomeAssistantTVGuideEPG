"""Reads Italian TV schedules from sorrisi.com."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import logging
from urllib.parse import urljoin
from typing import List, Optional, Tuple

import aiohttp
from bs4 import BeautifulSoup

from .base import Schedule, ScheduleSource

_LOGGER = logging.getLogger(__name__)

URL_NOW = "https://www.sorrisi.com/guidatv/ora-in-tv/"
URL_PRIME = "https://www.sorrisi.com/guidatv/stasera-in-tv/"

# Italian LCN order. These spellings are also the display names: sorrisi.com
# writes "La 7", "TV 8" and "Nove", but the channels brand themselves La7 and
# TV8, so parsed names are canonicalised to the spellings below.
CHANNEL_ORDER = [
    "Rai 1",
    "Rai 2",
    "Rai 3",
    "Rete 4",
    "Canale 5",
    "Italia 1",
    "La7",
    "TV8",
    "Nove",
    "Canale 20",
    "Rai 4",
    "Iris",
]

SKIP_CHANNELS = set()


def _normalize(channel: str) -> str:
    """Key used to match a channel name regardless of spacing or case.

    sorrisi.com is not consistent about this: the same channels appear as
    "La 7", "Nove" and "TV 8" on the page while being commonly written La7,
    NOVE and TV8. Comparing raw names left those three unmatched, so they fell
    out of the LCN ordering and got sorted alphabetically at the end.
    """
    return channel.upper().replace(" ", "")


CHANNEL_ORDER_KEYS = [_normalize(name) for name in CHANNEL_ORDER]
CANONICAL_NAMES = {_normalize(name): name for name in CHANNEL_ORDER}


def _canonical(channel: str) -> str:
    """Return the branded spelling for a known channel, else the site's own."""
    return CANONICAL_NAMES.get(_normalize(channel), channel)


async def _fetch_page(session: aiohttp.ClientSession, url: str) -> str:
    try:
        async with asyncio.timeout(15):
            resp = await session.get(url)
            if resp.status != 200:
                _LOGGER.warning("Sorrisi: %s status %s", url, resp.status)
                return ""
            return await resp.text()
    except Exception as err:  # noqa: BLE001
        _LOGGER.error("Error fetching %s: %s", url, err)
        return ""


def _extract_start_time(article) -> Optional[str]:
    time_el = article.find("time", class_="gtv-program-time")
    return time_el.get_text(strip=True) if time_el else None


def _extract_end_time(article) -> Optional[str]:
    time_el = article.find("time", class_="gtv-program-time")
    end_ts = time_el.get("data-end-ts") if time_el else None
    if not end_ts:
        return None
    try:
        return datetime.fromtimestamp(int(end_ts)).strftime("%H:%M")
    except (TypeError, ValueError, OSError):
        return None


def _extract_genre(article) -> Optional[str]:
    label = article.find("div", class_="gtv-program-label")
    return label.get_text(strip=True) if label else None


def _extract_image(article) -> Optional[str]:
    """Read standard and lazy-loaded image attributes from Sorrisi markup."""
    img = article.select_one("figure.gtv-program-image img")
    if not img:
        return None
    src = (
        img.get("data-src")
        or img.get("data-lazy-src")
        or img.get("data-original")
        or img.get("src")
    )
    if not src or src.startswith("data:"):
        srcset = img.get("data-srcset") or img.get("srcset")
        if srcset:
            src = srcset.split(",")[-1].strip().split(" ")[0]
    if not src:
        return None
    absolute = urljoin("https://www.sorrisi.com/", src.strip())
    return absolute if absolute.startswith(("https://", "http://")) else None


def _extract_abstract(article) -> Optional[str]:
    abstract = article.find("p", class_="gtv-program-abstract")
    return abstract.get_text(strip=True) if abstract else None


def _parse_programs(html: str) -> Schedule:
    """Return a mapping {channel: program_info} from the provided HTML.

    ``program_info`` always has a ``titolo`` key; the other fields are ``None``
    when sorrisi.com does not publish them for that program.
    """
    soup = BeautifulSoup(html, "html.parser")
    mapping: Schedule = {}

    for header in soup.select("div.gtv-channel-header"):
        logo = header.find("a", class_="gtv-logo")
        channel = logo.get("data-channel-name") if logo else header.get_text(strip=True)

        article = header.find_next("article", class_="gtv-program-on-air") or \
            header.find_next("article", class_="gtv-program")
        title_el = article.find("h3", class_="gtv-program-title") if article else None
        if not (channel and title_el):
            continue

        if _normalize(channel) in SKIP_CHANNELS:
            continue

        mapping[_canonical(channel.strip())] = {
            "titolo": title_el.get_text(strip=True),
            "orario_inizio": _extract_start_time(article),
            "orario_fine": _extract_end_time(article),
            "genere": _extract_genre(article),
            "locandina": _extract_image(article),
            "descrizione": _extract_abstract(article),
        }

    def sort_key(item):
        try:
            idx = CHANNEL_ORDER_KEYS.index(_normalize(item[0]))
        except ValueError:
            idx = len(CHANNEL_ORDER_KEYS)
        return idx, item[0]

    return dict(sorted(mapping.items(), key=sort_key))


class SorrisiSource(ScheduleSource):
    """Reads Italian TV schedules from sorrisi.com."""

    def __init__(self, session: aiohttp.ClientSession) -> None:
        self._session = session

    @property
    def channels(self) -> List[str]:
        return list(CHANNEL_ORDER)

    @property
    def refresh_interval(self) -> timedelta:
        # sorrisi.com serves small, already-filtered "now"/"tonight" pages, so a
        # short interval is cheap here (unlike the multi-MB XMLTV feeds).
        return timedelta(minutes=10)

    async def get_schedules(self) -> Tuple[Schedule, Schedule]:
        html_now, html_prime = await asyncio.gather(
            _fetch_page(self._session, URL_NOW),
            _fetch_page(self._session, URL_PRIME),
        )
        # BeautifulSoup is slow enough to stall the event loop: parse in a thread.
        return await asyncio.to_thread(
            lambda: (_parse_programs(html_now), _parse_programs(html_prime))
        )
