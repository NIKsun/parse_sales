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
DEFAULT_MAX_DELAY_SEC = 110.0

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

    min_raw = os.environ.get('ICETRADE_MIN_DELAY_SEC', str(DEFAULT_MIN_DELAY_SEC)).strip()
    max_raw = os.environ.get('ICETRADE_MAX_DELAY_SEC', str(DEFAULT_MAX_DELAY_SEC)).strip()
    try:
        min_delay_sec = max(1.0, float(min_raw))
    except ValueError:
        min_delay_sec = DEFAULT_MIN_DELAY_SEC
    try:
        max_delay_sec = max(min_delay_sec, float(max_raw))
    except ValueError:
        max_delay_sec = max(min_delay_sec, DEFAULT_MAX_DELAY_SEC)

    headless_raw = os.environ.get('ICETRADE_HEADLESS', 'true').strip().lower()
    headless = headless_raw not in ('0', 'false', 'no', 'off')

    return {
        'proxy_url': proxy_raw,
        'target_duration_min': target_duration_min,
        'min_delay_sec': min_delay_sec,
        'max_delay_sec': max_delay_sec,
        'headless': headless,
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
    if len(html) < 2000 and any(
        marker in html_lower
        for marker in ('forbidden', 'transaction id:', 'hosterguard', 'доступ ограничен', 'превышен лимит')
    ):
        return True

    if 'auctions-list' not in html and 'af-title' not in html and 'af-customer_data' not in html:
        if any(
            marker in html_lower
            for marker in ('verifycaptcha', 'g-recaptcha', 'проверка безопасности', 'captcha')
        ):
            return True

    return False


def _extract_customer_info(soup: BeautifulSoup) -> tuple[str, str]:
    """Извлекает наименование организации и УНП из строки af-customer_data."""
    name_company = 'Не найдено'
    payer_number = 'Не найдено'

    customer_tr = soup.find('tr', class_='af af-customer_data')
    if not customer_tr:
        return name_company, payer_number

    td = customer_tr.find('td', class_='afv')
    if not td:
        return name_company, payer_number

    raw_text = td.get_text(separator='\n', strip=True)
    info_lines = [line.strip() for line in raw_text.split('\n') if line.strip()]
    if not info_lines:
        return name_company, payer_number

    name_company = info_lines[0]

    for line in info_lines[1:]:
        unp_match = re.search(r'(?:УНП\s*[:№]?\s*)?(\d{9})\b', line, re.IGNORECASE)
        if unp_match:
            payer_number = unp_match.group(1)
            break

    if payer_number == 'Не найдено' and len(info_lines) > 2:
        payer_number = info_lines[2]

    return name_company, payer_number


def _parse_detail_html(html: str, link: str, keyword: str) -> dict | None:
    """Парсит HTML карточки закупки IceTrade."""
    soup = BeautifulSoup(html, 'html.parser')

    if soup.find(class_='site-error') is not None:
        return None

    name_company, payer_number = _extract_customer_info(soup)

    price = 'Не найдена'
    price_tr = soup.find('tr', class_='af af-currency')
    if price_tr and 'стоимость закупки' in price_tr.text.lower():
        tds = price_tr.find_all('td')
        if len(tds) > 1:
            price = tds[1].text.strip()

    date_purchase = 'Не найдена'
    date_tr = soup.find('tr', class_='af af-created')
    if date_tr and 'Дата размещения' in date_tr.text:
        tds = date_tr.find_all('td')
        if len(tds) > 1:
            date_purchase = tds[1].text.strip()

    main_name_purchase = 'Не найдено'
    title_tr = soup.find('tr', class_='af af-title')
    if title_tr:
        title_td = title_tr.find('td', class_='afv')
        if title_td:
            main_name_purchase = title_td.text.strip()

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


def _compute_step_delay(
    deadline: float | None,
    remaining_steps: float,
    min_delay_sec: float,
    max_delay_sec: float,
    fast_mode: bool,
) -> float:
    """Вычисляет адаптивную случайную паузу перед следующим запросом."""
    if fast_mode or deadline is None:
        return random.uniform(2.0, 5.0)

    remaining_budget = max(0.0, deadline - time.monotonic())
    steps = max(1.0, remaining_steps)
    target_avg = remaining_budget / steps
    clamped = max(min_delay_sec, min(max_delay_sec, target_avg))
    jittered = clamped * random.uniform(0.75, 1.25)
    return max(min_delay_sec, min(max_delay_sec, jittered))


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
            'stage': 'Ожидание запуска',
            'current_keyword': '',
            'completed_keywords': 0,
            'total_keywords': 0,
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
        }

    def get_status(self) -> dict:
        with self._lock:
            snapshot = dict(self._state)
            snapshot['items'] = list(self._state['items'])
            started_mono = snapshot.pop('_started_mono', None)
            deadline_mono = snapshot.pop('_deadline_mono', None)
            if snapshot['is_running'] and started_mono is not None:
                now = time.monotonic()
                snapshot['elapsed_seconds'] = int(max(0, now - started_mono))
                if deadline_mono is not None:
                    snapshot['eta_seconds'] = int(max(0, deadline_mono - now))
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
            active_duration = (
                cfg['target_duration_min']
                if target_duration_min is None
                else max(0.0, float(target_duration_min))
            )
            proxy_cfg = _parse_proxy_config(cfg['proxy_url'])

            self._cancel_event.clear()
            now_iso = datetime.now().isoformat(timespec='seconds')
            now_mono = time.monotonic()
            target_sec = active_duration * 60.0

            self._state = {
                'status': 'running',
                'is_running': True,
                'stage': 'Запуск браузера и прогрев сессии icetrade.by...',
                'current_keyword': '',
                'completed_keywords': 0,
                'total_keywords': 0,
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
                '_deadline_mono': (now_mono + target_sec) if target_sec > 0 else None,
            }

            self._thread = threading.Thread(
                target=self._worker,
                kwargs={
                    'yesterday': yesterday,
                    'today': today,
                    'search_keywords': search_keywords,
                    'target_duration_min': active_duration,
                    'min_delay_sec': cfg['min_delay_sec'],
                    'max_delay_sec': cfg['max_delay_sec'],
                    'headless': cfg['headless'],
                    'proxy_cfg': proxy_cfg,
                    'deadline': (now_mono + target_sec) if target_sec > 0 else None,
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
        while True:
            if self._cancel_event.is_set():
                self._update(next_request_in=0)
                return False

            remaining = end_time - time.monotonic()
            if remaining <= 0:
                self._update(next_request_in=0)
                return True

            eta = int(max(0, deadline - time.monotonic())) if deadline is not None else None
            self._update(
                stage=f'{label} · пауза anti-WAF: {int(math.ceil(remaining))} с',
                next_request_in=int(math.ceil(remaining)),
                eta_seconds=eta,
            )
            sleep_chunk = min(0.5, remaining)
            self._cancel_event.wait(sleep_chunk)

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

    def _worker(
        self,
        yesterday: str,
        today: str,
        search_keywords: list[str] | None,
        target_duration_min: float,
        min_delay_sec: float,
        max_delay_sec: float,
        headless: bool,
        proxy_cfg: dict | None,
        deadline: float | None,
    ) -> None:
        global list_of_url_ice, list_result, last_run_warning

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

        search_plan = [
            (
                kw,
                'https://icetrade.by/search/auctions?' + urlencode({
                    'search_text': kw,
                    'created_from': yesterday,
                    'created_to': today,
                }),
            )
            for kw in active_keywords
        ]
        list_of_url_ice = [u for _, u in search_plan]

        self._update(
            total_keywords=len(search_plan),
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
                        f'[IceTrade] Старт фоновой задачи: браузер={channel}, '
                        f'ключевых слов={len(search_plan)}, цель={target_duration_min:.0f} мин, '
                        f'прокси={"да" if proxy_cfg else "нет"}'
                    )

                    # Прогрев сессии на главной странице для получения cookies HosterGuard (hg-client-security)
                    home_status, home_url, _, home_blocked, cancelled = self._navigate_with_block_handling(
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

                    prev_url = 'https://icetrade.by/'
                    total_kw = len(search_plan)

                    for kw_idx, (kw, search_url) in enumerate(search_plan):
                        if self._cancel_event.is_set():
                            self._finalize('cancelled', results, 'Задача остановлена пользователем.')
                            return

                        self._update(
                            current_keyword=kw,
                            completed_keywords=kw_idx,
                            progress_percent=1.0 + (kw_idx / max(total_kw, 1)) * 98.0,
                            stage=f'Поиск ({kw_idx + 1}/{total_kw}): «{kw}»',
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
                            return

                        if blocked:
                            warning = (
                                f'IceTrade ограничил доступ защитой HosterGuard (HTTP {status}) '
                                f'на запросе «{kw}». Собрано и сохранено новых записей: {len(results)}.'
                            )
                            self._finalize('blocked', results, warning, warning=warning)
                            return

                        prev_url = search_url

                        if status != 200:
                            print(f'[IceTrade] Страница поиска «{kw}» вернула HTTP {status}, пропускаем.')
                            self._update(
                                completed_keywords=kw_idx + 1,
                                progress_percent=1.0 + ((kw_idx + 1) / max(total_kw, 1)) * 98.0,
                            )
                            if kw_idx + 1 < total_kw:
                                delay = _compute_step_delay(
                                    deadline,
                                    (total_kw - kw_idx - 1) * 1.5,
                                    min_delay_sec,
                                    max_delay_sec,
                                    fast_mode,
                                )
                                if not self._sleep_with_countdown(delay, deadline, f'Переход к следующему слову после «{kw}»'):
                                    self._finalize('cancelled', results, 'Задача остановлена пользователем.')
                                    return
                            continue

                        soup = BeautifulSoup(html, 'html.parser')
                        table_link = soup.find('table', class_='auctions w100')
                        if not table_link:
                            print(f'[IceTrade] Таблица результатов не найдена по запросу «{kw}» ({final_url}).')
                            links = []
                        else:
                            links = [
                                a['href'] if a['href'].startswith('http') else 'https://icetrade.by' + a['href']
                                for a in table_link.select('tbody a')
                                if a.has_attr('href')
                            ]

                        new_links = []
                        for link in links:
                            if link in skip_urls or link in seen_urls:
                                continue
                            seen_urls.add(link)
                            new_links.append(link)

                        for link_idx, link in enumerate(new_links):
                            remaining_steps = (len(new_links) - link_idx) + (total_kw - kw_idx - 1) * 1.5
                            delay = _compute_step_delay(
                                deadline,
                                remaining_steps,
                                min_delay_sec,
                                max_delay_sec,
                                fast_mode,
                            )
                            if not self._sleep_with_countdown(
                                delay,
                                deadline,
                                f'«{kw}» ({kw_idx + 1}/{total_kw}), карточка {link_idx + 1}/{len(new_links)}',
                            ):
                                self._finalize('cancelled', results, 'Задача остановлена пользователем.')
                                return

                            detail_frac = (kw_idx + 0.15 + 0.85 * ((link_idx + 0.5) / max(len(new_links), 1))) / max(total_kw, 1)
                            with self._lock:
                                next_processed = self._state['processed_urls'] + 1
                            self._update(
                                stage=f'«{kw}» ({kw_idx + 1}/{total_kw}): загрузка карточки {link_idx + 1}/{len(new_links)}',
                                processed_urls=next_processed,
                                progress_percent=1.0 + detail_frac * 98.0,
                                next_request_in=0,
                            )

                            d_status, d_url, d_html, d_blocked, d_cancelled = self._navigate_with_block_handling(
                                page,
                                link,
                                referer=search_url,
                                deadline=deadline,
                                fast_mode=fast_mode,
                            )
                            if d_cancelled:
                                self._finalize('cancelled', results, 'Задача остановлена пользователем.')
                                return

                            if d_blocked:
                                warning = (
                                    f'IceTrade заблокировал переход по ссылке защитой HosterGuard (HTTP {d_status}). '
                                    f'Собрано и сохранено новых записей: {len(results)}.'
                                )
                                self._finalize('blocked', results, warning, warning=warning)
                                return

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
                                        else f'«{kw}»: обработана карточка {link_idx + 1}/{len(new_links)}'
                                    ),
                                )

                        self._update(
                            completed_keywords=kw_idx + 1,
                            progress_percent=1.0 + ((kw_idx + 1) / max(total_kw, 1)) * 98.0,
                        )

                        if kw_idx + 1 < total_kw:
                            remaining_steps = (total_kw - kw_idx - 1) * 1.5
                            delay = _compute_step_delay(
                                deadline,
                                remaining_steps,
                                min_delay_sec,
                                max_delay_sec,
                                fast_mode,
                            )
                            next_kw = search_plan[kw_idx + 1][0]
                            if not self._sleep_with_countdown(
                                delay,
                                deadline,
                                f'Готово «{kw}» ({kw_idx + 1}/{total_kw}), далее «{next_kw}»',
                            ):
                                self._finalize('cancelled', results, 'Задача остановлена пользователем.')
                                return

            self._finalize(
                'completed',
                results,
                f'Готово: обработано {total_kw} ключевых слов, новых закупок сохранено: {len(results)}.',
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
        )
        print(f'[IceTrade] Завершено со статусом "{status}": {stage}')


job_manager = IceJobManager()


def start_background_job(
    yesterday: str | None = None,
    today: str | None = None,
    search_keywords: list[str] | None = None,
    target_duration_min: float | None = None,
) -> tuple[bool, dict]:
    """Запускает фоновый парсинг IceTrade и возвращает (started, status)."""
    return job_manager.start_job(
        yesterday=yesterday,
        today=today,
        search_keywords=search_keywords,
        target_duration_min=target_duration_min,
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
) -> list[dict]:
    """Синхронный запуск парсинга icetrade.by (для совместимости и вызова из CLI)."""
    started, _ = start_background_job(
        yesterday=yesterday,
        today=today,
        search_keywords=search_keywords,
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
