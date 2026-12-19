from contextlib import ExitStack
from urllib.parse import urlencode

from bs4 import BeautifulSoup
from django.db import close_old_connections
from playwright.sync_api import sync_playwright

import main.parsers.settings as settings
from main.models import ParserZaku, ParserZakuDelete
from main.parsers.job_base import (
    BaseJobManager,
    apply_headless_ua_cleanup,
    is_truthy_env,
    launch_browser,
    safe_close,
)

list_result = []
url_list = []

MIN_PRICE = 5000
MIN_PRICE_PAGE = 1000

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
    tables = soup.select('table.table.table-striped')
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
    tables = soup.select('table.table.table-striped')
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


def _form_main_name_purchase(soup: BeautifulSoup) -> str:
    """Извлекает название закупки со страницы карточки."""
    exact = _extract_striped_field(soup, PURCHASE_TITLE_LABELS)
    if exact:
        return exact

    fallback = _extract_striped_field_contains(soup, 'Название')
    if fallback:
        return fallback

    return 'Не найдено'


def _get_existing_urls() -> set[str]:
    """Возвращает список URL, которые уже обработаны или уже находятся в активной таблице."""
    existing = set()
    close_old_connections()
    try:
        existing.update(ParserZakuDelete.objects.values_list('url', flat=True))
    except Exception as e:
        print(f'[Goszakupki] Не удалось загрузить ParserZakuDelete: {e}')
    try:
        existing.update(ParserZaku.objects.values_list('url', flat=True))
    except Exception as e:
        print(f'[Goszakupki] Не удалось загрузить ParserZaku: {e}')
    return existing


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


def get_url_goszakupki(text: str, from_date: str, to_date: str) -> str:
    """Функция для получения ссылки на страницу с результатами поиска."""
    params = {
        'TendersSearch[text]': text,
        'TendersSearch[created_from]': from_date,
        'TendersSearch[created_to]': to_date,
    }
    return 'https://goszakupki.by/tenders/posted?' + urlencode(params)


def _goto_with_login_retry(page, url: str) -> None:
    page.goto(url, wait_until='domcontentloaded', timeout=30000)
    if '/site/login' in page.url:
        page.goto('https://goszakupki.by', wait_until='domcontentloaded', timeout=30000)
        page.goto(url, wait_until='domcontentloaded', timeout=30000)


def _parse_url(page, url: str, keyword: str, fallback_price: str = 'Не указана') -> dict | None:
    """Парсит страницу отдельной закупки Goszakupki."""
    full_url = 'https://goszakupki.by' + url if url.startswith('/') else url

    try:
        _goto_with_login_retry(page, full_url)

        html_content = page.content()
        soup = BeautifulSoup(html_content, 'html.parser')

        if soup.find(class_='site-error') is not None:
            return None

        name_company = _extract_striped_field(soup, COMPANY_NAME_LABELS) or 'Не найдено'
        payer_number = _extract_striped_field(soup, PAYER_NUMBER_LABELS) or 'Не найдено'
        main_name_purchase = _form_main_name_purchase(soup)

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


def _extract_search_matches(page) -> tuple[bool, list[tuple[str, str]]]:
    """Читает таблицу выдачи поиска.
    Возвращает (есть_ли_хотя_бы_одна_цена_выше_MIN_PRICE, [(href, raw_price), ...]).
    """
    try:
        page.wait_for_selector('#w0 > table > tbody > tr', timeout=15000)
    except Exception as e:
        print(f'[Goszakupki] Не удалось дождаться таблицы на {page.url}: {e}')
        return False, []

    rows = page.query_selector_all('#w0 > table > tbody > tr')
    has_above_min = False
    for row in rows:
        zid_obj = row.query_selector('td:nth-child(1)')
        if not zid_obj:
            continue
        zid = (zid_obj.text_content() or '').strip()
        if zid == 'Ничего не найдено.':
            return False, []
        price_obj = row.query_selector('td:nth-child(6)')
        price_str = (price_obj.text_content() or '-') if price_obj else '-'
        if _parse_price_value(price_str) > MIN_PRICE:
            has_above_min = True

    if not has_above_min:
        return False, []

    html_content = page.content()
    soup = BeautifulSoup(html_content, 'html.parser')
    tr_all = soup.select('#w0 table > tbody tr') or soup.select('table > tbody tr')
    candidates: list[tuple[str, str]] = []
    for tr in tr_all:
        tds = tr.select('td')
        raw_price = tds[5].text.strip() if len(tds) > 5 else '-'
        if _parse_price_value(raw_price) < MIN_PRICE_PAGE:
            continue
        a_href = tr.find('a', href=True)
        if not a_href:
            continue
        candidates.append((a_href['href'], raw_price))

    return True, candidates


class ZakuJobManager(BaseJobManager):
    """Управляет фоновой задачей парсинга Goszakupki, прогрессом и отменой."""

    provider_name = 'Goszakupki'

    def _save_item_incrementally(self, item: dict) -> bool:
        """Сохраняет новую закупку Goszakupki в SQLite сразу при обнаружении."""
        close_old_connections()
        try:
            url = item['url_purchase']
            if ParserZakuDelete.objects.filter(url=url).exists():
                return False
            if ParserZaku.objects.filter(url=url).exists():
                return False

            ParserZaku.objects.create(
                keyword=item['keyword'],
                url=url,
                name_company=item['name_company'],
                payer_number=item['payer_number'],
                main_name_purchase=item['main_name_purchase'],
                name_purchase=item['name_purchase'],
                price=item['price'],
                location=item['location'],
                forecast='Нету',
            )

            self._append_saved_item({
                'keyword': item['keyword'],
                'url': url,
                'name_company': item['name_company'],
                'payer_number': item['payer_number'],
                'main_name_purchase': item['main_name_purchase'],
                'name_purchase': item['name_purchase'],
                'price': item['price'],
                'location': item['location'],
                'forecast': 'Нету',
            })
            return True
        except Exception as e:
            print(f'[Goszakupki] Ошибка сохранения в БД ({item.get("url_purchase")}): {e}')
            return False
        finally:
            close_old_connections()

    def _run_worker(
        self,
        results: list,
        active_keywords: list[str],
        date_from: str,
        date_to: str,
        headless: bool = True,
        **kwargs,
    ) -> None:
        global list_result, url_list

        skip_urls = _get_existing_urls()
        url_list = list(skip_urls)
        seen_urls: set[str] = set()
        total_kw = len(active_keywords)

        self._update(
            total_keywords=total_kw,
            stage='Запуск браузера и прогрев сессии goszakupki.by...',
        )

        with sync_playwright() as playwright:
            with ExitStack() as stack:
                browser, channel = launch_browser(playwright, headless=headless, log_prefix='[Goszakupki]')
                stack.callback(safe_close, browser)
                context = browser.new_context(
                    locale='ru-RU',
                    timezone_id='Europe/Minsk',
                    viewport={'width': 1366, 'height': 768},
                )
                stack.callback(safe_close, context)
                context.add_init_script(
                    "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
                )
                page = context.new_page()
                if headless:
                    apply_headless_ua_cleanup(context, page, log_prefix='[Goszakupki]')

                print(
                    f'[Goszakupki] Старт фоновой задачи: браузер={channel}, '
                    f'ключевых слов={total_kw}, период={date_from}..{date_to}'
                )

                _goto_with_login_retry(page, 'https://goszakupki.by')

                for kw_idx, keyword in enumerate(active_keywords):
                    if self.is_cancelled():
                        list_result = results
                        self._finalize('cancelled', results, 'Задача остановлена пользователем.')
                        return

                    kw_start = 1.0 + (kw_idx / max(total_kw, 1)) * 98.0
                    kw_end = 1.0 + ((kw_idx + 1) / max(total_kw, 1)) * 98.0

                    self._update(
                        current_keyword=keyword,
                        completed_keywords=kw_idx,
                        progress_percent=kw_start,
                        stage=f'Поиск на сервере ({kw_idx + 1}/{total_kw}): «{keyword}»',
                    )

                    search_url = get_url_goszakupki(keyword, date_from, date_to)
                    try:
                        _goto_with_login_retry(page, search_url)
                        if self.is_cancelled():
                            list_result = results
                            self._finalize('cancelled', results, 'Задача остановлена пользователем.')
                            return

                        _, candidates = _extract_search_matches(page)
                        detail_queue: list[tuple[str, str]] = []
                        for a_url, raw_price in candidates:
                            full_url = 'https://goszakupki.by' + a_url if a_url.startswith('/') else a_url
                            if full_url in skip_urls or full_url in seen_urls:
                                continue
                            seen_urls.add(full_url)
                            detail_queue.append((a_url, raw_price))

                        total_cards = len(detail_queue)
                        for idx, (a_url, raw_price) in enumerate(detail_queue):
                            if self.is_cancelled():
                                list_result = results
                                self._finalize('cancelled', results, 'Задача остановлена пользователем.')
                                return

                            frac = (idx + 0.5) / total_cards
                            card_pct = kw_start + frac * 0.85 * (kw_end - kw_start)
                            with self._lock:
                                next_processed = self._state['processed_urls'] + 1

                            self._update(
                                current_keyword=keyword,
                                processed_urls=next_processed,
                                progress_percent=card_pct,
                                stage=f'«{keyword}»: загрузка карточки {idx + 1}/{total_cards}',
                            )

                            item = _parse_url(page, a_url, keyword, fallback_price=raw_price)
                            if item:
                                results.append(item)
                                saved = self._save_item_incrementally(item)
                                with self._lock:
                                    saved_total = self._state['new_saved_items']
                                self._update(
                                    found_items=len(results),
                                    stage=(
                                        f'«{keyword}»: найдена и сохранена закупка ({saved_total})'
                                        if saved
                                        else f'«{keyword}»: обработана карточка {idx + 1}/{total_cards}'
                                    ),
                                )
                    except Exception as e:
                        print(f'[Goszakupki] Ошибка поиска по "{keyword}": {e}')

                    self._update(
                        completed_keywords=kw_idx + 1,
                        progress_percent=kw_end,
                    )

                list_result = results

        saved_total = self.get_status()['new_saved_items']
        self._finalize(
            'completed',
            results,
            f'Готово: обработано {total_kw} ключевых слов, новых закупок сохранено: {saved_total}.',
        )


job_manager = ZakuJobManager()


def start_background_job(
    date_from: str | None = None,
    date_to: str | None = None,
    search_keywords: list[str] | None = None,
    headless: bool | None = None,
) -> tuple[bool, dict]:
    """Запускает фоновый парсинг Goszakupki и возвращает (started, status)."""
    if date_from is None or date_to is None:
        today_val, yesterday_val = settings.Settings().date_date()
        date_to = date_to or today_val
        date_from = date_from or yesterday_val
    active_headless = is_truthy_env('GOSZAKUPKI_HEADLESS', 'true') if headless is None else headless
    return job_manager.start_job(
        search_keywords=search_keywords,
        date_from=date_from,
        date_to=date_to,
        headless=active_headless,
    )


def get_job_status() -> dict:
    """Возвращает текущее состояние фоновой задачи Goszakupki."""
    return job_manager.get_status()


def cancel_background_job() -> tuple[bool, dict]:
    """Останавливает текущую фоновую задачу Goszakupki."""
    return job_manager.cancel_job()


def run_programm():
    """Функция синхронного запуска парсера (совместимость)."""
    global url_list, list_result
    today_val, yesterday_val = settings.Settings().date_date()
    url_list = list(_get_existing_urls())
    started, _ = start_background_job(date_from=yesterday_val, date_to=today_val)
    if started and job_manager._thread is not None:
        job_manager._thread.join()
    return list(list_result)
