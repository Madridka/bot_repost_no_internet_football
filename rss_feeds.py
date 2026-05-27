"""
RSS/WEB polling для новостей (в фоне).

Если у сайта нет стабильного RSS по рубрике, модуль поддерживает WEB-парсинг:
берём список ссылок со страницы и вытягиваем `og:title`/`og:description` из статьи.

Переменные окружения (опционально):
  RSS_POLL_SECONDS   — пауза между циклами (по умолчанию 180).
  RSS_SEEN_PATH      — файл с id уже обработанных записей (по умолчанию data/rss_seen.json).
  WEB_MAX_NEW        — лимит новых статей за цикл на источник (по умолчанию 6).
  RSS_DISABLE=1      — отключить полностью.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path
from typing import Awaitable, Callable
from urllib.parse import urljoin, urlparse, urlunparse
from urllib.request import Request, urlopen

import feedparser

# ---------------------------------------------------------------------------
# Источники (прошлые удалены, добавлены сайты из запроса)
# ---------------------------------------------------------------------------

WEB_SOURCES: list[tuple[str, str]] = [
    ('https://www.championat.com/news/football/1.html', 'WEB · Чемпионат (футбол)'),
    ('https://www.sports.ru/football/news/', 'WEB · Sports.ru (футбол)'),
    ('https://www.soccer.ru/', 'WEB · Soccer.ru'),
    ('https://ria.ru/football/', 'WEB · РИА (футбол)'),
    ('https://sportrbc.ru/football/', 'WEB · РБК Спорт (футбол)'),
    ('https://onefootball.com/en/home', 'WEB · OneFootball'),
]

RSS_SOURCES: list[tuple[str, str]] = [
    ('https://www.skysports.com/rss/12040', 'RSS · Sky Sports (football)'),
    ('https://feeds.bbci.co.uk/sport/football/rss.xml', 'RSS · BBC Sport (football)'),
    ('https://www.goal.com/en-us/feeds/news?fmt=rss', 'RSS · Goal.com'),
    ('https://www.mirror.co.uk/sport/football/?service=rss', 'RSS · Mirror (football)'),
    ('https://e00-marca.uecdn.es/rss/futbol.xml', 'RSS · Marca (futbol)'),
]

SEEN_JSON = Path(os.getenv('RSS_SEEN_PATH', 'data/rss_seen.json'))
DEFAULT_POLL_SEC = float(os.getenv('RSS_POLL_SECONDS', '180'))
SEEN_LIMIT = 12000
MAX_NEW_PER_SOURCE = int(os.getenv('WEB_MAX_NEW', '6'))


# ---------------------------------------------------------------------------
# Утилиты
# ---------------------------------------------------------------------------

def _strip_html(s: str) -> str:
    s = re.sub(r'<[^>]+>', ' ', s)
    s = re.sub(r'&nbsp;', ' ', s, flags=re.I)
    return re.sub(r'\s+', ' ', s).strip()


def load_seen() -> set[str]:
    if not SEEN_JSON.is_file():
        return set()
    try:
        data = json.loads(SEEN_JSON.read_text(encoding='utf-8'))
        if isinstance(data, list):
            return {_normalize_seen_id(item) for item in data[-SEEN_LIMIT:] if isinstance(item, str)}
    except (json.JSONDecodeError, OSError):
        pass
    return set()


def save_seen(ids: set[str]) -> None:
    SEEN_JSON.parent.mkdir(parents=True, exist_ok=True)
    lst = sorted(list(ids))[-SEEN_LIMIT:]
    SEEN_JSON.write_text(json.dumps(lst, ensure_ascii=False), encoding='utf-8')


def _normalize_seen_id(item_id: str) -> str:
    if item_id.startswith('web|'):
        return _web_entry_id(item_id[4:])
    return item_id


async def fetch_url(url: str, timeout_sec: float = 30) -> bytes:
    def fetch() -> bytes:
        req = Request(
            url,
            headers={
                'User-Agent': 'NewsPoller/1.0 (+telegram repost bot)',
                'Accept': 'text/html,application/rss+xml,application/xml;q=0.9,*/*;q=0.8',
            },
        )
        with urlopen(req, timeout=timeout_sec) as resp:
            return resp.read()

    return await asyncio.to_thread(fetch)


def _meta_content(html: str, prop: str) -> str | None:
    m = re.search(
        rf'<meta[^>]+property=[\"\']{re.escape(prop)}[\"\'][^>]+content=[\"\']([^\"\']+)[\"\']',
        html,
        flags=re.I,
    )
    if not m:
        return None
    return _strip_html(m.group(1))


def _extract_links_from_html(base_url: str, html: str) -> list[str]:
    hrefs = re.findall(r'href=[\"\']([^\"\']+)[\"\']', html, flags=re.I)
    abs_urls: list[str] = []
    for href in hrefs:
        if href.startswith('#') or href.startswith('javascript:'):
            continue
        abs_urls.append(urljoin(base_url, href))

    # фильтры по доменам/паттернам
    if 'championat.com/news/football' in base_url:
        pat = re.compile(r'^https?://www\.championat\.com/news/football/\d+\.html$', re.I)
        abs_urls = [u for u in abs_urls if pat.match(u)]
    elif 'sports.ru/football/news' in base_url:
        pat = re.compile(r'^https?://www\.sports\.ru/football/news/\d+\.html', re.I)
        abs_urls = [u for u in abs_urls if pat.match(u)]
    elif 'soccer.ru' in base_url:
        pat = re.compile(r'^https?://www\.soccer\.ru/news/\d+', re.I)
        abs_urls = [u for u in abs_urls if pat.match(u)]
    elif 'ria.ru/football' in base_url:
        pat = re.compile(r'^https?://ria\.ru/\d{8}/[^/]+-\d+\.html', re.I)
        abs_urls = [u for u in abs_urls if pat.match(u)]
    elif 'sportrbc.ru/football' in base_url:
        pat = re.compile(r'^https?://sportrbc\.ru/news/[^\"\'\s]+', re.I)
        abs_urls = [u for u in abs_urls if pat.match(u)]
    elif 'onefootball.com' in base_url:
        pat = re.compile(r'^https?://onefootball\.com/en/news/[^\"\'\s]+', re.I)
        abs_urls = [u for u in abs_urls if pat.match(u)]

    # unique preserve order
    seen_local = set()
    uniq: list[str] = []
    for u in abs_urls:
        if u in seen_local:
            continue
        seen_local.add(u)
        uniq.append(u)
    return uniq


def _canonical_web_url(url: str) -> str:
    parsed = urlparse(url)
    scheme = parsed.scheme.lower() or 'https'
    netloc = parsed.netloc.lower()
    path = re.sub(r'/+', '/', parsed.path).rstrip('/')

    if netloc in ('soccer.ru', 'www.soccer.ru'):
        netloc = 'www.soccer.ru'
        m = re.match(r'^/news/(\d+)', path, flags=re.I)
        if m:
            path = f'/news/{m.group(1)}'
            return urlunparse((scheme, netloc, path, '', '', ''))

    return urlunparse((scheme, netloc, path, '', '', ''))


def _web_entry_id(url: str) -> str:
    return f'web|{_canonical_web_url(url)}'


def _build_item_text(article_url: str, html: str) -> str:
    title = _meta_content(html, 'og:title') or ''
    desc = _meta_content(html, 'og:description') or ''
    if title and desc and desc != title:
        return f'{title}\n\n{desc}\n\nИсточник: {article_url}'.strip()
    if title:
        return f'{title}\n\nИсточник: {article_url}'.strip()
    m = re.search(r'<title[^>]*>(.*?)</title>', html, flags=re.I | re.S)
    if m:
        t = _strip_html(m.group(1))
        if t:
            return f'{t}\n\nИсточник: {article_url}'.strip()
    return f'Источник: {article_url}'


def _rss_entry_id(feed_url: str, entry) -> str:
    gid = getattr(entry, 'id', None) or getattr(entry, 'guid', None) or getattr(
        entry, 'link', None
    )
    if gid:
        return f'{feed_url}|{gid}'
    title = getattr(entry, 'title', '') or ''
    return f'{feed_url}|{title}'


def _rss_entry_text(entry) -> str:
    title = (getattr(entry, 'title', None) or '').strip()
    summary = getattr(entry, 'summary', None) or getattr(entry, 'description', None) or ''
    if hasattr(entry, 'summary_detail') and entry.summary_detail:
        summary = entry.summary_detail.get('value') or summary
    summary = _strip_html((summary or '').strip())
    if title and summary and summary != title:
        return f'{title}\n\n{summary}'.strip()
    return title or summary


# ---------------------------------------------------------------------------
# Worker
# ---------------------------------------------------------------------------

async def rss_worker(
    *,
    on_new_item: Callable[[str, str], Awaitable[bool]],
    log: Callable[[str], None],
    poll_interval: float = DEFAULT_POLL_SEC,
) -> None:
    rss_off = (os.getenv('RSS_DISABLE') or '').lower() in ('1', 'true', 'yes', 'on')
    if rss_off:
        log('RSS/WEB: отключено (RSS_DISABLE).')
        return

    if not RSS_SOURCES and not WEB_SOURCES:
        log('RSS/WEB: источники пустые — нечего опрашивать.')
        return

    seen = load_seen()
    seeded = bool(seen)

    log(
        f'RSS/WEB: старт (rss={len(RSS_SOURCES)}, web={len(WEB_SOURCES)}, '
        f'каждые {poll_interval:.0f}s, база={len(seen)})'
    )

    try:
        while True:
            if not seeded:
                # seed RSS
                for feed_url, _label in RSS_SOURCES:
                    try:
                        raw = await fetch_url(feed_url)
                        parsed = feedparser.parse(raw)
                        for entry in getattr(parsed, 'entries', []) or []:
                            seen.add(_rss_entry_id(feed_url, entry))
                    except Exception as exc:
                        log(f'RSS seed error {feed_url[:60]}...: {exc}')

                # seed WEB
                for page_url, _label in WEB_SOURCES:
                    try:
                        raw = await fetch_url(page_url)
                        html = raw.decode('utf-8', errors='ignore')
                        for link in _extract_links_from_html(page_url, html):
                            seen.add(_web_entry_id(link))
                    except Exception as exc:
                        log(f'WEB seed error {page_url[:60]}...: {exc}')

                save_seen(seen)
                seeded = True
                log('RSS/WEB: снимок сохранён (старые новости не отправляются).')
                await asyncio.sleep(poll_interval)
                continue

            pause_cycle = False

            # RSS
            for feed_url, source_label in RSS_SOURCES:
                if pause_cycle:
                    break
                try:
                    raw = await fetch_url(feed_url)
                    parsed = feedparser.parse(raw)
                    for entry in getattr(parsed, 'entries', []) or []:
                        tid = _rss_entry_id(feed_url, entry)
                        if tid in seen:
                            continue
                        text = _rss_entry_text(entry)
                        if not text:
                            continue
                        processed = await on_new_item(text, source_label)
                        if not processed:
                            pause_cycle = True
                            log(f'RSS/WEB: обработка отложена, повторим позже: {source_label}')
                            break
                        seen.add(tid)
                        save_seen(seen)
                        log(f'RSS → прокладка: {source_label}')
                except Exception as exc:
                    log(f'RSS error {feed_url[:60]}...: {exc}')

            # WEB
            for page_url, source_label in WEB_SOURCES:
                if pause_cycle:
                    break
                try:
                    raw = await fetch_url(page_url)
                    html = raw.decode('utf-8', errors='ignore')
                    links = _extract_links_from_html(page_url, html)

                    new_links: list[str] = []
                    for link in links:
                        tid = _web_entry_id(link)
                        if tid in seen:
                            continue
                        new_links.append(link)
                        seen.add(tid)
                        if len(new_links) >= MAX_NEW_PER_SOURCE:
                            break

                    for link in new_links:
                        tid = _web_entry_id(link)
                        try:
                            article_raw = await fetch_url(link)
                            article_html = article_raw.decode('utf-8', errors='ignore')
                            text = _build_item_text(link, article_html)
                            processed = await on_new_item(text, source_label)
                            if not processed:
                                seen.discard(tid)
                                pause_cycle = True
                                log(f'RSS/WEB: обработка отложена, повторим позже: {source_label}')
                                break
                            save_seen(seen)
                            log(f'WEB → прокладка: {source_label}')
                        except Exception as exc:
                            seen.discard(tid)
                            log(f'WEB item error {link[:60]}...: {exc}')
                            if pause_cycle:
                                break
                except Exception as exc:
                    log(f'WEB page error {page_url[:60]}...: {exc}')

            await asyncio.sleep(poll_interval)
    except asyncio.CancelledError:
        log('RSS/WEB: polling остановлен.')
        raise
