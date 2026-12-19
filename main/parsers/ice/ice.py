import random
import re
import time
from urllib.parse import urlencode

import urllib3
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

import main.parsers.settings as settings
from main.models import ParserIce, ParserIceDelete

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

USER_AGENT = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) '
    'Chrome/134.0.0.0 Safari/537.36'
)

DEFAULT_HEADERS = {
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8',
    'Accept-Language': 'ru-RU,ru;q=0.9,en-US;q=0.8',
    'Upgrade-Insecure-Requests': '1',
}

# Backoff delays (seconds) when HosterGuard WAF returns 403/429 or banned.php
BLOCK_RETRY_DELAYS = (60, 120)
SEARCH_DELAY_RANGE = (1.5, 3.0)
DETAIL_DELAY_RANGE = (2.5, 4.5)

# Module-level attributes kept for backwards compatibility
list_of_url_ice = []
list_result = []
url_list = []
last_run_warning = None
keywords = settings.Settings().get_keywords()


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


def parse_page(context, link: str, keyword: str, results: list[dict], referer: str = 'https://icetrade.by/search/auctions') -> bool:
    """Загружает и парсит страницу закупки. Возвращает False при срабатывании блокировки."""
    response = context.request.get(
        link,
        headers={**DEFAULT_HEADERS, 'Referer': referer},
        timeout=20000,
    )
    status = response.status
    final_url = response.url

    if _is_blocked_response(status, final_url, response.text()):
        return False

    if status != 200:
        print(f'[IceTrade] Пропуск {link}: HTTP {status}')
        return True

    soup = BeautifulSoup(response.text(), 'html.parser')

    if soup.find(class_='site-error') is not None:
        return True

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

    results.append({
        'keyword': keyword,
        'url_purchase': link,
        'name_company': name_company,
        'payer_number': payer_number,
        'main_name_purchase': main_name_purchase,
        'price': price,
        'name_purchase': '-',
        'location': date_purchase,
    })
    return True


def _get_existing_urls() -> set[str]:
    """Возвращает URL, которые уже завершены или уже есть в активной таблице IceTrade."""
    existing = set()
    try:
        existing.update(ParserIceDelete.objects.values_list('url', flat=True))
    except Exception as e:
        print(f'[IceTrade] Не удалось загрузить ParserIceDelete: {e}')
    try:
        existing.update(ParserIce.objects.values_list('url', flat=True))
    except Exception as e:
        print(f'[IceTrade] Не удалось загрузить ParserIce: {e}')
    return existing


def _open_search_page(page, url: str, retry_delays=BLOCK_RETRY_DELAYS):
    """Открывает страницу поиска в Playwright с повторными попытками при блокировке HosterGuard."""
    for attempt in range(len(retry_delays) + 1):
        resp = page.goto(url, wait_until='domcontentloaded', timeout=30000)
        status = resp.status if resp else 200
        html = page.content()

        if not _is_blocked_response(status, page.url, html):
            return status, page.url, html, False

        if attempt < len(retry_delays):
            delay = retry_delays[attempt] + random.uniform(1, 5)
            print(
                f'[IceTrade] Сработала защита HosterGuard (HTTP {status}, {page.url}). '
                f'Ожидание {delay:.0f} с перед попыткой {attempt + 2}...'
            )
            time.sleep(delay)
        else:
            return status, page.url, html, True

    return 403, url, '', True


def watchdog_icezakupki(
    yesterday: str,
    today: str,
    search_keywords: list[str] | None = None,
    retry_delays=BLOCK_RETRY_DELAYS,
) -> list[dict]:
    """Основной цикл парсинга icetrade.by через единый контекст Playwright."""
    global list_of_url_ice, list_result, last_run_warning

    active_keywords = search_keywords if search_keywords is not None else settings.Settings().get_keywords()
    skip_urls = _get_existing_urls()
    seen_urls: set[str] = set()
    results: list[dict] = []
    last_run_warning = None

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

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=USER_AGENT,
            ignore_https_errors=True,
            locale='ru-RU',
            viewport={'width': 1366, 'height': 768},
        )
        page = context.new_page()

        # Прогрев сессии на главной странице для получения cookies HosterGuard (hg-client-security)
        home_status, home_url, home_html, home_blocked = _open_search_page(
            page, 'https://icetrade.by/', retry_delays=retry_delays
        )
        if home_blocked:
            last_run_warning = (
                f'IceTrade заблокировал запросы защитой HosterGuard (HTTP {home_status}). '
                'Повторите попытку позже.'
            )
            print(f'[IceTrade] {last_run_warning}')
            context.close()
            browser.close()
            list_result = results
            return results

        time.sleep(random.uniform(1.0, 2.0))

        for kw, search_url in search_plan:
            status, final_url, html, blocked = _open_search_page(
                page, search_url, retry_delays=retry_delays
            )
            if blocked:
                last_run_warning = (
                    f'IceTrade ограничил доступ защитой HosterGuard (HTTP {status}) на запросе "{kw}". '
                    f'Собрано записей до блокировки: {len(results)}.'
                )
                print(f'[IceTrade] {last_run_warning}')
                break

            if status != 200:
                print(f'[IceTrade] Страница поиска "{kw}" вернула HTTP {status}, пропускаем.')
                continue

            soup = BeautifulSoup(html, 'html.parser')
            table_link = soup.find('table', class_='auctions w100')
            if not table_link:
                print(f'[IceTrade] Таблица результатов не найдена по запросу "{kw}" ({final_url}).')
                continue

            links = [
                a['href'] if a['href'].startswith('http') else 'https://icetrade.by' + a['href']
                for a in table_link.select('tbody a')
                if a.has_attr('href')
            ]

            for link in links:
                if link in skip_urls or link in seen_urls:
                    continue
                seen_urls.add(link)

                time.sleep(random.uniform(*DETAIL_DELAY_RANGE))

                try:
                    ok = parse_page(context, link, kw, results, referer=search_url)
                except Exception as e:
                    print(f'[IceTrade] Ошибка при обработке ссылки {link}: {e}')
                    continue

                if not ok:
                    # HosterGuard заблокировал запрос детальной страницы — делаем паузу и пробуем ещё раз
                    recovered = False
                    for retry_idx, delay in enumerate(retry_delays):
                        wait_sec = delay + random.uniform(1, 5)
                        print(
                            f'[IceTrade] Блокировка HosterGuard на {link}. '
                            f'Ожидание {wait_sec:.0f} с (попытка {retry_idx + 2})...'
                        )
                        time.sleep(wait_sec)
                        try:
                            if parse_page(context, link, kw, results, referer=search_url):
                                recovered = True
                                break
                        except Exception as e:
                            print(f'[IceTrade] Ошибка повтора {link}: {e}')
                    if not recovered:
                        last_run_warning = (
                            f'IceTrade заблокировал переходы по ссылкам защитой HosterGuard. '
                            f'Собрано записей: {len(results)}.'
                        )
                        print(f'[IceTrade] {last_run_warning}')
                        context.close()
                        browser.close()
                        list_result = results
                        return results

            time.sleep(random.uniform(*SEARCH_DELAY_RANGE))

        context.close()
        browser.close()

    list_result = results
    return results


def run_program():
    """Функция запуска парсера."""
    global url_list
    today, yesterday = settings.Settings().date_date()
    url_list = list(_get_existing_urls())
    return watchdog_icezakupki(yesterday, today)
