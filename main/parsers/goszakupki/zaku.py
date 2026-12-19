import asyncio
from threading import Thread
from urllib.parse import urlencode

from bs4 import BeautifulSoup
from playwright.async_api import async_playwright

import main.parsers.settings as settings
from main.models import ParserZaku, ParserZakuDelete

list_result = []
url_list = []

MIN_PRICE = 5000
MIN_PRICE_PAGE = 1000

USER_AGENT = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) '
    'Chrome/134.0.0.0 Safari/537.36'
)

COMPANY_NAME_LABELS = (
    'Наименование организации',
    'Наименование заказчика(-ов) (ФИО - для ИП)',
    'Наименование закупающей организации',
)

PAYER_NUMBER_LABELS = (
    'УНП организации',
    'УНП заказчика(-ов)',
    'УНП закупающей организации',
)

PRICE_LABELS = (
    'Общая предельная стоимость закупки',
    'Общая ориентировочная стоимость закупки',
)

DATE_LABELS = (
    'Дата размещения приглашения',
    'Дата размещения заявки на покупку',
    'Дата размещения',
)

PURCHASE_TITLE_LABELS = (
    'Название процедуры закупки из одного источника на ЭТП',
    'Название процедуры закупки из одного источника',
    'Название процедуры закупки',
    'Название запроса ценовых предложений',
    'Название',
)

keywords = settings.Settings().get_keywords()


def _clean_text(value: str) -> str:
    return ' '.join(value.split())


def _extract_striped_field(soup: BeautifulSoup, labels: tuple[str, ...]) -> str | None:
    """Извлекает значение поля из таблицы table.table-striped по точному совпадению левой ячейки (th/td)."""
    tables = soup.find_all('table', class_='table table-striped')
    if not tables:
        return None

    label_set = set(labels)
    for table in tables:
        for tr in table.find_all('tr'):
            cells = tr.find_all(['th', 'td'])
            if len(cells) < 2:
                continue
            key = _clean_text(cells[0].get_text(' ', strip=True)).rstrip(':')
            if key in label_set:
                return _clean_text(cells[1].get_text(' ', strip=True))
    return None


def _extract_striped_field_contains(soup: BeautifulSoup, needle: str) -> str | None:
    """Извлекает значение поля из таблицы table.table-striped по вхождению подстроки в левую ячейку (th/td)."""
    tables = soup.find_all('table', class_='table table-striped')
    if not tables:
        return None

    for table in tables:
        for tr in table.find_all('tr'):
            cells = tr.find_all(['th', 'td'])
            if len(cells) < 2:
                continue
            key = _clean_text(cells[0].get_text(' ', strip=True))
            if needle in key:
                return _clean_text(cells[1].get_text(' ', strip=True))
    return None


async def form_main_name_purchase(soup: BeautifulSoup) -> tuple[str, BeautifulSoup]:
    """Функция для парсинга названия закупки."""
    exact = _extract_striped_field(soup, PURCHASE_TITLE_LABELS)
    if exact:
        return exact, soup

    fallback = _extract_striped_field_contains(soup, 'Название')
    if fallback:
        return fallback, soup

    return 'Не найдено', soup


def _get_existing_urls() -> list[str]:
    """Возвращает список URL, которые уже обработаны или уже находятся в активной таблице."""
    existing = set()
    try:
        existing.update(ParserZakuDelete.objects.values_list('url', flat=True))
    except Exception as e:
        print(f'[Goszakupki] Не удалось загрузить ParserZakuDelete: {e}')
    try:
        existing.update(ParserZaku.objects.values_list('url', flat=True))
    except Exception as e:
        print(f'[Goszakupki] Не удалось загрузить ParserZaku: {e}')
    return list(existing)


async def parse_url(page, url: str, keyword: str, fallback_price: str = 'Не указана') -> dict | None:
    """Функция для парсинга страницы отдельной закупки."""
    full_url = 'https://goszakupki.by' + url if url.startswith('/') else url

    try:
        await page.goto(full_url, wait_until='domcontentloaded', timeout=30000)

        if '/site/login' in page.url:
            await page.goto('https://goszakupki.by', wait_until='domcontentloaded', timeout=30000)
            await page.goto(full_url, wait_until='domcontentloaded', timeout=30000)

        html_content = await page.content()
        soup = BeautifulSoup(html_content, 'html.parser')

        if soup.find(class_='site-error') is not None:
            return None

        name_company = _extract_striped_field(soup, COMPANY_NAME_LABELS) or 'Не найдено'
        payer_number = _extract_striped_field(soup, PAYER_NUMBER_LABELS) or 'Не найдено'
        main_name_purchase, soup = await form_main_name_purchase(soup)

        price = _extract_striped_field(soup, PRICE_LABELS)
        if not price:
            price = fallback_price if fallback_price and fallback_price != '-' else 'Не указана'

        location = _extract_striped_field(soup, DATE_LABELS) or 'Не найдено'

        all_purchase = [
            _clean_text(purchase.get_text(' ', strip=True))
            for purchase in soup.find_all('td', class_='lot-description')
            if purchase.get_text(strip=True)
        ]
        name_purchase = ', '.join(all_purchase)

        return {
            'keyword': keyword,
            'url_purchase': full_url,
            'name_company': name_company,
            'payer_number': payer_number,
            'main_name_purchase': main_name_purchase,
            'price': price,
            'name_purchase': name_purchase,
            'location': location,
        }
    except Exception as e:
        print(f'[Goszakupki] Ошибка при обработке {full_url}: {e}')
        return None


def _parse_price_value(raw_price: str) -> float:
    cleaned = (
        raw_price.replace(' ', '')
        .replace('\xa0', '')
        .replace('BYN', '')
        .replace(',', '.')
        .strip()
    )
    if not cleaned or cleaned == '-':
        return 0.0
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


async def parse_page(
    page,
    keyword: str,
    seen_urls: set[str],
    results: list[dict],
    search_url: str,
) -> tuple:
    """Функция для парсинга страницы со списком закупок."""
    html_content = await page.content()
    soup = BeautifulSoup(html_content, 'html.parser')
    a_href_all = soup.select('#w0 table > tbody a') or soup.select('table > tbody a')
    tr_all = soup.select('#w0 table > tbody tr') or soup.select('table > tbody tr')

    for a_href, tr in zip(a_href_all, tr_all):
        tds = tr.select('td')
        raw_price = tds[5].text.strip() if len(tds) > 5 else '-'
        if _parse_price_value(raw_price) < MIN_PRICE_PAGE:
            continue

        a_url = a_href.get('href')
        if not a_url:
            continue
        full_url = 'https://goszakupki.by' + a_url if a_url.startswith('/') else a_url

        if full_url in seen_urls:
            continue
        seen_urls.add(full_url)

        item = await parse_url(page, a_url, keyword, fallback_price=raw_price)
        if item:
            results.append(item)

    # Возвращаем страницу на список закупок для следующего ключевого слова
    await page.goto(search_url, wait_until='domcontentloaded', timeout=30000)
    return page


def get_url_goszakupki(text: str, from_date: str, to_date: str) -> str:
    """Функция для получения ссылки на страницу с результатами поиска."""
    params = {
        'TendersSearch[text]': text,
        'TendersSearch[created_from]': from_date,
        'TendersSearch[created_to]': to_date,
    }
    return 'https://goszakupki.by/tenders/posted?' + urlencode(params)


async def find_actual_zids(page, url: str):
    """Функция для получения списка актуальных заявок."""
    await page.goto(url, wait_until='domcontentloaded', timeout=30000)
    if '/site/login' in page.url:
        await page.goto('https://goszakupki.by', wait_until='domcontentloaded', timeout=30000)
        await page.goto(url, wait_until='domcontentloaded', timeout=30000)

    try:
        await page.wait_for_selector('#w0 > table > tbody > tr', timeout=15000)
    except Exception as e:
        print(f'[Goszakupki] Не удалось дождаться таблицы на {page.url}: {e}')
        return [], {}

    items = await page.query_selector_all('#w0 > table > tbody > tr')
    actual_zids = []
    prices = {}
    for i in items:
        zid_obj = await i.query_selector('td:nth-child(1)')
        if not zid_obj:
            continue
        zid = (await zid_obj.text_content() or '').strip()
        if zid == 'Ничего не найдено.':
            return [], {}
        price_obj = await i.query_selector('td:nth-child(6)')
        price_str = (await price_obj.text_content() or '-') if price_obj else '-'
        prices[zid] = _parse_price_value(price_str)
        actual_zids.append(zid)
    return actual_zids, prices


async def watchdog_goszakupki(
    from_date: str,
    to_date: str,
    search_keywords: list[str] | None = None,
) -> list[dict]:
    """Функция работы программы."""
    active_keywords = search_keywords if search_keywords is not None else settings.Settings().get_keywords()
    existing_urls = set(_get_existing_urls())
    results: list[dict] = []

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        context = await browser.new_context(user_agent=USER_AGENT, locale='ru-RU')
        page = await context.new_page()

        await page.goto('https://goszakupki.by', wait_until='domcontentloaded', timeout=30000)

        for keyword in active_keywords:
            url = get_url_goszakupki(keyword, from_date, to_date)
            try:
                actual_zids, actual_prices = await find_actual_zids(page, url)
            except Exception as e:
                print(f'[Goszakupki] Ошибка поиска по "{keyword}": {e}')
                continue

            if actual_zids and any(actual_prices[zid] > MIN_PRICE for zid in actual_zids):
                page = await parse_page(page, keyword, existing_urls, results, url)

        await context.close()
        await browser.close()

    return results


def run_programm():
    """Функция запуска парсера."""
    global url_list, list_result
    today, yesterday = settings.Settings().date_date()
    url_list = _get_existing_urls()
    outcome: dict = {'result': [], 'error': None}

    def run_async_code():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            outcome['result'] = loop.run_until_complete(watchdog_goszakupki(yesterday, today))
        except Exception as exc:
            outcome['error'] = exc
        finally:
            loop.close()

    thread = Thread(target=run_async_code)
    thread.start()
    thread.join()

    if outcome['error'] is not None:
        raise outcome['error']

    list_result = outcome['result']
    return list_result
