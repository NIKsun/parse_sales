from contextlib import ExitStack

from bs4 import BeautifulSoup
from django.db import close_old_connections
from playwright.sync_api import Page, sync_playwright

import main.parsers.settings as settings
from main.models import Parser, ParserDelete
from main.parsers.job_base import (
    BaseJobManager,
    apply_headless_ua_cleanup,
    is_truthy_env,
    launch_browser,
    safe_close,
)

REESTR_URL = 'https://zakupki.butb.by/auctions/reestrauctions.html'
VIEW_URL = 'https://zakupki.butb.by/auctions/viewinvitation.html'
MAX_PAGES_PER_KEYWORD = 10

# Module-level state kept for backwards compatibility
id_purchase_list = []
list_of_keywords = []
keywords = settings.Settings().get_keywords()
today, yesterday = settings.Settings().date_date()


def _get_existing_ids() -> set[str]:
    """Возвращает ID закупок, которые уже завершены или уже находятся в активной таблице BUTB."""
    existing = set()
    close_old_connections()
    try:
        existing.update(ParserDelete.objects.values_list('id_purchase', flat=True))
    except Exception as e:
        print(f'[BUTB] Не удалось загрузить ParserDelete: {e}')
    try:
        existing.update(Parser.objects.values_list('id_purchase', flat=True))
    except Exception as e:
        print(f'[BUTB] Не удалось загрузить Parser: {e}')
    return existing


def _extract_span_value(soup: BeautifulSoup, label: str, occurrence: int = 0) -> str | None:
    """Находит текстовое значение следующего span непосредственно после указанного вхождения метки."""
    matches = soup.find_all('span', string=lambda s: isinstance(s, str) and s.strip() == label)
    if not matches or len(matches) <= occurrence:
        return None
    next_span = matches[occurrence].find_next('span')
    if not next_span:
        return None
    val = next_span.get_text(' ', strip=True)
    return val if val else None


def _get_first_result_text(page: Page) -> str:
    return page.evaluate(
        """() => {
            const a = document.querySelector("tbody.ui-datatable-data a[id^='fra:reestrAu:']");
            return a ? a.textContent.trim() : '';
        }"""
    )


def _wait_for_search_results(page: Page, prev_first_text: str) -> None:
    """Ожидает завершения AJAX-обновления таблицы результатов JSF/ICEFaces."""
    try:
        with page.expect_response(
            lambda r: 'reestrauctions.html' in r.url and r.request.method == 'POST',
            timeout=15000,
        ):
            page.get_by_role('button', name='Искать').click()
    except Exception:
        # Если запрос завершился до перехвата или без отдельного POST
        pass

    try:
        page.wait_for_function(
            """(prevFirst) => {
                const links = document.querySelectorAll("tbody.ui-datatable-data a[id^='fra:reestrAu:']");
                if (links.length === 0) return true;
                return links[0].textContent.trim() !== prevFirst;
            }""",
            arg=prev_first_text,
            timeout=10000,
        )
    except Exception:
        pass

    page.wait_for_timeout(500)


def _check_page(page: Page, skip_ids: set[str], seen_ids: set[str]) -> tuple[list, bool]:
    """Проверяет текущую страницу таблицы BUTB и возвращает (links, has_next_page)."""
    html_content = page.content()
    soup = BeautifulSoup(html_content, 'html.parser')
    tbody = soup.select_one('.ui-datatable-data.ui-widget-content')
    if tbody is None:
        return [], False

    a_href_page_find = tbody.find_all('a')
    tr_find_all = tbody.find_all('tr')

    filtered_links = []
    for tr, a in zip(tr_find_all, a_href_page_find):
        tds = tr.find_all('td')
        if tds:
            row_id = tds[0].get_text(' ', strip=True).split()[0].replace('-', '')
            if row_id in skip_ids or row_id in seen_ids:
                continue
        filtered_links.append(a)

    next_btn = soup.select_one('.ui-paginator-next')
    has_next = bool(next_btn and 'ui-state-disabled' not in (next_btn.get('class') or []))

    return filtered_links, has_next


def _parse_a_href(page: Page) -> list | None:
    """Парсит карточку закупки BUTB."""
    html_content = page.content()
    soup = BeautifulSoup(html_content, 'html.parser')

    try:
        register_text = _extract_span_value(soup, 'Регистрационный номер')
        if not register_text:
            return None

        # Первое вхождение — оператор (БУТБ), второе — заказчик
        name_company_text = (
            _extract_span_value(soup, 'Полное наименование', occurrence=1)
            or _extract_span_value(soup, 'Полное наименование', occurrence=0)
            or 'Не найдено'
        )

        date_text = (
            _extract_span_value(soup, 'Дата размещения приглашения')
            or _extract_span_value(soup, 'Дата размещения заявки на покупку')
            or _extract_span_value(soup, 'Дата размещения')
            or 'no'
        )

        name_purchase_text = (
            _extract_span_value(soup, 'Наименование закупки')
            or _extract_span_value(soup, 'Наименование процедуры')
            or 'Не найдено'
        )

        # На BUTB в части шаблонов встречается латинская "c" вместо кириллической "с"
        price_text = None
        for price_label in (
            'Предельная cтоимость закупки',
            'Предельная стоимость закупки',
            'Ориентировочная cтоимость закупки',
            'Ориентировочная стоимость закупки',
        ):
            price_text = _extract_span_value(soup, price_label)
            if price_text:
                break
        if not price_text:
            price_text = 'Не указана'
        else:
            price_text = price_text.replace('\xa0', '').replace('\\xa', '')

        # Первое вхождение УНП — оператор (БУТБ), второе — заказчик
        payer_account_num_text = (
            _extract_span_value(soup, 'УНП', occurrence=1)
            or _extract_span_value(soup, 'УНП', occurrence=0)
            or 'Не найдено'
        )

        return [
            register_text,
            name_company_text,
            date_text,
            name_purchase_text,
            price_text,
            payer_account_num_text,
            'No',
        ]
    except Exception as e:
        print(f'[BUTB] Ошибка парсинга карточки {page.url}: {e}')
        return None


def _step(page: Page, keyword: str, date_from: str, date_to: str) -> str:
    """Открывает реестр закупок BUTB и выполняет поиск по ключевому слову и диапазону дат."""
    page.goto(REESTR_URL, wait_until='domcontentloaded', timeout=30000)
    try:
        page.wait_for_selector("tbody.ui-datatable-data a[id^='fra:reestrAu:']", state='attached', timeout=15000)
    except Exception:
        pass

    prev_first = _get_first_result_text(page)

    expand_link = page.get_by_role('link', name='Раскрыть форму поиска')
    if expand_link.count() and expand_link.is_visible():
        expand_link.click()

    page.wait_for_selector('text="УНП заказчика (организатора)"', state='attached', timeout=15000)
    html_content = page.content()
    soup = BeautifulSoup(html_content, 'html.parser')
    subject_span = soup.find(lambda tag: tag.name == 'span' and tag.text == 'Предмет закупки')
    if subject_span is None or subject_span.find_parent('span') is None:
        raise RuntimeError('Не найдено поле «Предмет закупки» на странице BUTB.')
    input_name = subject_span.find_parent('span').find_all('input')[0].attrs['name']

    subject_input = page.locator(f'input[name="{input_name}"]')
    subject_input.click()
    subject_input.fill(keyword)

    date1 = page.locator('input[name="fra\\:date1"]')
    date1.click()
    date1.fill(date_from)

    date2 = page.locator('input[name="fra\\:date2"]')
    date2.click()
    date2.fill(date_to)

    _wait_for_search_results(page, prev_first)
    return _get_first_result_text(page)


class ButbJobManager(BaseJobManager):
    """Управляет фоновой задачей парсинга BUTB, прогрессом и отменой."""

    provider_name = 'BUTB'

    def _save_item_incrementally(self, keyword: str, list_element: list) -> bool:
        """Сохраняет новую закупку BUTB в SQLite сразу при обнаружении."""
        close_old_connections()
        try:
            reg_id = list_element[0]
            if ParserDelete.objects.filter(id_purchase=reg_id).exists():
                return False
            if Parser.objects.filter(id_purchase=reg_id).exists():
                return False

            Parser.objects.create(
                keyword=keyword,
                id_purchase=reg_id,
                name_company=list_element[1],
                date=list_element[2],
                name_purchase=list_element[3],
                price=list_element[4],
                payer_number=list_element[5],
                location=list_element[6],
                forecast='Нету',
            )

            self._append_saved_item({
                'keyword': keyword,
                'id_purchase': reg_id,
                'name_company': list_element[1],
                'name_purchase': list_element[3],
                'date': list_element[2],
                'price': list_element[4],
                'payer_number': list_element[5],
                'location': list_element[6],
                'forecast': 'Нету',
            })
            return True
        except Exception as e:
            print(f'[BUTB] Ошибка сохранения в БД: {e}')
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
        global id_purchase_list, list_of_keywords

        skip_ids = _get_existing_ids()
        id_purchase_list = list(skip_ids)
        seen_ids: set[str] = set()
        keyword_results: list[dict[str, list]] = []
        total_kw = len(active_keywords)

        self._update(
            total_keywords=total_kw,
            stage='Запуск браузера и открытие zakupki.butb.by...',
        )

        with sync_playwright() as playwright:
            with ExitStack() as stack:
                browser, channel = launch_browser(playwright, headless=headless, log_prefix='[BUTB]')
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
                    apply_headless_ua_cleanup(context, page, log_prefix='[BUTB]')

                print(
                    f'[BUTB] Старт фоновой задачи: браузер={channel}, '
                    f'ключевых слов={total_kw}, период={date_from}..{date_to}'
                )

                for kw_idx, keyword in enumerate(active_keywords):
                    if self.is_cancelled():
                        list_of_keywords = keyword_results
                        self._finalize('cancelled', results, 'Задача остановлена пользователем.')
                        return

                    kw_start = 1.0 + (kw_idx / max(total_kw, 1)) * 98.0
                    kw_end = 1.0 + ((kw_idx + 1) / max(total_kw, 1)) * 98.0
                    keyword_dict = {keyword: []}

                    self._update(
                        current_keyword=keyword,
                        completed_keywords=kw_idx,
                        progress_percent=kw_start,
                        stage=f'Поиск на сервере ({kw_idx + 1}/{total_kw}): «{keyword}»',
                    )

                    try:
                        current_first = _step(page, keyword, date_from, date_to)

                        for page_num in range(MAX_PAGES_PER_KEYWORD):
                            if self.is_cancelled():
                                list_of_keywords = keyword_results
                                self._finalize('cancelled', results, 'Задача остановлена пользователем.')
                                return

                            a_href_page_find, has_next = _check_page(page, skip_ids, seen_ids)
                            if not a_href_page_find:
                                break

                            is_last_page = (not has_next) or (page_num + 1 >= MAX_PAGES_PER_KEYWORD)
                            with self._lock:
                                page_base = max(self._state['progress_percent'], kw_start)
                            page_target = (
                                kw_start + 0.85 * (kw_end - kw_start)
                                if is_last_page
                                else min(kw_start + 0.80 * (kw_end - kw_start), page_base + len(a_href_page_find) * 1.1)
                            )

                            for idx, a_href in enumerate(a_href_page_find):
                                if self.is_cancelled():
                                    list_of_keywords = keyword_results
                                    self._finalize('cancelled', results, 'Задача остановлена пользователем.')
                                    return

                                raw_id = (a_href.get('id') or '').replace('\u0000', '')
                                if not raw_id:
                                    continue

                                locator = page.locator(f'[id="{raw_id}"]')
                                if locator.count() == 0:
                                    continue

                                frac = (idx + 0.5) / len(a_href_page_find)
                                card_pct = page_base + frac * max(0.0, page_target - page_base)
                                with self._lock:
                                    next_processed = self._state['processed_urls'] + 1

                                self._update(
                                    current_keyword=keyword,
                                    processed_urls=next_processed,
                                    progress_percent=card_pct,
                                    stage=f'«{keyword}»: стр. {page_num + 1}, карточка {idx + 1}/{len(a_href_page_find)}',
                                )

                                try:
                                    locator.click()
                                    page.wait_for_url(VIEW_URL, timeout=15000)
                                    page.wait_for_timeout(300)
                                    list_element = _parse_a_href(page)

                                    if list_element:
                                        reg_id = list_element[0]
                                        if reg_id not in seen_ids and reg_id not in skip_ids:
                                            seen_ids.add(reg_id)
                                            keyword_dict[keyword].append(list_element)
                                            results.append({'keyword': keyword, 'item': list_element})
                                            saved = self._save_item_incrementally(keyword, list_element)
                                            with self._lock:
                                                saved_total = self._state['new_saved_items']
                                            self._update(
                                                found_items=len(results),
                                                stage=(
                                                    f'«{keyword}»: найдена и сохранена закупка ({saved_total})'
                                                    if saved
                                                    else f'«{keyword}»: обработана карточка {idx + 1}/{len(a_href_page_find)}'
                                                ),
                                            )
                                except Exception as e:
                                    print(f'[BUTB] Ошибка перехода по ссылке {raw_id}: {e}')

                                if self.is_cancelled():
                                    list_of_keywords = keyword_results
                                    self._finalize('cancelled', results, 'Задача остановлена пользователем.')
                                    return

                                # Возврат назад сохраняет результаты поиска в JSF-сессии
                                try:
                                    page.go_back(wait_until='domcontentloaded', timeout=15000)
                                    page.wait_for_timeout(500)
                                    first_after_back = _get_first_result_text(page)
                                    if not first_after_back or first_after_back != current_first:
                                        current_first = _step(page, keyword, date_from, date_to)
                                except Exception:
                                    current_first = _step(page, keyword, date_from, date_to)

                            if is_last_page:
                                break

                            # Переход на следующую страницу пагинатора
                            next_locator = page.locator('.ui-paginator-next:not(.ui-state-disabled)')
                            if next_locator.count() == 0:
                                break
                            prev_first = current_first
                            try:
                                with page.expect_response(
                                    lambda r: 'reestrauctions.html' in r.url and r.request.method == 'POST',
                                    timeout=15000,
                                ):
                                    next_locator.click()
                            except Exception:
                                try:
                                    next_locator.click()
                                except Exception:
                                    break
                            try:
                                page.wait_for_function(
                                    """(prevFirst) => {
                                        const a = document.querySelector("tbody.ui-datatable-data a[id^='fra:reestrAu:']");
                                        return !a || a.textContent.trim() !== prevFirst;
                                    }""",
                                    arg=prev_first,
                                    timeout=10000,
                                )
                            except Exception:
                                pass
                            page.wait_for_timeout(500)
                            current_first = _get_first_result_text(page)
                    except Exception as e:
                        print(f'[BUTB] Ошибка при обработке ключевого слова "{keyword}": {e}')

                    keyword_results.append(keyword_dict)
                    self._update(
                        completed_keywords=kw_idx + 1,
                        progress_percent=kw_end,
                    )

                list_of_keywords = keyword_results

        saved_total = self.get_status()['new_saved_items']
        self._finalize(
            'completed',
            results,
            f'Готово: обработано {total_kw} ключевых слов, новых закупок сохранено: {saved_total}.',
        )


job_manager = ButbJobManager()


def start_background_job(
    date_from: str | None = None,
    date_to: str | None = None,
    search_keywords: list[str] | None = None,
    headless: bool | None = None,
) -> tuple[bool, dict]:
    """Запускает фоновый парсинг BUTB и возвращает (started, status)."""
    if date_from is None or date_to is None:
        today_val, yesterday_val = settings.Settings().date_date()
        date_to = date_to or today_val
        date_from = date_from or yesterday_val
    active_headless = is_truthy_env('BUTB_HEADLESS', 'true') if headless is None else headless
    return job_manager.start_job(
        search_keywords=search_keywords,
        date_from=date_from,
        date_to=date_to,
        headless=active_headless,
    )


def get_job_status() -> dict:
    """Возвращает текущее состояние фоновой задачи BUTB."""
    return job_manager.get_status()


def cancel_background_job() -> tuple[bool, dict]:
    """Останавливает текущую фоновую задачу BUTB."""
    return job_manager.cancel_job()


def run_programm():
    """Функция синхронного запуска парсера (совместимость)."""
    global id_purchase_list, list_of_keywords

    today_val, yesterday_val = settings.Settings().date_date()
    id_purchase_list = list(_get_existing_ids())
    started, _ = start_background_job(date_from=yesterday_val, date_to=today_val)
    if started and job_manager._thread is not None:
        job_manager._thread.join()
    return list(list_of_keywords)
