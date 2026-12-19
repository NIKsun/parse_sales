import os
import re
import threading
import time
from datetime import datetime

from django.db import close_old_connections

import main.parsers.settings as settings


def get_repo_root() -> str:
    return os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))


def load_env_file(env_path: str | None = None) -> dict[str, str]:
    """Загружает переменные из .env без перезаписи существующих переменных окружения."""
    path = env_path or os.path.join(get_repo_root(), '.env')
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
        print(f'[Parser] Не удалось прочитать .env: {e}')
    return loaded


def is_truthy_env(name: str, default: str = 'true') -> bool:
    load_env_file()
    raw = os.environ.get(name, default).strip().lower()
    return raw not in ('0', 'false', 'no', 'off')


def launch_browser(playwright, headless: bool = True, log_prefix: str = '[Parser]'):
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
            print(f'{log_prefix} Не удалось запустить браузер ({channel or "chromium"}): {e}')

    raise RuntimeError('Не удалось запустить браузер Playwright (chrome / msedge / chromium).')


def apply_headless_ua_cleanup(context, page, log_prefix: str = '[Parser]') -> None:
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
        print(f'{log_prefix} Не удалось обновить User-Agent metadata: {e}')


def safe_close(resource) -> None:
    if resource is None:
        return
    try:
        resource.close()
    except Exception:
        pass


class BaseJobManager:
    """Базовый менеджер фоновой задачи парсинга с потокобезопасным прогрессом и отменой."""

    provider_name: str = 'Parser'

    def __init__(self):
        self._lock = threading.RLock()
        self._cancel_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._state: dict = self._make_idle_state()

    def _extra_idle_fields(self) -> dict:
        return {}

    def _make_idle_state(self) -> dict:
        state = {
            'status': 'idle',
            'is_running': False,
            'stage': 'Ожидание запуска',
            'current_keyword': '',
            'completed_keywords': 0,
            'total_keywords': 0,
            'processed_urls': 0,
            'found_items': 0,
            'new_saved_items': 0,
            'progress_percent': 0.0,
            'elapsed_seconds': 0,
            'eta_seconds': None,
            'started_at': None,
            'updated_at': None,
            'finished_at': None,
            'warning': None,
            'error': None,
            'items': [],
        }
        state.update(self._extra_idle_fields())
        return state

    def get_status(self) -> dict:
        with self._lock:
            snapshot = dict(self._state)
            snapshot['items'] = list(self._state['items'])
            started_mono = snapshot.pop('_started_mono', None)
            if snapshot['is_running'] and started_mono is not None:
                now = time.monotonic()
                elapsed_float = max(0.0, now - started_mono)
                snapshot['elapsed_seconds'] = int(elapsed_float)
                progress = float(snapshot.get('progress_percent') or 0.0)
                if progress >= 3.0 and elapsed_float >= 2.0 and progress < 100.0:
                    snapshot['eta_seconds'] = int(max(0.0, elapsed_float * (100.0 - progress) / progress))
                else:
                    snapshot['eta_seconds'] = None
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
                fields['elapsed_seconds'] = int(max(0.0, time.monotonic() - started_mono))
            self._state.update(fields)
            self._state['updated_at'] = datetime.now().isoformat(timespec='seconds')

    def start_job(
        self,
        search_keywords: list[str] | None = None,
        **worker_kwargs,
    ) -> tuple[bool, dict]:
        """Запускает фоновую задачу парсинга. Если уже запущена — возвращает текущий статус."""
        with self._lock:
            if self._state['is_running']:
                return False, self.get_status()

            active_keywords = [
                k.strip()
                for k in (search_keywords if search_keywords is not None else settings.Settings().get_keywords())
                if k and k.strip()
            ]

            self._cancel_event.clear()
            now_iso = datetime.now().isoformat(timespec='seconds')
            now_mono = time.monotonic()

            self._state = {
                'status': 'running',
                'is_running': True,
                'stage': f'Запуск браузера для {self.provider_name}...',
                'current_keyword': '',
                'completed_keywords': 0,
                'total_keywords': len(active_keywords),
                'processed_urls': 0,
                'found_items': 0,
                'new_saved_items': 0,
                'progress_percent': 1.0,
                'elapsed_seconds': 0,
                'eta_seconds': None,
                'started_at': now_iso,
                'updated_at': now_iso,
                'finished_at': None,
                'warning': None,
                'error': None,
                'items': [],
                '_started_mono': now_mono,
            }
            self._state.update(self._extra_start_fields())

            self._thread = threading.Thread(
                target=self._thread_entry,
                kwargs={
                    'active_keywords': active_keywords,
                    **worker_kwargs,
                },
                daemon=True,
                name=f'{self.provider_name.lower()}-parser-worker',
            )
            self._thread.start()
            return True, self.get_status()

    def _extra_start_fields(self) -> dict:
        return {}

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

    def _append_saved_item(self, serialized_item: dict) -> None:
        with self._lock:
            self._state['items'].append(serialized_item)
            self._state['new_saved_items'] = len(self._state['items'])
            self._state['updated_at'] = datetime.now().isoformat(timespec='seconds')

    def _finalize(
        self,
        status: str,
        results: list,
        stage: str,
        warning: str | None = None,
        error: str | None = None,
    ) -> None:
        now_iso = datetime.now().isoformat(timespec='seconds')
        self._update(
            status=status,
            is_running=False,
            stage=stage,
            finished_at=now_iso,
            warning=warning,
            error=error,
            completed_keywords=(
                self._state['total_keywords']
                if status == 'completed'
                else self._state['completed_keywords']
            ),
            progress_percent=100.0 if status == 'completed' else self._state['progress_percent'],
            eta_seconds=0 if status == 'completed' else None,
        )
        print(f'[{self.provider_name}] Завершено со статусом "{status}": {stage}')

    def _thread_entry(self, **kwargs) -> None:
        close_old_connections()
        results: list = []
        try:
            self._run_worker(results=results, **kwargs)
        except Exception as exc:
            print(f'[{self.provider_name}] Критическая ошибка фоновой задачи: {exc}')
            self._finalize(
                'error',
                results,
                f'Ошибка выполнения: {exc}',
                error=str(exc),
            )
        finally:
            close_old_connections()

    def _run_worker(self, results: list, active_keywords: list[str], **kwargs) -> None:
        raise NotImplementedError
