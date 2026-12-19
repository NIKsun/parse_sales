import math
import os
import random
import re
import threading
import time
from contextlib import ExitStack
from datetime import datetime
from urllib.parse import unquote, urlencode, urlsplit

from bs4 import BeautifulSoup
from django.db import close_old_connections
from playwright.sync_api import sync_playwright

import main.parsers.settings as settings
from main.models import ParserIce, ParserIceDelete

# Backoff delays (seconds) when HosterGuard WAF returns 403/429 or banned.php
BLOCK_RETRY_DELAYS = (120, 300)
DEFAULT_TARGET_DURATION_MIN = 60.0
DEFAULT_MIN_DELAY_SEC = 20.0
ADAPTIVE_MIN_DELAY_SEC = 5.0
DEFAULT_MAX_DELAY_SEC = 110.0
FAST_MODE_DELAY_RANGE = (2.0, 5.0)
DEFAULT_REQUEST_OVERHEAD_SEC = 3.8
FAST_REQUEST_OVERHEAD_SEC = 1.8
DEFAULT_SEARCH_MODE = 'local'
DEFAULT_MAX_LOCAL_PAGES = 15
VALID_SEARCH_MODES = ('local', 'server')

# Русские окончания для локального сопоставления ключевых слов по словоформам
RU_INFLECTION_ENDINGS = tuple(
    sorted(
        {
            'иями', 'ями', 'ами', 'ого', 'его', 'ому', 'ему', 'ыми', 'ими',
            'ать', 'ять', 'ить', 'ия', 'ие', 'ий', 'ию', 'ией', 'иях', 'ии', 'иям',
            'ая', 'яя', 'ое', 'ее', 'ые', 'ых', 'их', 'ой', 'ый', 'ую', 'юю',
            'ов', 'ев', 'ей', 'ам', 'ям', 'ах', 'ях', 'ом', 'ем', 'им', 'ым',
            'а', 'я', 'у', 'ю', 'ы', 'и', 'е', 'о', 'ь',
        },
        key=len,
        reverse=True,
    )
)
RU_RELATIONAL_ADJ_ENDINGS = {
    'ного', 'ное', 'ная', 'ной', 'ные', 'ных', 'ном', 'ным', 'ными', 'ную', 'ный',
}
RU_NON_DECLINING = {'пэвм', 'минипк', 'арм'}
RU_COMPOUND_PREFIXES = (
    'видео', 'аудио', 'мини', 'микро', 'мега', 'супер',
    'моно', 'мульти', 'порт', 'интерактив', 'сенсор',
)

# Module-level attributes kept for backwards compatibility
list_of_url_ice = []
list_result = []
url_list = []
last_run_warning = None
keywords = settings.Settings().get_keywords()


def _get_repo_root() -> str:
    return os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..'))


def _load_env_file(env_path: str | None = None) -> dict[str, str]:
    """Загружает переменные из .env без перезаписи существующих переменных окружения."""
    path = env_path or os.path.join(_get_repo_root(), '.env')
    loaded: dict[str, str] = {}
    if not os.path.isfile(path):
        return loaded

    try:
        with open(path, 'r', encoding='utf-8') as f:
            for raw_line in f:
                line = raw_line.strip()
                if not line or line.startswith('#') or '=' not in line:
                    continue
                key, value = line.split('=', 1)
                key = key.strip()
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
                    value = value[1:-1]
                if key:
                    loaded[key] = value
                    os.environ.setdefault(key, value)
    except OSError as e:
        print(f'[IceTrade] Не удалось прочитать .env: {e}')
    return loaded


def _get_ice_config() -> dict:
    """Возвращает актуальную конфигурацию IceTrade из .env и переменных окружения."""
    _load_env_file()

    proxy_raw = os.environ.get('ICETRADE_PROXY', '').strip()

    target_raw = os.environ.get(
        'ICETRADE_TARGET_DURATION_MIN',
        str(DEFAULT_TARGET_DURATION_MIN),
    ).strip()
    try:
        target_duration_min = max(0.0, float(target_raw))
    except ValueError:
        target_duration_min = DEFAULT_TARGET_DURATION_MIN

    min_env_val = os.environ.get('ICETRADE_MIN_DELAY_SEC', '').strip()
    explicit_min_delay = bool(min_env_val)
    min_raw = min_env_val or str(DEFAULT_MIN_DELAY_SEC)
    max_raw = os.environ.get('ICETRADE_MAX_DELAY_SEC', str(DEFAULT_MAX_DELAY_SEC)).strip()
    try:
        min_delay_sec = max(1.0, float(min_raw))
    except ValueError:
        min_delay_sec = DEFAULT_MIN_DELAY_SEC
        explicit_min_delay = False
    try:
        max_delay_sec = max(min_delay_sec, float(max_raw))
    except ValueError:
        max_delay_sec = max(min_delay_sec, DEFAULT_MAX_DELAY_SEC)

    adaptive_floor_sec = min_delay_sec if explicit_min_delay else min(min_delay_sec, ADAPTIVE_MIN_DELAY_SEC)

    headless_raw = os.environ.get('ICETRADE_HEADLESS', 'true').strip().lower()
    headless = headless_raw not in ('0', 'false', 'no', 'off')

    search_mode_raw = os.environ.get('ICETRADE_SEARCH_MODE', DEFAULT_SEARCH_MODE).strip().lower()
    search_mode = search_mode_raw if search_mode_raw in VALID_SEARCH_MODES else DEFAULT_SEARCH_MODE

    max_pages_raw = os.environ.get('ICETRADE_MAX_LOCAL_PAGES', str(DEFAULT_MAX_LOCAL_PAGES)).strip()
    try:
        max_local_pages = max(1, min(50, int(max_pages_raw)))
    except ValueError:
        max_local_pages = DEFAULT_MAX_LOCAL_PAGES

    return {
        'proxy_url': proxy_raw,
        'target_duration_min': target_duration_min,
        'min_delay_sec': min_delay_sec,
        'adaptive_floor_sec': adaptive_floor_sec,
        'max_delay_sec': max_delay_sec,
        'headless': headless,
        'search_mode': search_mode,
        'max_local_pages': max_local_pages,
    }


def _parse_proxy_config(proxy_url: str | None) -> dict | None:
    """Преобразует URL прокси в словарь формата Playwright proxy."""
    if not proxy_url or not proxy_url.strip():
        return None

    raw = proxy_url.strip()
    if '://' not in raw:
        raw = 'http://' + raw

    parsed = urlsplit(raw)
    scheme = parsed.scheme.lower()
    host = parsed.hostname
    if not host:
        raise ValueError('Некорректный формат ICETRADE_PROXY (отсутствует хост).')

    port = parsed.port
    server = f'{scheme}://{host}' + (f':{port}' if port else '')
    proxy_cfg: dict[str, str] = {'server': server}
    if parsed.username:
        proxy_cfg['username'] = unquote(parsed.username)
    if parsed.password:
        proxy_cfg['password'] = unquote(parsed.password)

    if scheme.startswith('socks') and ('username' in proxy_cfg or 'password' in proxy_cfg):
        print(
            '[IceTrade] Внимание: Chromium не поддерживает авторизацию в SOCKS-прокси. '
            'Используйте HTTP/HTTPS прокси.'
        )

    return proxy_cfg


def _is_blocked_response(status: int, url: str, html: str) -> bool:
    """Определяет, заблокировал ли HosterGuard/WAF запрос (403, 429, banned.php, challenge)."""
    if status in (403, 429, 503):
        return True
    if 'banned.php' in url:
        return True

    html_lower = html.lower()
    has_normal_page = any(
        marker in html_lower
        for marker in ('auctions-list', 'af-title', 'af-customer_data', 'icetrade.by-главная')
    )

    if not has_normal_page:
        if len(html) < 5000 and any(
            marker in html_lower
            for marker in ('forbidden', 'transaction id:', 'hosterguard', 'доступ ограничен', 'превышен лимит')
        ):
            return True
        if any(
            marker in html_lower
            for marker in ('проверка безопасности', 'class="g-recaptcha"', 'id="hosterguard')
        ):
            return True

    return False


def _extract_customer_info(soup: BeautifulSoup) -> tuple[str, str]:
    """Извлекает наименование организации и УНП из строки af-customer_data."""
    name_company = 'Не найдено'
    payer_number = 'Не найдено'

    customer_tr = soup.select_one('tr.af.af-customer_data') or soup.find('tr', class_='af-customer_data')
    if not customer_tr:
        return name_company, payer_number

    td = customer_tr.find('td', class_='afv')
    if not td:
        tds = customer_tr.find_all('td')
        if len(tds) > 1:
            td = tds[1]
    if not td:
        return name_company, payer_number

    raw_text = td.get_text(separator='\n', strip=True)
    info_lines = [line.strip() for line in raw_text.split('\n') if line.strip()]
    if not info_lines:
        return name_company, payer_number

    name_company = ' '.join(info_lines[0].split())

    for line in info_lines[1:]:
        unp_match = re.search(r'(?:УНП\s*[:№]?\s*)?(\d{9})\b', line, re.IGNORECASE)
        if unp_match:
            payer_number = unp_match.group(1)
            break

    if payer_number == 'Не найдено' and len(info_lines) > 2:
        payer_number = ' '.join(info_lines[2].split())

    return name_company, payer_number


def _extract_row_value(tr) -> str:
    """Возвращает нормализованный текст ячейки значения (td.afv или второй td) в строке карточки."""
    val_td = tr.find('td', class_='afv')
    if not val_td:
        tds = tr.find_all('td')
        if len(tds) > 1:
            val_td = tds[1]
    if not val_td:
        return ''
    return ' '.join(val_td.get_text(' ', strip=True).split())


def _parse_detail_html(html: str, link: str, keyword: str) -> dict | None:
    """Парсит HTML карточки закупки IceTrade."""
    soup = BeautifulSoup(html, 'html.parser')

    if soup.find(class_='site-error') is not None:
        return None

    name_company, payer_number = _extract_customer_info(soup)

    price = 'Не найдена'
    price_tr = soup.select_one('tr.af.af-currency') or soup.find('tr', class_='af-currency')
    if price_tr:
        val = _extract_row_value(price_tr)
        if val:
            price = val

    date_purchase = 'Не найдена'
    date_tr = soup.select_one('tr.af.af-created') or soup.find('tr', class_='af-created')
    if date_tr:
        val = _extract_row_value(date_tr)
        if val:
            date_purchase = val

    main_name_purchase = 'Не найдено'
    title_tr = soup.select_one('tr.af.af-title') or soup.find('tr', class_='af-title')
    if title_tr:
        val = _extract_row_value(title_tr)
        if val:
            main_name_purchase = val

    return {
        'keyword': keyword,
        'url_purchase': link,
        'name_company': name_company,
        'payer_number': payer_number,
        'main_name_purchase': main_name_purchase,
        'price': price,
        'name_purchase': '-',
        'location': date_purchase,
        'forecast': 'Нету',
    }


def _build_local_listing_url(yesterday: str, today: str, page_num: int = 1, per_page: int = 100) -> str:
    params = {
        'search_text': '',
        'created_from': yesterday,
        'created_to': today,
        'sort': 'num:desc',
        'onPage': str(per_page),
    }
    if page_num > 1:
        params['p'] = str(page_num)
    return 'https://icetrade.by/search/auctions?' + urlencode(params)


def _build_server_search_url(keyword: str, yesterday: str, today: str, per_page: int = 100) -> str:
    return 'https://icetrade.by/search/auctions?' + urlencode({
        'search_text': keyword,
        'created_from': yesterday,
        'created_to': today,
        'sort': 'num:desc',
        'onPage': str(per_page),
    })


def _extract_total_count(soup: BeautifulSoup) -> int | None:
    """Извлекает общее число найденных закупок из блока .total (например, 'Всего: 843')."""
    total_el = soup.select_one('.total')
    if not total_el:
        return None
    m = re.search(r'(\d+)', total_el.get_text(' ', strip=True))
    return int(m.group(1)) if m else None


def _extract_listing_tenders(soup: BeautifulSoup) -> list[tuple[str, str]]:
    """Возвращает список (full_url, title) из таблицы результатов поиска icetrade.by."""
    table_link = soup.select_one('table.auctions.w100') or soup.find('table', class_='auctions')
    if not table_link:
        return []

    tenders: list[tuple[str, str]] = []
    seen_in_page: set[str] = set()
    for tr in table_link.select('tbody tr'):
        for a in tr.select('a[href]'):
            href = a['href']
            if '/tenders/' not in href:
                continue
            full_url = href if href.startswith('http') else 'https://icetrade.by' + href
            if full_url in seen_in_page:
                continue
            seen_in_page.add(full_url)
            title = ' '.join(a.get_text(' ', strip=True).split())
            tenders.append((full_url, title))
            break
    return tenders


def _tokenize_ru(text: str) -> list[str]:
    """Разбивает строку на токены в нижнем регистре с нормализацией ё->е."""
    return re.findall(r'[а-яa-z0-9]+', text.lower().replace('ё', 'е'))


def _stem_ru_token(token: str) -> tuple[str, bool]:
    """Возвращает (основа_слова, допускать_окончания) для простого русского стемминга."""
    if token in RU_NON_DECLINING or len(token) <= 3:
        return token, False

    for ending in RU_INFLECTION_ENDINGS:
        if token.endswith(ending):
            stem = token[: -len(ending)]
            min_stem_len = 4 if ending == 'ь' else 3
            if len(stem) >= min_stem_len:
                return stem, True
    return token, True


def _token_matches_stem(candidate: str, stem: str, allow_inflection: bool) -> bool:
    if candidate == stem:
        return True
    if not allow_inflection:
        return False

    if candidate.startswith(stem):
        rem = candidate[len(stem):]
        if rem == '' or rem in RU_INFLECTION_ENDINGS:
            return True
        if len(stem) >= 5 and rem in RU_RELATIONAL_ADJ_ENDINGS:
            return True

    # Составные слова вроде "видеомониторов" / "видеомонитор"
    for prefix in RU_COMPOUND_PREFIXES:
        if candidate.startswith(prefix):
            stripped = candidate[len(prefix):]
            if stripped.startswith(stem):
                rem = stripped[len(stem):]
                if rem == '' or rem in RU_INFLECTION_ENDINGS:
                    return True

    return False


def _match_keyword_in_text(title: str, keyword: str) -> bool:
    """Проверяет, подходит ли название закупки под ключевое слово с учётом русских словоформ."""
    kw_tokens = _tokenize_ru(keyword)
    if not kw_tokens:
        return False

    title_tokens = _tokenize_ru(title)
    if not title_tokens:
        return False

    # Добавляем склейки соседних коротких токенов (например "мини-пк" -> "минипк")
    candidates = list(title_tokens)
    for idx in range(len(title_tokens) - 1):
        if len(title_tokens[idx]) <= 5 and len(title_tokens[idx + 1]) <= 5:
            candidates.append(title_tokens[idx] + title_tokens[idx + 1])

    for kw_tok in kw_tokens:
        stem, allow_inf = _stem_ru_token(kw_tok)
        if not any(_token_matches_stem(cand, stem, allow_inf) for cand in candidates):
            return False
    return True


def _match_keywords_locally(title: str, active_keywords: list[str]) -> str | None:
    """Возвращает первое подходящее ключевое слово из списка или None."""
    for kw in active_keywords:
        if _match_keyword_in_text(title, kw):
            return kw
    return None


def _get_existing_urls() -> set[str]:
    """Возвращает URL, которые уже завершены или уже есть в активной таблице IceTrade."""
    existing = set()
    close_old_connections()
    try:
        existing.update(ParserIceDelete.objects.values_list('url', flat=True))
    except Exception as e:
        print(f'[IceTrade] Не удалось загрузить ParserIceDelete: {e}')
    try:
        existing.update(ParserIce.objects.values_list('url', flat=True))
    except Exception as e:
        print(f'[IceTrade] Не удалось загрузить ParserIce: {e}')
    return existing


def _launch_browser(playwright, headless: bool = True):
    """Запускает системный Chrome/Edge (или встроенный Chromium) с минимизацией признаков автоматизации."""
    launch_kwargs = {
        'headless': headless,
        'ignore_default_args': ['--enable-automation'],
        'args': [
            '--disable-blink-features=AutomationControlled',
            '--no-first-run',
            '--no-default-browser-check',
            '--disable-infobars',
            '--window-size=1366,768',
        ],
    }
    for channel in ('chrome', 'msedge', None):
        try:
            if channel:
                browser = playwright.chromium.launch(channel=channel, **launch_kwargs)
                return browser, channel
            browser = playwright.chromium.launch(**launch_kwargs)
            return browser, 'chromium'
        except Exception as e:
            print(f'[IceTrade] Не удалось запустить браузер ({channel or "chromium"}): {e}')

    raise RuntimeError('Не удалось запустить браузер Playwright (chrome / msedge / chromium).')


def _apply_headless_ua_cleanup(context, page) -> None:
    """Убирает маркер HeadlessChrome из User-Agent и Sec-CH-UA в headless-режиме."""
    try:
        raw_ua = page.evaluate('() => navigator.userAgent')
        if not isinstance(raw_ua, str) or 'HeadlessChrome/' not in raw_ua:
            return
        clean_ua = raw_ua.replace('HeadlessChrome/', 'Chrome/')
        version_match = re.search(r'Chrome/(\d+)\.', clean_ua)
        full_version_match = re.search(r'Chrome/([^\s]+)', clean_ua)
        major_v = version_match.group(1) if version_match else '130'
        full_v = full_version_match.group(1) if full_version_match else f'{major_v}.0.0.0'

        cdp = context.new_cdp_session(page)
        cdp.send('Network.setUserAgentOverride', {
            'userAgent': clean_ua,
            'platform': 'Win32',
            'userAgentMetadata': {
                'brands': [
                    {'brand': 'Chromium', 'version': major_v},
                    {'brand': 'Google Chrome', 'version': major_v},
                    {'brand': 'Not_A Brand', 'version': '24'},
                ],
                'fullVersionList': [
                    {'brand': 'Chromium', 'version': full_v},
                    {'brand': 'Google Chrome', 'version': full_v},
                    {'brand': 'Not_A Brand', 'version': '24.0.0.0'},
                ],
                'platform': 'Windows',
                'platformVersion': '10.0.0',
                'architecture': 'x86',
                'model': '',
                'mobile': False,
                'bitness': '64',
            },
        })
    except Exception as e:
        print(f'[IceTrade] Не удалось обновить User-Agent metadata: {e}')


def _safe_close(resource) -> None:
    if resource is None:
        return
    try:
        resource.close()
    except Exception:
        pass


def _simulate_human_activity(page) -> None:
    """Имитирует лёгкую естественную активность пользователя на странице."""
    try:
        x = random.randint(180, 900)
        y = random.randint(180, 560)
        page.mouse.move(x, y, steps=random.randint(4, 9))
        page.mouse.wheel(0, random.randint(60, 220))
        page.wait_for_timeout(random.randint(350, 900))
    except Exception:
        pass


def _estimate_local_cards(found_so_far: int, scanned_pages: int, total_pages: int) -> int:
    """Оценивает итоговое число карточек в локальном режиме с учётом уже проверенных страниц."""
    remaining_pages = max(0, total_pages - scanned_pages)
    if remaining_pages == 0:
        return found_so_far
    avg_per_page = (found_so_far + 2.0 * 2.0) / (scanned_pages + 2.0)
    return int(round(found_so_far + remaining_pages * avg_per_page))


def _compute_step_delay(
    deadline: float | None,
    remaining_steps: float,
    min_delay_sec: float,
    max_delay_sec: float,
    fast_mode: bool,
    avg_request_sec: float = DEFAULT_REQUEST_OVERHEAD_SEC,
    adaptive_floor_sec: float = ADAPTIVE_MIN_DELAY_SEC,
) -> float:
    """Вычисляет адаптивную случайную паузу перед следующим запросом с учётом времени загрузки страниц."""
    if fast_mode or deadline is None:
        return random.uniform(*FAST_MODE_DELAY_RANGE)

    remaining_budget = max(0.0, deadline - time.monotonic())
    steps = max(1.0, float(remaining_steps))
    effective_floor = min(min_delay_sec, max(ADAPTIVE_MIN_DELAY_SEC, adaptive_floor_sec))

    # Вычитаем оценочное время самих запросов, чтобы не перерасходовать бюджет на ранних шагах
    available_sleep_budget = remaining_budget - steps * max(1.0, avg_request_sec)
    if available_sleep_budget <= 0.0:
        target_avg = effective_floor
    else:
        target_avg = available_sleep_budget / steps
        if target_avg < min_delay_sec:
            target_avg = max(effective_floor, target_avg)
        else:
            target_avg = min(max_delay_sec, target_avg)

    jittered = target_avg * random.uniform(0.8, 1.2)
    return max(effective_floor, min(max_delay_sec, jittered))


class IceJobManager:
    """Управляет фоновой задачей парсинга IceTrade, прогрессом и отменой."""

    def __init__(self):
        self._lock = threading.RLock()
        self._cancel_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._state: dict = self._make_idle_state()

    @staticmethod
    def _make_idle_state() -> dict:
        cfg = _get_ice_config()
        return {
            'status': 'idle',
            'is_running': False,
            'search_mode': cfg['search_mode'],
            'stage': 'Ожидание запуска',
            'current_keyword': '',
            'completed_keywords': 0,
            'total_keywords': 0,
            'completed_pages': 0,
            'total_pages': 0,
            'total_requests': 0,
            'processed_urls': 0,
            'found_items': 0,
            'new_saved_items': 0,
            'progress_percent': 0.0,
            'elapsed_seconds': 0,
            'eta_seconds': None,
            'next_request_in': 0,
            'started_at': None,
            'updated_at': None,
            'finished_at': None,
            'warning': None,
            'error': None,
            'proxy_enabled': bool(cfg['proxy_url']),
            'target_duration_min': cfg['target_duration_min'],
            'items': [],
            '_started_mono': None,
            '_deadline_mono': None,
            '_remaining_steps': None,
            '_avg_request_sec': DEFAULT_REQUEST_OVERHEAD_SEC,
            '_effective_min_delay': cfg['adaptive_floor_sec'],
            '_max_delay_sec': cfg['max_delay_sec'],
            '_fast_mode': False,
            '_in_sleep': False,
            '_sleep_end_mono': None,
        }

    def _calculate_eta_locked(self, now: float) -> int | None:
        """Рассчитывает реалистичное оставшееся время задачи в секундах (вызывать под self._lock)."""
        if not self._state.get('is_running'):
            return self._state.get('eta_seconds')

        deadline = self._state.get('_deadline_mono')
        raw_remaining = self._state.get('_remaining_steps')
        avg_req = float(self._state.get('_avg_request_sec') or DEFAULT_REQUEST_OVERHEAD_SEC)
        eff_min_delay = float(self._state.get('_effective_min_delay') or ADAPTIVE_MIN_DELAY_SEC)
        max_delay = float(self._state.get('_max_delay_sec') or DEFAULT_MAX_DELAY_SEC)
        fast_mode = bool(self._state.get('_fast_mode'))

        # Пока неизвестно число шагов (запуск браузера / прогрев главной страницы)
        if raw_remaining is None:
            if deadline is not None:
                return int(max(0.0, deadline - now))
            return None

        remaining_steps = float(raw_remaining)
        if remaining_steps <= 0.0:
            return 0

        in_sleep = bool(self._state.get('_in_sleep'))
        sleep_end = self._state.get('_sleep_end_mono')
        current_sleep_rem = max(0.0, sleep_end - now) if (in_sleep and sleep_end is not None) else 0.0

        future_sleeps = max(0.0, remaining_steps - 1.0)
        est_req_total = remaining_steps * avg_req

        if fast_mode or deadline is None:
            avg_fast_delay = (FAST_MODE_DELAY_RANGE[0] + FAST_MODE_DELAY_RANGE[1]) / 2.0
            eta = current_sleep_rem + est_req_total + future_sleeps * avg_fast_delay
            return int(max(1.0, round(eta)))

        budget_left = max(0.0, deadline - now)
        if budget_left <= 0.0:
            est_future_delay = eff_min_delay
        else:
            avail_for_future_sleeps = budget_left - current_sleep_rem - est_req_total
            if future_sleeps > 0.0:
                raw_future_delay = avail_for_future_sleeps / future_sleeps
                est_future_delay = max(eff_min_delay, min(max_delay, raw_future_delay))
            else:
                est_future_delay = 0.0

        eta = current_sleep_rem + est_req_total + future_sleeps * est_future_delay
        return int(max(1.0, round(eta)))

    def _set_remaining_steps(self, remaining_steps: float) -> None:
        """Обновляет оценку числа оставшихся шагов (включая текущий) и пересчитывает ETA."""
        with self._lock:
            self._state['_remaining_steps'] = max(0.0, float(remaining_steps))
            self._state['eta_seconds'] = self._calculate_eta_locked(time.monotonic())

    def _get_pacing_snapshot(self) -> tuple[float, float]:
        with self._lock:
            return (
                float(self._state.get('_avg_request_sec') or DEFAULT_REQUEST_OVERHEAD_SEC),
                float(self._state.get('_effective_min_delay') or ADAPTIVE_MIN_DELAY_SEC),
            )

    def _record_request_duration(self, elapsed_sec: float) -> None:
        """Обновляет скользящую среднюю длительность одного запроса."""
        if elapsed_sec <= 0:
            return
        measured = max(1.0, min(20.0, float(elapsed_sec)))
        with self._lock:
            prev = float(self._state.get('_avg_request_sec') or DEFAULT_REQUEST_OVERHEAD_SEC)
            self._state['_avg_request_sec'] = round(0.35 * measured + 0.65 * prev, 2)

    def get_status(self) -> dict:
        with self._lock:
            snapshot = {k: v for k, v in self._state.items() if not k.startswith('_')}
            snapshot['items'] = list(self._state['items'])
            started_mono = self._state.get('_started_mono')
            if snapshot['is_running'] and started_mono is not None:
                now = time.monotonic()
                snapshot['elapsed_seconds'] = int(max(0.0, now - started_mono))
                snapshot['eta_seconds'] = self._calculate_eta_locked(now)
            return snapshot

    def _update(self, **fields) -> None:
        with self._lock:
            if 'progress_percent' in fields:
                fields['progress_percent'] = round(
                    max(self._state['progress_percent'], min(100.0, float(fields['progress_percent']))),
                    1,
                )
            started_mono = self._state.get('_started_mono')
            if started_mono is not None and 'elapsed_seconds' not in fields:
                fields['elapsed_seconds'] = int(max(0, time.monotonic() - started_mono))
            self._state.update(fields)
            self._state['updated_at'] = datetime.now().isoformat(timespec='seconds')

    def start_job(
        self,
        yesterday: str | None = None,
        today: str | None = None,
        search_keywords: list[str] | None = None,
        target_duration_min: float | None = None,
        search_mode: str | None = None,
    ) -> tuple[bool, dict]:
        """Запускает парсинг IceTrade в фоновом потоке. Если уже запущен — возвращает текущий статус."""
        with self._lock:
            if self._state['is_running']:
                return False, self.get_status()

            if yesterday is None or today is None:
                today_val, yesterday_val = settings.Settings().date_date()
                today = today or today_val
                yesterday = yesterday or yesterday_val

            cfg = _get_ice_config()
            if target_duration_min is None:
                active_duration = cfg['target_duration_min']
            else:
                active_duration = float(target_duration_min)
                if active_duration < 0 or active_duration > 720:
                    raise ValueError('Время выполнения должно быть от 0 до 720 минут (0 — без длительных пауз).')
            active_mode = (search_mode or cfg['search_mode']).strip().lower()
            if active_mode not in VALID_SEARCH_MODES:
                raise ValueError(f'Недопустимый режим поиска IceTrade: {search_mode!r}. Допустимо: local, server.')
            proxy_cfg = _parse_proxy_config(cfg['proxy_url'])

            self._cancel_event.clear()
            now_iso = datetime.now().isoformat(timespec='seconds')
            now_mono = time.monotonic()
            target_sec = active_duration * 60.0
            fast_mode = active_duration <= 0
            deadline_mono = (now_mono + target_sec) if target_sec > 0 else None
            mode_label = 'Локальный поиск' if active_mode == 'local' else 'Поиск на сервере'
            initial_req_sec = FAST_REQUEST_OVERHEAD_SEC if fast_mode else DEFAULT_REQUEST_OVERHEAD_SEC

            self._state = {
                'status': 'running',
                'is_running': True,
                'search_mode': active_mode,
                'stage': f'{mode_label}: запуск браузера и прогрев сессии icetrade.by...',
                'current_keyword': '',
                'completed_keywords': 0,
                'total_keywords': 0,
                'completed_pages': 0,
                'total_pages': 0,
                'total_requests': 0,
                'processed_urls': 0,
                'found_items': 0,
                'new_saved_items': 0,
                'progress_percent': 1.0,
                'elapsed_seconds': 0,
                'eta_seconds': int(target_sec) if target_sec > 0 else None,
                'next_request_in': 0,
                'started_at': now_iso,
                'updated_at': now_iso,
                'finished_at': None,
                'warning': None,
                'error': None,
                'proxy_enabled': bool(proxy_cfg),
                'target_duration_min': active_duration,
                'items': [],
                '_started_mono': now_mono,
                '_deadline_mono': deadline_mono,
                '_remaining_steps': None,
                '_avg_request_sec': initial_req_sec,
                '_effective_min_delay': cfg['adaptive_floor_sec'],
                '_max_delay_sec': cfg['max_delay_sec'],
                '_fast_mode': fast_mode,
                '_in_sleep': False,
                '_sleep_end_mono': None,
            }

            self._thread = threading.Thread(
                target=self._worker,
                kwargs={
                    'yesterday': yesterday,
                    'today': today,
                    'search_keywords': search_keywords,
                    'search_mode': active_mode,
                    'target_duration_min': active_duration,
                    'min_delay_sec': cfg['min_delay_sec'],
                    'adaptive_floor_sec': cfg['adaptive_floor_sec'],
                    'max_delay_sec': cfg['max_delay_sec'],
                    'max_local_pages': cfg['max_local_pages'],
                    'headless': cfg['headless'],
                    'proxy_cfg': proxy_cfg,
                    'deadline': deadline_mono,
                },
                daemon=True,
                name='icetrade-parser-worker',
            )
            self._thread.start()
            return True, self.get_status()

    def cancel_job(self) -> tuple[bool, dict]:
        """Запрашивает мягкую остановку активной задачи."""
        with self._lock:
            if not self._state['is_running']:
                return False, self.get_status()
            self._cancel_event.set()
            self._state['stage'] = 'Остановка задачи...'
            self._state['updated_at'] = datetime.now().isoformat(timespec='seconds')
            return True, self.get_status()

    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def _sleep_with_countdown(self, delay_sec: float, deadline: float | None, label: str) -> bool:
        """Засыпает с посекундным обновлением UI и мгновенной реакцией на отмену. Возвращает False при отмене."""
        end_time = time.monotonic() + max(0.0, delay_sec)
        with self._lock:
            self._state['_in_sleep'] = True
            self._state['_sleep_end_mono'] = end_time
        try:
            while True:
                if self._cancel_event.is_set():
                    self._update(next_request_in=0)
                    return False

                now = time.monotonic()
                remaining = end_time - now
                if remaining <= 0:
                    self._update(next_request_in=0)
                    return True

                with self._lock:
                    eta = self._calculate_eta_locked(now)
                self._update(
                    stage=f'{label} · пауза anti-WAF: {int(math.ceil(remaining))} с',
                    next_request_in=int(math.ceil(remaining)),
                    eta_seconds=eta,
                )
                sleep_chunk = min(0.5, remaining)
                self._cancel_event.wait(sleep_chunk)
        finally:
            with self._lock:
                self._state['_in_sleep'] = False
                self._state['_sleep_end_mono'] = None

    def _save_item_incrementally(self, item: dict) -> bool:
        """Сохраняет новую закупку в SQLite сразу при обнаружении."""
        close_old_connections()
        try:
            url = item['url_purchase']
            if ParserIceDelete.objects.filter(url=url).exists():
                return False
            if ParserIce.objects.filter(url=url).exists():
                return False

            ParserIce.objects.create(
                keyword=item['keyword'],
                url=url,
                name_company=item['name_company'],
                payer_number=item['payer_number'],
                main_name_purchase=item['main_name_purchase'],
                name_purchase=item['name_purchase'],
                price=item['price'],
                location=item['location'],
                forecast=item.get('forecast', 'Нету'),
            )

            serialized = {
                'keyword': item['keyword'],
                'url': url,
                'name_company': item['name_company'],
                'payer_number': item['payer_number'],
                'main_name_purchase': item['main_name_purchase'],
                'price': item['price'],
                'location': item['location'],
                'forecast': item.get('forecast', 'Нету'),
            }
            with self._lock:
                self._state['items'].append(serialized)
                self._state['new_saved_items'] = len(self._state['items'])
                self._state['updated_at'] = datetime.now().isoformat(timespec='seconds')
            return True
        except Exception as e:
            print(f'[IceTrade] Ошибка сохранения в БД ({item.get("url_purchase")}): {e}')
            return False
        finally:
            close_old_connections()

    def _navigate_with_block_handling(
        self,
        page,
        url: str,
        referer: str | None,
        deadline: float | None,
        fast_mode: bool,
        retry_delays=BLOCK_RETRY_DELAYS,
    ) -> tuple[int, str, str, bool, bool]:
        """Открывает URL в текущей вкладке браузера с обработкой HosterGuard.
        Возвращает (status, final_url, html, blocked, cancelled).
        """
        goto_kwargs = {'wait_until': 'domcontentloaded', 'timeout': 35000}
        if referer:
            goto_kwargs['referer'] = referer

        for attempt in range(len(retry_delays) + 1):
            if self._cancel_event.is_set():
                return 0, url, '', False, True

            with self._lock:
                self._state['total_requests'] += 1

            req_started = time.monotonic()
            try:
                resp = page.goto(url, **goto_kwargs)
                status = resp.status if resp else 200
            except Exception as e:
                if self._cancel_event.is_set():
                    return 0, url, '', False, True
                print(f'[IceTrade] Сетевая ошибка при открытии {url}: {e}')
                if attempt < len(retry_delays):
                    if not self._sleep_with_countdown(
                        min(20.0, retry_delays[attempt]),
                        deadline,
                        'Повтор после сетевой ошибки',
                    ):
                        return 0, url, '', False, True
                    continue
                return 0, url, '', False, False

            # Небольшая пауза на чтение и имитация активности до возможной проверки
            page.wait_for_timeout(random.randint(1200, 2600) if not fast_mode else 300)
            _simulate_human_activity(page)

            final_url = page.url
            html = page.content()

            if not _is_blocked_response(status, final_url, html):
                self._record_request_duration(time.monotonic() - req_started)
                return status, final_url, html, False, False

            if attempt < len(retry_delays):
                delay = retry_delays[attempt] + random.uniform(3, 12)
                print(
                    f'[IceTrade] Сработала защита HosterGuard (HTTP {status}, {final_url}). '
                    f'Ожидание {delay:.0f} с перед попыткой {attempt + 2}...'
                )
                if not self._sleep_with_countdown(
                    delay,
                    deadline,
                    f'HosterGuard (HTTP {status}), ждём разблокировку',
                ):
                    return status, final_url, html, True, True
                # Перед повтором пробуем обновить cookies на главной странице
                if url != 'https://icetrade.by/':
                    try:
                        page.goto('https://icetrade.by/', wait_until='domcontentloaded', timeout=30000)
                        page.wait_for_timeout(random.randint(1500, 3000))
                        _simulate_human_activity(page)
                    except Exception:
                        pass
            else:
                return status, final_url, html, True, False

        return 403, url, '', True, False

    def _process_detail_links(
        self,
        page,
        detail_queue: list[tuple[str, str, str]],
        referer: str,
        deadline: float | None,
        min_delay_sec: float,
        max_delay_sec: float,
        fast_mode: bool,
        results: list[dict],
        progress_start: float,
        progress_end: float,
        extra_remaining_steps_fn=None,
        adaptive_floor_sec: float = ADAPTIVE_MIN_DELAY_SEC,
    ) -> str | None:
        """Загружает карточки из detail_queue=[(link, keyword, referer_url), ...].
        Возвращает None при успехе либо строку статуса ('cancelled' / 'blocked' / warning).
        """
        total_cards = len(detail_queue)
        if total_cards == 0:
            self._update(progress_percent=progress_end)
            return None

        for idx, (link, kw, item_referer) in enumerate(detail_queue):
            if self._cancel_event.is_set():
                self._finalize('cancelled', results, 'Задача остановлена пользователем.')
                return 'cancelled'

            extra_steps = extra_remaining_steps_fn() if extra_remaining_steps_fn else 0.0
            remaining_steps = (total_cards - idx) + extra_steps
            self._set_remaining_steps(remaining_steps)
            avg_req_sec, eff_floor = self._get_pacing_snapshot()
            delay = _compute_step_delay(
                deadline,
                remaining_steps,
                min_delay_sec,
                max_delay_sec,
                fast_mode,
                avg_request_sec=avg_req_sec,
                adaptive_floor_sec=adaptive_floor_sec or eff_floor,
            )
            if not self._sleep_with_countdown(
                delay,
                deadline,
                f'«{kw}», карточка {idx + 1}/{total_cards}',
            ):
                self._finalize('cancelled', results, 'Задача остановлена пользователем.')
                return 'cancelled'

            frac = (idx + 0.5) / total_cards
            with self._lock:
                next_processed = self._state['processed_urls'] + 1
            self._update(
                current_keyword=kw,
                stage=f'«{kw}»: загрузка карточки {idx + 1}/{total_cards}',
                processed_urls=next_processed,
                progress_percent=progress_start + frac * (progress_end - progress_start),
                next_request_in=0,
            )

            d_status, _, d_html, d_blocked, d_cancelled = self._navigate_with_block_handling(
                page,
                link,
                referer=item_referer or referer,
                deadline=deadline,
                fast_mode=fast_mode,
            )
            if d_cancelled:
                self._finalize('cancelled', results, 'Задача остановлена пользователем.')
                return 'cancelled'

            if d_blocked:
                warning = (
                    f'IceTrade заблокировал переход по ссылке защитой HosterGuard (HTTP {d_status}). '
                    f'Собрано и сохранено новых записей: {len(results)}.'
                )
                self._finalize('blocked', results, warning, warning=warning)
                return 'blocked'

            if d_status != 200:
                print(f'[IceTrade] Карточка {link} вернула HTTP {d_status}, пропускаем.')
                continue

            item = _parse_detail_html(d_html, link, kw)
            if item:
                results.append(item)
                saved = self._save_item_incrementally(item)
                self._update(
                    found_items=len(results),
                    stage=(
                        f'«{kw}»: найдена и сохранена закупка ({len(results)})'
                        if saved
                        else f'«{kw}»: обработана карточка {idx + 1}/{total_cards}'
                    ),
                )

        trailing_steps = extra_remaining_steps_fn() if extra_remaining_steps_fn else 0.0
        self._set_remaining_steps(trailing_steps)
        self._update(progress_percent=progress_end)
        return None

    def _run_local_mode(
        self,
        page,
        active_keywords: list[str],
        yesterday: str,
        today: str,
        skip_urls: set[str],
        seen_urls: set[str],
        results: list[dict],
        deadline: float | None,
        min_delay_sec: float,
        max_delay_sec: float,
        max_local_pages: int,
        fast_mode: bool,
        adaptive_floor_sec: float = ADAPTIVE_MIN_DELAY_SEC,
    ) -> bool:
        """Локальный режим: загружает общий список (onPage=100) и фильтрует по keywords.txt в Python."""
        per_page = 100
        first_url = _build_local_listing_url(yesterday, today, page_num=1, per_page=per_page)
        list_of_url_ice[:] = [first_url]

        self._set_remaining_steps(1.0 + _estimate_local_cards(0, 0, 1))
        self._update(
            total_keywords=len(active_keywords),
            stage='Локальный поиск: загрузка списка закупок (стр. 1)...',
            next_request_in=0,
        )

        status, final_url, html, blocked, cancelled = self._navigate_with_block_handling(
            page,
            first_url,
            referer='https://icetrade.by/',
            deadline=deadline,
            fast_mode=fast_mode,
        )
        if cancelled:
            self._finalize('cancelled', results, 'Задача остановлена пользователем.')
            return False
        if blocked:
            warning = (
                f'IceTrade ограничил доступ защитой HosterGuard (HTTP {status}) на списке закупок. '
                f'Собрано и сохранено новых записей: {len(results)}.'
            )
            self._finalize('blocked', results, warning, warning=warning)
            return False

        matched_queue: list[tuple[str, str, str]] = []
        prev_url = first_url
        total_tenders = 0
        total_pages = 1

        if status == 200:
            soup = BeautifulSoup(html, 'html.parser')
            total_count = _extract_total_count(soup)
            page_tenders = _extract_listing_tenders(soup)
            if total_count is not None:
                total_tenders = total_count
                total_pages = max(1, min(max_local_pages, math.ceil(total_count / per_page)))
            else:
                total_tenders = len(page_tenders)
                total_pages = 1

            self._update(
                total_pages=total_pages,
                completed_pages=1 if total_pages > 0 else 0,
                progress_percent=1.0 + (1 / max(total_pages, 1)) * 29.0,
            )

            for link, title in page_tenders:
                if link in skip_urls or link in seen_urls:
                    continue
                matched_kw = _match_keywords_locally(title, active_keywords)
                if matched_kw:
                    seen_urls.add(link)
                    matched_queue.append((link, matched_kw, first_url))

        self._set_remaining_steps((total_pages - 1) + _estimate_local_cards(len(matched_queue), 1, total_pages))

        # Обрабатываем оставшиеся страницы списка (2..total_pages)
        for page_num in range(2, total_pages + 1):
            if self._cancel_event.is_set():
                self._finalize('cancelled', results, 'Задача остановлена пользователем.')
                return False

            page_url = _build_local_listing_url(yesterday, today, page_num=page_num, per_page=per_page)
            list_of_url_ice.append(page_url)

            remaining_pages = total_pages - page_num + 1
            est_total_cards = _estimate_local_cards(len(matched_queue), page_num - 1, total_pages)
            remaining_steps = remaining_pages + est_total_cards
            self._set_remaining_steps(remaining_steps)
            avg_req_sec, eff_floor = self._get_pacing_snapshot()
            delay = _compute_step_delay(
                deadline,
                remaining_steps,
                min_delay_sec,
                max_delay_sec,
                fast_mode,
                avg_request_sec=avg_req_sec,
                adaptive_floor_sec=adaptive_floor_sec or eff_floor,
            )
            if not self._sleep_with_countdown(
                delay,
                deadline,
                f'Локальный поиск: список {page_num - 1}/{total_pages} (совпадений: {len(matched_queue)})',
            ):
                self._finalize('cancelled', results, 'Задача остановлена пользователем.')
                return False

            self._update(
                stage=f'Локальный поиск: загрузка страницы {page_num}/{total_pages}',
                next_request_in=0,
            )

            status, final_url, html, blocked, cancelled = self._navigate_with_block_handling(
                page,
                page_url,
                referer=prev_url,
                deadline=deadline,
                fast_mode=fast_mode,
            )
            if cancelled:
                self._finalize('cancelled', results, 'Задача остановлена пользователем.')
                return False
            if blocked:
                warning = (
                    f'IceTrade ограничил доступ защитой HosterGuard (HTTP {status}) на стр. {page_num}/{total_pages}. '
                    f'Собрано и сохранено новых записей: {len(results)}.'
                )
                self._finalize('blocked', results, warning, warning=warning)
                return False

            prev_url = page_url
            self._update(completed_pages=page_num)

            if status == 200:
                soup = BeautifulSoup(html, 'html.parser')
                for link, title in _extract_listing_tenders(soup):
                    if link in skip_urls or link in seen_urls:
                        continue
                    matched_kw = _match_keywords_locally(title, active_keywords)
                    if matched_kw:
                        seen_urls.add(link)
                        matched_queue.append((link, matched_kw, page_url))
            else:
                print(f'[IceTrade] Страница списка {page_num} вернула HTTP {status}, пропускаем.')

            est_total_cards = _estimate_local_cards(len(matched_queue), page_num, total_pages)
            self._set_remaining_steps((total_pages - page_num) + est_total_cards)

            scan_pct = 1.0 + (page_num / max(total_pages, 1)) * 29.0
            self._update(
                progress_percent=scan_pct,
                stage=(
                    f'Локальный поиск: проверено страниц {page_num}/{total_pages}, '
                    f'найдено совпадений: {len(matched_queue)}'
                ),
            )

        self._set_remaining_steps(float(len(matched_queue)))
        self._update(
            completed_pages=total_pages,
            progress_percent=30.0,
            stage=f'Список проверен ({total_pages} стр., совпадений: {len(matched_queue)}). Загрузка карточек...',
        )

        outcome = self._process_detail_links(
            page=page,
            detail_queue=matched_queue,
            referer=prev_url,
            deadline=deadline,
            min_delay_sec=min_delay_sec,
            max_delay_sec=max_delay_sec,
            fast_mode=fast_mode,
            results=results,
            progress_start=30.0,
            progress_end=99.0,
            adaptive_floor_sec=adaptive_floor_sec,
        )
        if outcome is not None:
            return False

        self._finalize(
            'completed',
            results,
            f'Готово (локальный поиск): проверено {total_tenders} закупок ({total_pages} стр.), '
            f'совпадений по ключам: {len(matched_queue)}, сохранено новых: {len(results)}.',
        )
        return True

    def _run_server_mode(
        self,
        page,
        active_keywords: list[str],
        yesterday: str,
        today: str,
        skip_urls: set[str],
        seen_urls: set[str],
        results: list[dict],
        deadline: float | None,
        min_delay_sec: float,
        max_delay_sec: float,
        fast_mode: bool,
        adaptive_floor_sec: float = ADAPTIVE_MIN_DELAY_SEC,
    ) -> bool:
        """Серверный режим: ищет каждое ключевое слово через встроенный поиск icetrade.by."""
        search_plan = [
            (kw, _build_server_search_url(kw, yesterday, today, per_page=100))
            for kw in active_keywords
        ]
        list_of_url_ice[:] = [u for _, u in search_plan]
        self._update(total_keywords=len(search_plan))

        prev_url = 'https://icetrade.by/'
        total_kw = len(search_plan)
        avg_cards_per_kw = 1.5
        kw_cards_seen = 0
        self._set_remaining_steps(total_kw * (1.0 + avg_cards_per_kw))

        for kw_idx, (kw, search_url) in enumerate(search_plan):
            if self._cancel_event.is_set():
                self._finalize('cancelled', results, 'Задача остановлена пользователем.')
                return False

            rem_kw = total_kw - kw_idx
            self._set_remaining_steps(rem_kw * (1.0 + avg_cards_per_kw))
            self._update(
                current_keyword=kw,
                completed_keywords=kw_idx,
                progress_percent=1.0 + (kw_idx / max(total_kw, 1)) * 98.0,
                stage=f'Поиск на сервере ({kw_idx + 1}/{total_kw}): «{kw}»',
                next_request_in=0,
            )

            status, final_url, html, blocked, cancelled = self._navigate_with_block_handling(
                page,
                search_url,
                referer=prev_url,
                deadline=deadline,
                fast_mode=fast_mode,
            )
            if cancelled:
                self._finalize('cancelled', results, 'Задача остановлена пользователем.')
                return False

            if blocked:
                warning = (
                    f'IceTrade ограничил доступ защитой HosterGuard (HTTP {status}) '
                    f'на запросе «{kw}». Собрано и сохранено новых записей: {len(results)}.'
                )
                self._finalize('blocked', results, warning, warning=warning)
                return False

            prev_url = search_url

            if status != 200:
                print(f'[IceTrade] Страница поиска «{kw}» вернула HTTP {status}, пропускаем.')
                self._update(
                    completed_keywords=kw_idx + 1,
                    progress_percent=1.0 + ((kw_idx + 1) / max(total_kw, 1)) * 98.0,
                )
                avg_cards_per_kw = (kw_cards_seen + 1.5 * 3.0) / (kw_idx + 1 + 3.0)
                next_rem_kw = total_kw - kw_idx - 1
                if next_rem_kw > 0:
                    remaining_steps = next_rem_kw * (1.0 + avg_cards_per_kw)
                    self._set_remaining_steps(remaining_steps)
                    avg_req_sec, eff_floor = self._get_pacing_snapshot()
                    delay = _compute_step_delay(
                        deadline,
                        remaining_steps,
                        min_delay_sec,
                        max_delay_sec,
                        fast_mode,
                        avg_request_sec=avg_req_sec,
                        adaptive_floor_sec=adaptive_floor_sec or eff_floor,
                    )
                    if not self._sleep_with_countdown(delay, deadline, f'Переход к следующему слову после «{kw}»'):
                        self._finalize('cancelled', results, 'Задача остановлена пользователем.')
                        return False
                continue

            soup = BeautifulSoup(html, 'html.parser')
            tenders = _extract_listing_tenders(soup)
            if not tenders:
                print(f'[IceTrade] Результаты не найдены по запросу «{kw}» ({final_url}).')

            detail_queue: list[tuple[str, str, str]] = []
            for link, _ in tenders:
                if link in skip_urls or link in seen_urls:
                    continue
                seen_urls.add(link)
                detail_queue.append((link, kw, search_url))

            kw_cards_seen += len(detail_queue)
            next_rem_kw = total_kw - kw_idx - 1
            extra_steps = next_rem_kw * (1.0 + avg_cards_per_kw)

            kw_start = 1.0 + (kw_idx / max(total_kw, 1)) * 98.0
            kw_end = 1.0 + ((kw_idx + 0.85) / max(total_kw, 1)) * 98.0
            outcome = self._process_detail_links(
                page=page,
                detail_queue=detail_queue,
                referer=search_url,
                deadline=deadline,
                min_delay_sec=min_delay_sec,
                max_delay_sec=max_delay_sec,
                fast_mode=fast_mode,
                results=results,
                progress_start=kw_start,
                progress_end=kw_end,
                extra_remaining_steps_fn=lambda es=extra_steps: es,
                adaptive_floor_sec=adaptive_floor_sec,
            )
            if outcome is not None:
                return False

            avg_cards_per_kw = (kw_cards_seen + 1.5 * 3.0) / (kw_idx + 1 + 3.0)
            self._update(
                completed_keywords=kw_idx + 1,
                progress_percent=1.0 + ((kw_idx + 1) / max(total_kw, 1)) * 98.0,
            )

            if next_rem_kw > 0:
                remaining_steps = next_rem_kw * (1.0 + avg_cards_per_kw)
                self._set_remaining_steps(remaining_steps)
                avg_req_sec, eff_floor = self._get_pacing_snapshot()
                delay = _compute_step_delay(
                    deadline,
                    remaining_steps,
                    min_delay_sec,
                    max_delay_sec,
                    fast_mode,
                    avg_request_sec=avg_req_sec,
                    adaptive_floor_sec=adaptive_floor_sec or eff_floor,
                )
                next_kw = search_plan[kw_idx + 1][0]
                if not self._sleep_with_countdown(
                    delay,
                    deadline,
                    f'Готово «{kw}» ({kw_idx + 1}/{total_kw}), далее «{next_kw}»',
                ):
                    self._finalize('cancelled', results, 'Задача остановлена пользователем.')
                    return False

        self._finalize(
            'completed',
            results,
            f'Готово (поиск на сервере): обработано {total_kw} ключевых слов, '
            f'новых закупок сохранено: {len(results)}.',
        )
        return True

    def _worker(
        self,
        yesterday: str,
        today: str,
        search_keywords: list[str] | None,
        search_mode: str,
        target_duration_min: float,
        min_delay_sec: float,
        adaptive_floor_sec: float,
        max_delay_sec: float,
        max_local_pages: int,
        headless: bool,
        proxy_cfg: dict | None,
        deadline: float | None,
    ) -> None:
        global list_result, last_run_warning

        active_keywords = [
            k.strip()
            for k in (search_keywords if search_keywords is not None else settings.Settings().get_keywords())
            if k and k.strip()
        ]
        skip_urls = _get_existing_urls()
        seen_urls: set[str] = set()
        results: list[dict] = []
        last_run_warning = None
        fast_mode = target_duration_min <= 0

        self._update(
            total_keywords=len(active_keywords),
            stage='Прогрев сессии на icetrade.by...',
        )

        try:
            with sync_playwright() as playwright:
                with ExitStack() as stack:
                    browser, channel = _launch_browser(playwright, headless=headless)
                    stack.callback(_safe_close, browser)
                    context_kwargs: dict = {
                        'ignore_https_errors': True,
                        'locale': 'ru-RU',
                        'timezone_id': 'Europe/Minsk',
                        'viewport': {'width': 1366, 'height': 768},
                    }
                    if proxy_cfg:
                        context_kwargs['proxy'] = proxy_cfg

                    context = browser.new_context(**context_kwargs)
                    stack.callback(_safe_close, context)
                    context.add_init_script(
                        "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
                    )
                    page = context.new_page()
                    if headless:
                        _apply_headless_ua_cleanup(context, page)

                    print(
                        f'[IceTrade] Старт фоновой задачи: режим={search_mode}, браузер={channel}, '
                        f'ключевых слов={len(active_keywords)}, цель={target_duration_min:.0f} мин, '
                        f'прокси={"да" if proxy_cfg else "нет"}'
                    )

                    # Прогрев сессии на главной странице для получения cookies HosterGuard (hg-client-security)
                    home_status, _, _, home_blocked, cancelled = self._navigate_with_block_handling(
                        page,
                        'https://icetrade.by/',
                        referer=None,
                        deadline=deadline,
                        fast_mode=fast_mode,
                    )
                    if cancelled:
                        self._finalize('cancelled', results, 'Задача остановлена пользователем.')
                        return

                    if home_blocked:
                        warning = (
                            f'IceTrade заблокировал запросы защитой HosterGuard (HTTP {home_status}). '
                            'Повторите попытку позже или настройте ICETRADE_PROXY в .env.'
                        )
                        self._finalize('blocked', results, warning, warning=warning)
                        return

                    if search_mode == 'local':
                        self._run_local_mode(
                            page=page,
                            active_keywords=active_keywords,
                            yesterday=yesterday,
                            today=today,
                            skip_urls=skip_urls,
                            seen_urls=seen_urls,
                            results=results,
                            deadline=deadline,
                            min_delay_sec=min_delay_sec,
                            max_delay_sec=max_delay_sec,
                            max_local_pages=max_local_pages,
                            fast_mode=fast_mode,
                            adaptive_floor_sec=adaptive_floor_sec,
                        )
                    else:
                        self._run_server_mode(
                            page=page,
                            active_keywords=active_keywords,
                            yesterday=yesterday,
                            today=today,
                            skip_urls=skip_urls,
                            seen_urls=seen_urls,
                            results=results,
                            deadline=deadline,
                            min_delay_sec=min_delay_sec,
                            max_delay_sec=max_delay_sec,
                            fast_mode=fast_mode,
                            adaptive_floor_sec=adaptive_floor_sec,
                        )
        except Exception as exc:
            print(f'[IceTrade] Критическая ошибка фоновой задачи: {exc}')
            self._finalize(
                'error',
                results,
                f'Ошибка выполнения: {exc}',
                error=str(exc),
            )

    def _finalize(
        self,
        status: str,
        results: list[dict],
        stage: str,
        warning: str | None = None,
        error: str | None = None,
    ) -> None:
        global list_result, last_run_warning
        list_result = results
        last_run_warning = warning
        now_iso = datetime.now().isoformat(timespec='seconds')
        self._update(
            status=status,
            is_running=False,
            stage=stage,
            next_request_in=0,
            finished_at=now_iso,
            warning=warning,
            error=error,
            completed_keywords=self._state['total_keywords'] if status == 'completed' else self._state['completed_keywords'],
            progress_percent=100.0 if status == 'completed' else self._state['progress_percent'],
            eta_seconds=0 if status == 'completed' else None,
            _in_sleep=False,
            _sleep_end_mono=None,
            _remaining_steps=None,
        )
        print(f'[IceTrade] Завершено со статусом "{status}": {stage}')


job_manager = IceJobManager()


def start_background_job(
    yesterday: str | None = None,
    today: str | None = None,
    search_keywords: list[str] | None = None,
    target_duration_min: float | None = None,
    search_mode: str | None = None,
) -> tuple[bool, dict]:
    """Запускает фоновый парсинг IceTrade и возвращает (started, status)."""
    return job_manager.start_job(
        yesterday=yesterday,
        today=today,
        search_keywords=search_keywords,
        target_duration_min=target_duration_min,
        search_mode=search_mode,
    )


def get_job_status() -> dict:
    """Возвращает текущее состояние фоновой задачи IceTrade."""
    return job_manager.get_status()


def cancel_background_job() -> tuple[bool, dict]:
    """Останавливает текущую фоновую задачу IceTrade."""
    return job_manager.cancel_job()


def watchdog_icezakupki(
    yesterday: str,
    today: str,
    search_keywords: list[str] | None = None,
    retry_delays=BLOCK_RETRY_DELAYS,
    search_mode: str | None = None,
) -> list[dict]:
    """Синхронный запуск парсинга icetrade.by (для совместимости и вызова из CLI)."""
    started, _ = start_background_job(
        yesterday=yesterday,
        today=today,
        search_keywords=search_keywords,
        search_mode=search_mode,
    )
    if started and job_manager._thread is not None:
        job_manager._thread.join()
    return list(list_result)


def run_program():
    """Функция синхронного запуска парсера (совместимость)."""
    global url_list
    today, yesterday = settings.Settings().date_date()
    url_list = list(_get_existing_urls())
    return watchdog_icezakupki(yesterday, today)
