from django.shortcuts import render, redirect
import sys
import main.parsers.BUTB.butb as butb
import main.parsers.goszakupki.zaku as zaku
import main.parsers.ice.ice as ice
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from .models import Parser, ParserDelete, ParserZaku, ParserZakuDelete, ParserIce, ParserIceDelete
import uuid


def _filter_job_items_to_active(job_status: dict, key_field: str, active_values) -> dict:
    """Оставляет в статусе фоновой задачи только записи, которые ещё есть в активной таблице.

    После «Завершить»/«Завершить всё» (или удаления) позиции уже удалены из основной
    таблицы, но продолжают лежать в памяти фоновой задачи. Без этой фильтрации
    они снова приходят из /status_* и добавляются в таблицу при поллинге.
    """
    active = set(active_values)
    items = job_status.get('items') or []
    job_status['items'] = [
        item for item in items
        if isinstance(item, dict) and item.get(key_field) in active
    ]
    return job_status


# Create your views here.

@csrf_exempt
def form_data_butb(request):
    """Запускает фоновый парсинг данных с сайта BUTB."""
    started, job = butb.start_background_job()
    return JsonResponse(
        {
            'started': started,
            'job': job,
        },
        safe=False,
    )


def status_butb(request):
    """Возвращает текущий статус и прогресс фонового парсинга BUTB."""
    job_status = butb.get_job_status()
    active_ids = Parser.objects.values_list('id_purchase', flat=True)
    return JsonResponse(
        _filter_job_items_to_active(job_status, 'id_purchase', active_ids),
        safe=False,
    )


@csrf_exempt
def cancel_butb(request):
    """Останавливает текущую фоновую задачу BUTB."""
    cancelled, job = butb.cancel_background_job()
    return JsonResponse(
        {
            'cancelled': cancelled,
            'job': job,
        },
        safe=False,
    )

@csrf_exempt
def delete_butb(request):
    """Функция для удаления записей из таблицы BUTB."""
    if request.method == 'POST':
        list_id = request.POST.getlist('id_list[]')
        for id_item in list_id:
            Parser.objects.filter(id_purchase=id_item).delete()
        table = Parser.objects.all()
        table_for_json = []
        for item in table:

            if ParserDelete.objects.filter(id_purchase=item.id_purchase).exists():
                continue

            table_for_json.append({
                'keyword': item.keyword,
                'id_purchase':  item.id_purchase,
                'name_company':  item.name_company,
                'name_purchase':  item.name_purchase,
                'date':  item.date,
                'price':  item.price,
                'payer_number':  item.payer_number,
                'forecast':  item.forecast,
            })
        context = {
            'parser': table_for_json,
        }
        return JsonResponse(context, safe=False)
    redirect('/')

@csrf_exempt
def delete_all_butb(request):
    """Функция для удаления всех записей из таблицы BUTB."""
    if request.method == 'GET':
        parser_all = Parser.objects.all()
        for item in parser_all:
            item.delete()
        return JsonResponse('ok', safe=False)
    return redirect('/')

def index(request):
    """Функция для отображения главной страницы."""
    parser = Parser.objects.all()
    parser_zaku = ParserZaku.objects.all()
    parser_ice = ParserIce.objects.all()
    context = {
        'parser': parser,
        'parser_zaku': parser_zaku,
        'parser_ice': parser_ice,
    }
    return render(request, 'main/index.html', context)

@csrf_exempt
def complete_butb(request):
    """Функция для завершения парсинга данных с сайта BUTB."""
    if request.method == 'POST':
        list_id = request.POST.getlist('id_list[]')
        list_id = list(filter(None, list_id))
        for id_item in list_id:
            if not Parser.objects.filter(id_purchase=id_item).exists():
                continue
            ParserDelete.objects.get_or_create(id_purchase=id_item)
            Parser.objects.filter(id_purchase=id_item).delete()
        table = Parser.objects.all()
        table_for_json = []
        for item in table:
            table_for_json.append({
                'keyword': item.keyword,
                'id_purchase': item.id_purchase,
                'name_company': item.name_company,
                'name_purchase': item.name_purchase,
                'date': item.date,
                'price': item.price,
                'payer_number': item.payer_number,
                'forecast': item.forecast,
            })
        context = {
            'parser': table_for_json,
        }
        return JsonResponse(context, safe=False)
    redirect('/')


@csrf_exempt
def form_data_zaku(request):
    """Запускает фоновый парсинг данных с сайта goszakupki.by."""
    started, job = zaku.start_background_job()
    return JsonResponse(
        {
            'started': started,
            'job': job,
        },
        safe=False,
    )


def status_zaku(request):
    """Возвращает текущий статус и прогресс фонового парсинга Goszakupki."""
    job_status = zaku.get_job_status()
    active_urls = ParserZaku.objects.values_list('url', flat=True)
    return JsonResponse(
        _filter_job_items_to_active(job_status, 'url', active_urls),
        safe=False,
    )


@csrf_exempt
def cancel_zaku(request):
    """Останавливает текущую фоновую задачу Goszakupki."""
    cancelled, job = zaku.cancel_background_job()
    return JsonResponse(
        {
            'cancelled': cancelled,
            'job': job,
        },
        safe=False,
    )

def delete_all_zaku(request):
    """Функция для удаления всех записей из таблицы zakupki."""
    if request.method == 'GET':
        parser_zaku_all = ParserZaku.objects.all()
        for item in parser_zaku_all:
            item.delete()
        return JsonResponse('ok', safe=False)


@csrf_exempt
def complete_zaku(request):
    """Функция для завершения парсинга данных с сайта zakupki."""
    if request.method == 'POST':
        list_id = request.POST.getlist('id_list[]')
        list_id = list(filter(None, list_id))
        for id_item in list_id:
            if not ParserZaku.objects.filter(url=id_item).exists():
                continue
            ParserZakuDelete.objects.get_or_create(url=id_item)
            ParserZaku.objects.filter(url=id_item).delete()
        table = ParserZaku.objects.all()
        table_for_json = []
        for item in table:
            table_for_json.append({
                'keyword': item.keyword,
                'url': item.url,
                'name_company': item.name_company,
                'payer_number': item.payer_number,
                'main_name_purchase': item.main_name_purchase,
                'name_purchase': item.name_purchase,
                'price': item.price,
                'location': item.location,
                'forecast': item.forecast,
            })
        context = {
            'parser_zaku': table_for_json,
        }
        return JsonResponse(context, safe=False)

@csrf_exempt
def complete_all_zaku(request):
    """Функция для завершения парсинга данных с сайта zakupki."""
    if request.method == 'GET':
        parser_zaku_all = list(ParserZaku.objects.all())
        for item in parser_zaku_all:
            ParserZakuDelete.objects.get_or_create(url=item.url)
            item.delete()
        return JsonResponse('ok', safe=False)

@csrf_exempt
def ai_start_zaku(request):
    """Функция для запуска AI для zakupki."""
    if request.method == 'POST':
        db_zaku = ParserZaku.objects.all()

        from main.ai_assistent.run_zaku import run_programm

        new_db_zaku = run_programm(db_zaku)

        parser_zaku = []

        for element in new_db_zaku:
            if ParserZaku.objects.filter(url=element['url']).exists():
                ParserZaku.objects.filter(url=element['url']).delete()

                ParserZaku.objects.create(
                    keyword=element['keyword'],
                    url=element['url'],
                    name_company=element['name_company'],
                    payer_number=element['payer_number'],
                    main_name_purchase=element['main_name_purchase'],
                    name_purchase=element['name_purchase'],
                    price=element['price'],
                    location=element['location'],
                    forecast=element['forecast'],
                )

                parser_zaku.append({
                    'keyword': element['keyword'],
                    'url': element['url'],
                    'name_company': element['name_company'],
                    'payer_number': element['payer_number'],
                    'main_name_purchase': element['main_name_purchase'],
                    'name_purchase': element['name_purchase'],
                    'price': element['price'],
                    'location': element['location'],
                    'forecast': element['forecast'],
                })

    context = {
            'parser_zaku': parser_zaku,
        }

    return JsonResponse(context, safe=False)


@csrf_exempt
def form_data_ice(request):
    """Запускает фоновый парсинг данных с сайта icetrade.by."""
    search_mode = request.POST.get('search_mode') or None
    target_duration_min = None
    raw_duration = (request.POST.get('target_duration_min') or '').strip()
    if raw_duration != '':
        try:
            target_duration_min = float(raw_duration.replace(',', '.'))
        except ValueError:
            return JsonResponse(
                {
                    'started': False,
                    'error': 'Некорректное значение времени выполнения (введите число минут от 0 до 720).',
                    'job': ice.get_job_status(),
                },
                status=400,
                safe=False,
            )
        if target_duration_min < 0 or target_duration_min > 720:
            return JsonResponse(
                {
                    'started': False,
                    'error': 'Время выполнения должно быть от 0 до 720 минут (0 — без длительных пауз).',
                    'job': ice.get_job_status(),
                },
                status=400,
                safe=False,
            )
    try:
        started, job = ice.start_background_job(
            search_mode=search_mode,
            target_duration_min=target_duration_min,
        )
    except ValueError as e:
        return JsonResponse(
            {
                'started': False,
                'error': str(e),
                'job': ice.get_job_status(),
            },
            status=400,
            safe=False,
        )

    return JsonResponse(
        {
            'started': started,
            'job': job,
        },
        safe=False,
    )


def status_ice(request):
    """Возвращает текущий статус и прогресс фонового парсинга IceTrade."""
    job_status = ice.get_job_status()
    active_urls = ParserIce.objects.values_list('url', flat=True)
    return JsonResponse(
        _filter_job_items_to_active(job_status, 'url', active_urls),
        safe=False,
    )


@csrf_exempt
def cancel_ice(request):
    """Останавливает текущую фоновую задачу IceTrade."""
    cancelled, job = ice.cancel_background_job()
    return JsonResponse(
        {
            'cancelled': cancelled,
            'job': job,
        },
        safe=False,
    )


def delete_all_ice(request):
    """Функция для удаления всех записей из таблицы icetrade."""
    if request.method == 'GET':
        ParserIce.objects.all().delete()
        return JsonResponse('ok', safe=False)


@csrf_exempt
def complete_ice(request):
    """Функция для завершения парсинга данных с сайта icetrade."""
    if request.method == 'POST':
        list_id = request.POST.getlist('id_list[]')
        list_id = list(filter(None, list_id))

        for id_item in list_id:
            queryset = ParserIce.objects.filter(url=id_item)
            if queryset.exists():
                ParserIceDelete.objects.get_or_create(url=id_item)
                queryset.delete()

        table = ParserIce.objects.all()
        table_for_json = []
        for item in table:
            table_for_json.append({
                'keyword': item.keyword,
                'url': item.url,
                'name_company': item.name_company,
                'payer_number': item.payer_number,
                'main_name_purchase': item.main_name_purchase,
                'name_purchase': item.name_purchase,
                'price': item.price,
                'location': item.location,
                'forecast': item.forecast,
            })

        context = {
            'parser_ice': table_for_json,
        }
        return JsonResponse(context, safe=False)


@csrf_exempt
def complete_all_ice(request):
    """Функция для завершения парсинга данных с сайта icetrade."""
    if request.method == 'GET':
        parser_ice_all = list(ParserIce.objects.all())

        # Переносим в удаленные
        for item in parser_ice_all:
            ParserIceDelete.objects.get_or_create(
                url=item.url,
            )

        ParserIce.objects.all().delete()
        return JsonResponse('ok', safe=False)

# @csrf_exempt
# def ai_start_butb(request):
#     """Функция для запуска AI для BUTB."""
#     if request.method == 'POST':
#         db = Parser.objects.all()
#
#         from main.ai_assistent.run_butb import run_programm
#
#         new_db = run_programm(db)
#
#         parser = []
#
#         for element in new_db:
#             if Parser.objects.filter(id_purchase=element['id_purchase']).exists():
#                 Parser.objects.filter(id_purchase=element['id_purchase']).delete()
#
#                 Parser.objects.create(
#                     keyword=element['keyword'],
#                     id_purchase=element['id_purchase'],
#                     name_company=element['name_company'],
#                     payer_number=element['payer_number'],
#                     date=element['date'],
#                     name_purchase=element['name_purchase'],
#                     price=element['price'],
#                     location=element['location'],
#                     forecast=element['forecast'],
#                 )
#
#                 parser.append({
#                     'keyword': element['keyword'],
#                     'id_purchase': element['id_purchase'],
#                     'name_company': element['name_company'],
#                     'payer_number': element['payer_number'],
#                     'date': element['date'],
#                     'name_purchase': element['name_purchase'],
#                     'price': element['price'],
#                     'location': element['location'],
#                     'forecast': element['forecast'],
#                 })
#
#         context = {
#             'parser': parser,
#         }
#
#         return JsonResponse(context, safe=False)

def ai_start_butb(request):
    pass