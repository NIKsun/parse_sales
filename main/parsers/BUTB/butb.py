import asyncio
from threading import Thread

from bs4 import BeautifulSoup
from playwright.async_api import Page, async_playwright

import main.parsers.settings as settings
from main.models import Parser, ParserDelete

USER_AGENT = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) '
    'Chrome/134.0.0.0 Safari/537.36'
)

MAX_PAGES_PER_KEYWORD = 10

# Module-level state kept for backwards compatibility
id_purchase_list = []
list_of_keywords = []
keywords = settings.Settings().get_keywords()
today, yesterday = settings.Settings().date_date()


def _get_existing_ids() -> set[str]:
    """Возвращает ID закупок, которые уже завершены или уже находятся в активной таблице BUTB."""
    existing = set()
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


async def _wait_for_search_results(page: Page, prev_first_text: str):
    """Ожидает завершения AJAX-обновления таблицы результатов JSF/ICEFaces."""
    try:
        async with page.expect_response(
            lambda r: 'reestrauctions.html' in r.url and r.request.method == 'POST',
            timeout=15000,
        ):
            await page.get_by_role('button', name='Искать').click()
    except Exception:
        # Если запрос завершился до перехвата или без отдельного POST
        pass

    try:
        await page.wait_for_function(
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

    await page.wait_for_timeout(500)


async def check_page(page: Page) -> tuple[Page, list, bool]:
    """Проверяет текущую страницу таблицы BUTB и возвращает (page, links, has_next_page)."""
    html_content = await page.content()
    soup = BeautifulSoup(html_content, 'html.parser')
    tbody = soup.find(class_='ui-datatable-data ui-widget-content')
    if tbody is None:
        return page, [], False

    a_href_page_find = tbody.find_all('a')
    tr_find_all = tbody.find_all('tr')

    filtered_links = []
    for tr, a in zip(tr_find_all, a_href_page_find):
        tds = tr.find_all('td')
        if tds:
            row_id = tds[0].get_text(' ', strip=True).split()[0].replace('-', '')
            if row_id in id_purchase_list:
                continue
        filtered_links.append(a)

    next_btn = soup.select_one('.ui-paginator-next')
    has_next = bool(next_btn and 'ui-state-disabled' not in (next_btn.get('class') or []))

    return page, filtered_links, has_next


async def parse_a_href(page: Page) -> tuple[Page, list]:
    """Функция для парсинга карточки закупки BUTB."""
    html_content = await page.content()
    soup = BeautifulSoup(html_content, 'html.parser')

    try:
        register_text = _extract_span_value(soup, 'Регистрационный номер')
        if not register_text:
            return page, []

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

        list_of_objects = [
            register_text,
            name_company_text,
            date_text,
            name_purchase_text,
            price_text,
            payer_account_num_text,
            'No',
        ]
        return page, list_of_objects
    except Exception as e:
        print(f'[BUTB] Ошибка парсинга карточки {page.url}: {e}')
        return page, []


async def step(page: Page, keyword: str, date_from: str, date_to: str) -> tuple[Page, str]:
    """Открывает реестр закупок BUTB и выполняет поиск по ключевому слову и диапазону дат."""
    await page.goto('https://zakupki.butb.by/auctions/reestrauctions.html', wait_until='domcontentloaded', timeout=30000)
    try:
        await page.wait_for_selector("tbody.ui-datatable-data a[id^='fra:reestrAu:']", state='attached', timeout=15000)
    except Exception:
        pass

    prev_first = await page.evaluate(
        """() => {
            const a = document.querySelector("tbody.ui-datatable-data a[id^='fra:reestrAu:']");
            return a ? a.textContent.trim() : '';
        }"""
    )

    expand_link = page.get_by_role('link', name='Раскрыть форму поиска')
    if await expand_link.count() and await expand_link.is_visible():
        await expand_link.click()

    await page.wait_for_selector('text="УНП заказчика (организатора)"', state='attached', timeout=15000)
    html_content = await page.content()
    soup = BeautifulSoup(html_content, 'html.parser')
    subject_span = soup.find(lambda tag: tag.name == 'span' and tag.text == 'Предмет закупки')
    input_name = subject_span.find_parent('span').find_all('input')[0].attrs['name']

    subject_input = page.locator(f'input[name="{input_name}"]')
    await subject_input.click()
    await subject_input.fill(keyword)

    date1 = page.locator('input[name="fra\\:date1"]')
    await date1.click()
    await date1.fill(date_from)

    date2 = page.locator('input[name="fra\\:date2"]')
    await date2.click()
    await date2.fill(date_to)

    await _wait_for_search_results(page, prev_first)
    new_first = await page.evaluate(
        """() => {
            const a = document.querySelector("tbody.ui-datatable-data a[id^='fra:reestrAu:']");
            return a ? a.textContent.trim() : '';
        }"""
    )
    return page, new_first


async def run(
    search_keywords: list[str] | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
) -> list[dict[str, list]]:
    """Функция парсинга BUTB в одном экземпляре Chromium."""
    global id_purchase_list, list_of_keywords

    active_keywords = search_keywords if search_keywords is not None else settings.Settings().get_keywords()
    if date_from is None or date_to is None:
        today_val, yesterday_val = settings.Settings().date_date()
        date_to = date_to or today_val
        date_from = date_from or yesterday_val

    skip_ids = _get_existing_ids()
    id_purchase_list = list(skip_ids)
    seen_ids: set[str] = set()
    result = []

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        context = await browser.new_context(user_agent=USER_AGENT, locale='ru-RU')
        page = await context.new_page()

        for keyword in active_keywords:
            keyword_dict = {keyword: []}
            try:
                page, current_first = await step(page, keyword, date_from, date_to)

                for _page_num in range(MAX_PAGES_PER_KEYWORD):
                    page, a_href_page_find, has_next = await check_page(page)
                    if not a_href_page_find:
                        break

                    for idx, a_href in enumerate(a_href_page_find):
                        element_id = a_href.get('id', '').replace(':', '\\:').replace('\u0000', '')
                        if not element_id:
                            continue

                        locator = page.locator(f'#{element_id}')
                        if await locator.count() == 0:
                            continue

                        try:
                            await locator.click()
                            await page.wait_for_url('https://zakupki.butb.by/auctions/viewinvitation.html', timeout=15000)
                            await page.wait_for_timeout(300)
                            page, list_element = await parse_a_href(page)

                            if list_element:
                                reg_id = list_element[0]
                                if reg_id not in seen_ids and reg_id not in skip_ids:
                                    seen_ids.add(reg_id)
                                    keyword_dict[keyword].append(list_element)
                                    print(list_element)
                                    print(keyword)
                        except Exception as e:
                            print(f'[BUTB] Ошибка перехода по ссылке {a_href.get("id")}: {e}')

                        # Возврат назад сохраняет результаты поиска в JSF-сессии
                        try:
                            await page.go_back(wait_until='domcontentloaded', timeout=15000)
                            await page.wait_for_timeout(500)
                            first_after_back = await page.evaluate(
                                """() => {
                                    const a = document.querySelector("tbody.ui-datatable-data a[id^='fra:reestrAu:']");
                                    return a ? a.textContent.trim() : '';
                                }"""
                            )
                            if not first_after_back or first_after_back != current_first:
                                page, current_first = await step(page, keyword, date_from, date_to)
                        except Exception:
                            page, current_first = await step(page, keyword, date_from, date_to)

                    if not has_next:
                        break

                    # Переход на следующую страницу пагинатора
                    next_locator = page.locator('.ui-paginator-next:not(.ui-state-disabled)')
                    if await next_locator.count() == 0:
                        break
                    prev_first = current_first
                    try:
                        async with page.expect_response(
                            lambda r: 'reestrauctions.html' in r.url and r.request.method == 'POST',
                            timeout=15000,
                        ):
                            await next_locator.click()
                    except Exception:
                        await next_locator.click()
                    try:
                        await page.wait_for_function(
                            """(prevFirst) => {
                                const a = document.querySelector("tbody.ui-datatable-data a[id^='fra:reestrAu:']");
                                return !a || a.textContent.trim() !== prevFirst;
                            }""",
                            arg=prev_first,
                            timeout=10000,
                        )
                    except Exception:
                        pass
                    await page.wait_for_timeout(500)
                    current_first = await page.evaluate(
                        """() => {
                            const a = document.querySelector("tbody.ui-datatable-data a[id^='fra:reestrAu:']");
                            return a ? a.textContent.trim() : '';
                        }"""
                    )
            except Exception as e:
                print(f'[BUTB] Ошибка при обработке ключевого слова "{keyword}": {e}')

            result.append(keyword_dict)

        await context.close()
        await browser.close()

    list_of_keywords = result
    return result


def run_programm():
    """Функция запуска парсера."""
    global id_purchase_list, list_of_keywords

    today_val, yesterday_val = settings.Settings().date_date()
    id_purchase_list = list(_get_existing_ids())
    outcome: dict = {'result': [], 'error': None}

    def run_async_code():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            outcome['result'] = loop.run_until_complete(
                run(date_from=yesterday_val, date_to=today_val)
            )
        except Exception as exc:
            outcome['error'] = exc
        finally:
            loop.close()

    thread = Thread(target=run_async_code)
    thread.start()
    thread.join()

    if outcome['error'] is not None:
        raise outcome['error']

    list_of_keywords = outcome['result']
    return list_of_keywords
