from unittest.mock import patch

from django.test import TestCase

from .models import (
    Parser,
    ParserDelete,
    ParserIce,
    ParserIceDelete,
    ParserZaku,
    ParserZakuDelete,
)


def _job_status(items):
    return {
        'status': 'completed',
        'is_running': False,
        'items': items,
        'new_saved_items': len(items),
    }


class StatusHidesDeletedJobItemsTests(TestCase):
    """После «Завершить» позиции из памяти задачи не должны возвращаться в /status_*."""

    def test_zaku_status_returns_only_active_urls(self):
        ParserZaku.objects.create(keyword='k', url='https://goszakupki.by/tenders/2')
        ParserZakuDelete.objects.create(url='https://goszakupki.by/tenders/1')
        status = _job_status([
            {'url': 'https://goszakupki.by/tenders/1'},
            {'url': 'https://goszakupki.by/tenders/2'},
        ])
        with patch('main.views.zaku.get_job_status', return_value=status):
            response = self.client.get('/status_zaku/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [item['url'] for item in response.json()['items']],
            ['https://goszakupki.by/tenders/2'],
        )

    def test_butb_status_returns_only_active_ids(self):
        Parser.objects.create(keyword='k', id_purchase='active')
        ParserDelete.objects.create(id_purchase='archived')
        status = _job_status([
            {'id_purchase': 'active'},
            {'id_purchase': 'archived'},
        ])
        with patch('main.views.butb.get_job_status', return_value=status):
            response = self.client.get('/status_butb/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [item['id_purchase'] for item in response.json()['items']],
            ['active'],
        )

    def test_ice_status_returns_only_active_urls(self):
        ParserIce.objects.create(keyword='k', url='https://icetrade.by/tenders/1')
        ParserIceDelete.objects.create(url='https://icetrade.by/tenders/2')
        status = _job_status([
            {'url': 'https://icetrade.by/tenders/1'},
            {'url': 'https://icetrade.by/tenders/2'},
        ])
        with patch('main.views.ice.get_job_status', return_value=status):
            response = self.client.get('/status_ice/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [item['url'] for item in response.json()['items']],
            ['https://icetrade.by/tenders/1'],
        )


class CompleteViewTests(TestCase):
    def test_complete_zaku_archives_existing_item(self):
        url = 'https://goszakupki.by/tenders/1'
        ParserZaku.objects.create(keyword='k', url=url)
        response = self.client.post('/complete_zaku/', {'id_list[]': [url]})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(ParserZaku.objects.filter(url=url).exists())
        self.assertTrue(ParserZakuDelete.objects.filter(url=url).exists())

    def test_complete_zaku_ignores_missing_item_without_500(self):
        response = self.client.post(
            '/complete_zaku/',
            {'id_list[]': ['https://goszakupki.by/tenders/missing']},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(ParserZakuDelete.objects.count(), 0)

    def test_complete_zaku_twice_does_not_duplicate_archive(self):
        url = 'https://goszakupki.by/tenders/1'
        ParserZaku.objects.create(keyword='k', url=url)
        self.client.post('/complete_zaku/', {'id_list[]': [url]})
        response = self.client.post('/complete_zaku/', {'id_list[]': [url]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(ParserZakuDelete.objects.filter(url=url).count(), 1)

    def test_complete_all_zaku_archives_and_clears_table(self):
        urls = ['https://goszakupki.by/tenders/1', 'https://goszakupki.by/tenders/2']
        for url in urls:
            ParserZaku.objects.create(keyword='k', url=url)
        response = self.client.get('/complete_all_zaku/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(ParserZaku.objects.count(), 0)
        self.assertEqual(ParserZakuDelete.objects.count(), 2)
        self.assertEqual(
            set(ParserZakuDelete.objects.values_list('url', flat=True)),
            set(urls),
        )

    def test_complete_butb_archives_existing_item(self):
        Parser.objects.create(keyword='k', id_purchase='123')
        response = self.client.post('/complete_butb/', {'id_list[]': ['123']})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Parser.objects.filter(id_purchase='123').exists())
        self.assertTrue(ParserDelete.objects.filter(id_purchase='123').exists())

    def test_complete_ice_archives_existing_item(self):
        url = 'https://icetrade.by/tenders/1'
        ParserIce.objects.create(keyword='k', url=url)
        response = self.client.post('/complete_ice/', {'id_list[]': [url]})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(ParserIce.objects.filter(url=url).exists())
        self.assertTrue(ParserIceDelete.objects.filter(url=url).exists())
