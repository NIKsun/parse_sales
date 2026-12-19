"""Логирование в файл: при каждом запуске сервера создаётся новый файл в logs/.

В лог-файл попадает всё, что сервер печатает в консоль (print() парсеров, сообщения
manage.py), и записи логгеров Django (запросы runserver, ошибки с traceback). Каждая
строка получает метку времени и имя потока — по ним видно, на чём остановилась задача.
"""
import logging
import os
import re
import sys
import threading
from datetime import datetime
from pathlib import Path

LOG_DIR_NAME = 'logs'
# Переменная окружения хранит путь к лог-файлу текущего запуска: её наследует дочерний
# процесс автоперезагрузки runserver и дописывает в тот же файл вместо создания нового.
LOG_FILE_ENV = 'FATHER_HELP_LOG_FILE'
# Логгер, в который зеркало вывода отправляет строки print().
PRINT_LOGGER_NAME = 'print'

LOG_FORMAT = '{asctime} {levelname:<7} [{name}] {threadName}: {message}'
LOG_DATE_FORMAT = '%Y-%m-%d %H:%M:%S'

# Цветовые ANSI-коды и служебные метки Django — в файл пишем чистый текст
_ansi_re = re.compile(r'\x1b\[[0-9;?]*[ -/]*[@-~]|\x01|\x02')

_original_stderr = None
_current_log_file: Path | None = None


class _MirrorStream:
    """Обёртка над stdout/stderr: в исходный поток пишет текст как есть, а готовые строки дублирует в лог-файл."""

    def __init__(self, stream):
        self._stream = stream
        self._buffer = ''
        self._lock = threading.RLock()
        self._logger = logging.getLogger(PRINT_LOGGER_NAME)
        self._local = threading.local()

    def __getattr__(self, name):
        # encoding, errors, isatty, fileno и прочее берём у исходного потока
        if name.startswith('_'):
            raise AttributeError(name)
        return getattr(self._stream, name)

    def write(self, text):
        with self._lock:
            self._write(text)
            self._buffer += text
            while True:
                line, sep, rest = self._buffer.partition('\n')
                if not sep:
                    break
                self._buffer = rest
                self._log_line(line)

    def flush(self):
        # Строка без завершающего перевода тоже попадает в лог
        with self._lock:
            if self._buffer:
                line, self._buffer = self._buffer, ''
                self._log_line(line)
        try:
            self._stream.flush()
        except Exception:
            pass

    def _log_line(self, line):
        if not line.strip():
            return
        # Логгер может сам писать в этот поток — повторный вход не журналируем, чтобы не зациклиться
        if getattr(self._local, 'busy', False):
            return
        self._local.busy = True
        try:
            self._logger.info(_ansi_re.sub('', line.rstrip()))
        except Exception:
            pass
        finally:
            self._local.busy = False

    def _write(self, text):
        # Консоль может быть закрыта или не поддерживать символ — лог-файл важнее, ошибку глушим
        try:
            self._stream.write(text)
        except Exception:
            pass


def _is_server_launch() -> bool:
    return 'runserver' in sys.argv[1:]


def resolve_log_file(base_dir: Path) -> Path | None:
    """Возвращает путь к лог-файлу текущего запуска сервера (None — если процесс не серверный)."""
    global _current_log_file
    if _current_log_file is not None:
        return _current_log_file

    current = os.environ.get(LOG_FILE_ENV, '').strip()
    if current:
        log_file = Path(current)
        if not log_file.is_absolute():
            log_file = base_dir / log_file
    elif _is_server_launch():
        log_file = base_dir / LOG_DIR_NAME / f'father_help_{datetime.now():%Y-%m-%d_%H-%M-%S}.log'
        os.environ[LOG_FILE_ENV] = str(log_file)
    else:
        return None

    log_file.parent.mkdir(parents=True, exist_ok=True)
    _current_log_file = log_file
    return log_file


def build_logging(log_file: Path | None) -> dict:
    """Собирает словарь LOGGING: консоль и, для сервера, текущий лог-файл."""
    targets = ['console']
    handlers = {
        'console': {
            'class': 'logging.StreamHandler',
            # Исходный stderr: sys.stderr подменён зеркалом, иначе записи задублировались бы в файле
            'stream': _original_stderr if _original_stderr is not None else sys.stderr,
            'formatter': 'default',
        },
    }
    if log_file is not None:
        handlers['file'] = {
            'class': 'logging.FileHandler',
            'filename': str(log_file),
            'encoding': 'utf-8',
            'errors': 'backslashreplace',
            'formatter': 'default',
        }
        targets.append('file')

    return {
        'version': 1,
        'disable_existing_loggers': False,
        'formatters': {
            'default': {'format': LOG_FORMAT, 'style': '{', 'datefmt': LOG_DATE_FORMAT},
        },
        'handlers': handlers,
        'root': {'handlers': targets, 'level': 'INFO'},
        'loggers': {
            'django': {'handlers': targets, 'level': 'INFO', 'propagate': False},
            'django.server': {'handlers': targets, 'level': 'INFO', 'propagate': False},
            # Строки print() уже выведены в консоль зеркалом — их пишем только в файл
            PRINT_LOGGER_NAME: {
                'handlers': ['file'] if log_file is not None else [],
                'level': 'INFO',
                'propagate': False,
            },
        },
    }


def configure(base_dir: Path) -> dict:
    """Вызывается из settings.py: выбирает лог-файл запуска, включает зеркало вывода и возвращает LOGGING."""
    global _original_stderr
    log_file = resolve_log_file(base_dir)
    if log_file is not None:
        logging.captureWarnings(True)
        _original_stderr = sys.stderr
        sys.stdout = _MirrorStream(sys.stdout)
        sys.stderr = _MirrorStream(sys.stderr)
    return build_logging(log_file)


def download_logs(request):
    """Отдаёт лог-файл текущего запуска сервера."""
    # Импортируем здесь, а не в начале модуля: settings.py загружает этот модуль до настройки Django
    from django.http import FileResponse, Http404

    log_file = _current_log_file
    if log_file is None or not log_file.is_file():
        raise Http404('Лог-файл не создан: сервер нужно запускать командой manage.py runserver.')
    return FileResponse(
        log_file.open('rb'),
        as_attachment=True,
        filename=log_file.name,
        content_type='text/plain; charset=utf-8',
    )
