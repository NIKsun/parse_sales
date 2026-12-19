"""Обновление файлов сервера из GitHub-репозитория — кнопка «Обновить» на главной странице.

По нажатию запускается фоновая задача: скачивается ZIP-архив ветки репозитория, он
сравнивается с файлами проекта, и отличающиеся файлы заменяются. Локальные данные (база,
.env, логи, venv) не трогаются, а старые версии заменяемых файлов сохраняются в backups/.
Если обновление затронуло модели или миграции — выполняется python manage.py migrate.

Сервер, запущенный с автоперезагрузкой Django, после обновления перезапускается сам.
Чтобы он не перезапустился посреди замены, файлы, за которыми следит автоперезагрузка,
временно получают старое время изменения; итог сначала записывается в файл состояния,
и только затем время изменения обновляется. Без автоперезагрузки интерфейс просит
перезапустить сервер вручную.
"""
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from datetime import datetime
from pathlib import Path

from django.conf import settings
from django.http import HttpResponseNotAllowed, JsonResponse

from main.parsers.job_base import load_env_file

REPO_ENV = 'FATHER_HELP_UPDATE_REPO'
BRANCH_ENV = 'FATHER_HELP_UPDATE_BRANCH'
# Ветка main — та, в которую попадают смерженные изменения репозитория
DEFAULT_REPO = 'NIKsun/parse_sales'
DEFAULT_BRANCH = 'main'

# Файл с итогом последнего обновления и списком установленных файлов
STATE_FILE_NAME = '.father_help_update.json'
BACKUP_DIR_NAME = 'backups'
DOWNLOAD_TIMEOUT_SEC = 60
MIGRATE_TIMEOUT_SEC = 300
MAX_ARCHIVE_BYTES = 200 * 1024 * 1024
GIT_HINT_TTL_SEC = 15.0

# Файлы, которые обновление никогда не заменяет и не удаляет: локальные данные проекта
_PROTECTED_DIRS = {'.git', '.idea', '.zcode', 'venv', '.venv', '__pycache__', 'logs', BACKUP_DIR_NAME}
_PROTECTED_FILES = {'.env', 'db.sqlite3', STATE_FILE_NAME}

_ACTIVE_STATUSES = ('running', 'applying')

_commit_re = re.compile(r'[0-9a-f]{40}')
# Строка вывода migrate вида «  Applying main.0009_releasenote... OK»
_applied_migration_re = re.compile(r'^\s*Applying (\S+?)\.\.\.', re.MULTILINE)

# Время старта процесса: если процесс старше момента замены файлов, в памяти ещё старый код
_process_started_at = time.time()
_lock = threading.RLock()
_state: dict | None = None  # обновление, выполняемое в этом процессе (None — ещё не запускалось)
_git_hint_cache: tuple[float, int | None] = (0.0, None)


class UpdateError(Exception):
    """Ошибка обновления с сообщением, которое можно показать пользователю."""


def _now_iso() -> str:
    return datetime.now().isoformat(timespec='seconds')


def _base_dir() -> Path:
    return Path(settings.BASE_DIR)


def _no_window_flags() -> int:
    """Не открывать консольное окно дочернего процесса, если сервер запущен без консоли."""
    return subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0


def resolve_source() -> tuple[str, str]:
    """Репозиторий и ветка на GitHub, из которых берётся обновление."""
    load_env_file()
    repo = (os.environ.get(REPO_ENV) or '').strip() or DEFAULT_REPO
    branch = (os.environ.get(BRANCH_ENV) or '').strip() or DEFAULT_BRANCH
    if not re.fullmatch(r'[\w.-]+/[\w.-]+', repo):
        raise UpdateError(
            f'Некорректный репозиторий в {REPO_ENV}: «{repo}». Ожидается «владелец/репозиторий».'
        )
    if not re.fullmatch(r'[A-Za-z0-9._/-]+', branch) or '..' in branch:
        raise UpdateError(f'Некорректное имя ветки в {BRANCH_ENV}: «{branch}».')
    return repo, branch


def archive_url(repo: str, branch: str) -> str:
    """Адрес ZIP-архива ветки; GitHub кладёт в комментарий архива хеш коммита."""
    return f'https://github.com/{repo}/archive/refs/heads/{urllib.parse.quote(branch, safe="/")}.zip'


def _download_archive(url: str) -> bytes:
    request = urllib.request.Request(url, headers={'User-Agent': 'father_help-self-update'})
    try:
        with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT_SEC) as response:
            data = response.read(MAX_ARCHIVE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise UpdateError(f'Ветка не найдена в репозитории (HTTP 404): {url}') from None
        raise UpdateError(f'GitHub вернул ошибку HTTP {exc.code} при скачивании архива.') from None
    except urllib.error.URLError as exc:
        raise UpdateError(f'Нет доступа к GitHub: {exc.reason}') from None
    except (TimeoutError, OSError) as exc:
        raise UpdateError(f'Не удалось скачать архив: {exc}') from None
    if len(data) > MAX_ARCHIVE_BYTES:
        raise UpdateError('Архив обновления слишком большой.')
    if not data.startswith(b'PK'):
        raise UpdateError('GitHub вернул не архив ZIP.')
    return data


def _extract_archive(data: bytes, dest: Path) -> tuple[str, dict[str, Path]]:
    """Распаковывает архив в dest и возвращает хеш коммита (если найден) и «путь: файл»."""
    files: dict[str, Path] = {}
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise UpdateError('GitHub вернул повреждённый архив ZIP.') from None
    with archive:
        comment = archive.comment.decode('ascii', 'replace').strip()
        commit = comment if _commit_re.fullmatch(comment) else ''
        entries = [info for info in archive.infolist() if not info.is_dir()]
        # Все файлы архива GitHub лежат в одном корневом каталоге вида «репозиторий-ветка»
        roots = {Path(info.filename).parts[0] for info in entries}
        if len(roots) != 1:
            raise UpdateError('Неожиданная структура архива: у файлов разные корневые каталоги.')
        for info in entries:
            rel = Path(*Path(info.filename).parts[1:])
            if not rel.parts or rel.drive or rel.is_absolute() or '..' in rel.parts:
                raise UpdateError(f'Недопустимый путь в архиве: {info.filename}')
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as source, open(target, 'wb') as target_file:
                shutil.copyfileobj(source, target_file)
            files[rel.as_posix()] = target
    return commit, files


def _is_protected(rel: str) -> bool:
    parts = rel.split('/')
    name = parts[-1]
    return (
        bool(_PROTECTED_DIRS.intersection(parts[:-1]))
        or name in _PROTECTED_FILES
        or name.endswith('.sqlite3')
        or (name.startswith('.env') and name != '.env.example')
    )


def _is_watched(rel: str) -> bool:
    """Файлы, за временем изменения которых следит автоперезагрузка Django."""
    return rel.endswith(('.py', '.po')) or '/templates/' in f'/{rel}/'


def _same_content(src: Path, dst: Path) -> bool:
    new_bytes = src.read_bytes()
    old_bytes = dst.read_bytes()
    if new_bytes == old_bytes:
        return True
    # Файлы, полученные из git с core.autocrlf, отличаются от архива только переводами строк
    if b'\0' not in new_bytes[:8192] and b'\0' not in old_bytes[:8192]:
        return new_bytes.replace(b'\r\n', b'\n') == old_bytes.replace(b'\r\n', b'\n')
    return False


def _install_file(src: Path, dst: Path, keep_mtime: bool) -> None:
    """Заменяет файл через временную копию, чтобы никто не прочитал недописанный файл."""
    old_mtime_ns = dst.stat().st_mtime_ns if keep_mtime and dst.is_file() else None
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + '.update-tmp')
    shutil.copyfile(src, tmp)
    if old_mtime_ns is not None:
        # Автоперезагрузка следит только за временем изменения: файл появляется на месте сразу
        # со старой датой, и сервер не перезапустится на «половине» обновления
        os.utime(tmp, ns=(old_mtime_ns, old_mtime_ns))
    for attempt in range(10):
        try:
            os.replace(tmp, dst)
            break
        except PermissionError:
            # Файл на мгновение может держать антивирус или поисковый индексатор
            if attempt == 9:
                tmp.unlink(missing_ok=True)
                raise UpdateError(f'Не удалось заменить файл {dst.name}: он занят другим процессом.') from None
            time.sleep(0.2)


def _drop_bytecode(py_path: Path) -> None:
    """Удаляет .pyc модуля: при сохранённом времени изменения Python счёл бы его актуальным."""
    for pyc in (py_path.parent / '__pycache__').glob(f'{py_path.stem}.*.pyc'):
        try:
            pyc.unlink(missing_ok=True)
        except OSError:
            # Файл занят другим процессом; после обновления времени .py кэш всё равно устареет
            pass


def _remove_file(path: Path) -> None:
    path.unlink(missing_ok=True)
    if path.suffix == '.py':
        _drop_bytecode(path)


def _database_path() -> Path | None:
    default = settings.DATABASES.get('default') or {}
    name = default.get('NAME')
    if default.get('ENGINE') != 'django.db.backends.sqlite3' or not name or name == ':memory:':
        return None
    path = Path(name)
    return path if path.is_absolute() else _base_dir() / path


def _create_backup(replaced: list[str], with_database: bool) -> Path:
    """Архив со старыми версиями заменяемых файлов (и снимком базы перед миграциями)."""
    base_dir = _base_dir()
    backup_dir = base_dir / BACKUP_DIR_NAME
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_file = backup_dir / f'father_help_{datetime.now():%Y-%m-%d_%H-%M-%S}.zip'
    with zipfile.ZipFile(backup_file, 'w', zipfile.ZIP_DEFLATED) as backup:
        for rel in sorted(replaced):
            if (base_dir / rel).is_file():
                backup.write(base_dir / rel, rel)
        database = _database_path()
        if with_database and database is not None and database.is_file():
            # Снимок через backup API SQLite — целостная копия, даже если база сейчас занята
            with tempfile.TemporaryDirectory() as tmp:
                snapshot = Path(tmp) / database.name
                source = sqlite3.connect(str(database))
                try:
                    target = sqlite3.connect(str(snapshot))
                    try:
                        source.backup(target)
                    finally:
                        target.close()
                finally:
                    source.close()
                backup.write(snapshot, database.name)
    return backup_file


def _needs_migrate(changed: list[str]) -> bool:
    """Миграции нужны, только если обновление затронуло модели или файлы миграций."""
    return any(path.endswith('models.py') or '/migrations/' in f'/{path}' for path in changed)


def _run_migrate() -> list[str]:
    """Выполняет python manage.py migrate --noinput и возвращает имена применённых миграций."""
    if not sys.executable:
        raise UpdateError('Не удалось определить интерпретатор Python для применения миграций.')
    try:
        result = subprocess.run(
            [sys.executable, str(_base_dir() / 'manage.py'), 'migrate', '--noinput'],
            cwd=str(_base_dir()),
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=MIGRATE_TIMEOUT_SEC,
            creationflags=_no_window_flags(),
        )
    except subprocess.TimeoutExpired:
        raise UpdateError('Применение миграций базы данных заняло слишком много времени.') from None
    output = f'{result.stdout or ""}\n{result.stderr or ""}'.strip()
    if result.returncode != 0:
        lines = [line.strip() for line in output.splitlines() if line.strip()]
        print(f'[Update] Вывод manage.py migrate:\n{output}')
        raise UpdateError(
            f'Ошибка применения миграций базы данных: {lines[-1] if lines else f"код ошибки {result.returncode}"}. '
            f'Подробности — в логе сервера, старые файлы и снимок базы — в {BACKUP_DIR_NAME}/.'
        ) from None
    return _applied_migration_re.findall(output)


def _touch(paths: list[Path]) -> None:
    """Обновляет время изменения файлов — автоперезагрузка Django перезапустит сервер."""
    for path in paths:
        try:
            if path.is_file():
                os.utime(path, None)
        except OSError as exc:
            print(f'[Update] Не удалось обновить время изменения {path.name}: {exc}')


def _state_path() -> Path:
    return _base_dir() / STATE_FILE_NAME


def _write_record(state: dict) -> None:
    """Атомарно сохраняет состояние в файл — его прочитает сервер после перезапуска."""
    path = _state_path()
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(tmp, path)


def _read_record() -> dict | None:
    try:
        record = json.loads(_state_path().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def _set(**fields) -> None:
    """Обновляет состояние выполняющегося обновления и сразу сохраняет его в файл."""
    with _lock:
        if _state is None:
            return
        stage = fields.get('stage')
        if stage is not None and stage != _state['stage']:
            print(f'[Update] {stage}')
        _state.update(fields)
        _write_record(_state)


def _git_dirty_count() -> int | None:
    """Число изменённых незакоммиченных файлов в папке проекта (None — это не git-репозиторий)."""
    global _git_hint_cache
    cached_at, cached = _git_hint_cache
    if time.time() - cached_at < GIT_HINT_TTL_SEC:
        return cached
    count = None
    if (_base_dir() / '.git').exists():
        try:
            result = subprocess.run(
                ['git', '-C', str(_base_dir()), 'status', '--porcelain', '--untracked-files=no'],
                capture_output=True,
                text=True,
                encoding='utf-8',
                errors='replace',
                timeout=20,
                creationflags=_no_window_flags(),
            )
            if result.returncode == 0:
                count = len([line for line in result.stdout.splitlines() if line.strip()])
        except (OSError, subprocess.TimeoutExpired):
            count = None
    _git_hint_cache = (time.time(), count)
    return count


def _running_jobs() -> list[str]:
    """Парсеры, у которых сейчас выполняется фоновая задача (перезапуск сервера прервал бы её)."""
    from main.parsers.BUTB import butb
    from main.parsers.goszakupki import zaku
    from main.parsers.ice import ice

    running = []
    for name, parser in (('BUTB', butb), ('Goszakupki', zaku), ('IceTrade', ice)):
        try:
            if parser.get_job_status().get('is_running'):
                running.append(name)
        except Exception:
            continue
    return running


def _public_state() -> dict:
    """Состояние для интерфейса: выполняющееся обновление либо итог последнего из файла."""
    with _lock:
        state = dict(_state) if _state is not None else None
    in_memory = state is not None
    if state is None:
        state = _read_record()
    if state is None:
        try:
            repo, branch = resolve_source()
        except UpdateError as exc:
            return {'status': 'error', 'stage': str(exc), 'error': str(exc)}
        state = {'status': 'idle', 'stage': '', 'repo': repo, 'branch': branch}
    elif not in_memory and state.get('status') in _ACTIVE_STATUSES:
        # Состояние «выполняется» осталось в файле только потому, что сервер перезапустился
        state['status'] = 'interrupted'
        state['stage'] = (
            'Обновление прервано — сервер был перезапущен во время замены файлов. '
            'Нажмите «Обновить» ещё раз: процедура повторяется безопасно.'
        )
    applied_at = state.get('applied_at')
    state['restart_required'] = bool(
        state.get('status') == 'done' and applied_at and float(applied_at) > _process_started_at
    )
    state['autoreload'] = os.environ.get('RUN_MAIN') == 'true'
    state['changed_count'] = len(state.get('changed') or [])
    state['removed_count'] = len(state.get('removed') or [])
    state['changed'] = (state.get('changed') or [])[:12]
    state['removed'] = (state.get('removed') or [])[:12]
    state.pop('files', None)
    return state


def start_update() -> tuple[bool, dict]:
    """Запускает обновление в фоновом потоке. Если оно уже выполняется — возвращает состояние."""
    global _state
    with _lock:
        if _state is not None and _state['status'] in _ACTIVE_STATUSES:
            return False, _public_state()
        repo, branch = resolve_source()
        state = {
            'update_id': uuid.uuid4().hex,
            'status': 'running',
            'stage': 'Подготовка обновления...',
            'repo': repo,
            'branch': branch,
            'commit': '',
            'started_at': _now_iso(),
            'finished_at': None,
            'applied_at': None,
            'changed': [],
            'removed': [],
            'backup': None,
            'migrations': [],
            'error': None,
            # Список файлов прошлой установки: по нему удаляются файлы, исчезнувшие из репозитория
            'files': (_read_record() or {}).get('files') or [],
        }
        _write_record(state)
        _state = state
    threading.Thread(target=_run_update, daemon=True, name='self-update-worker').start()
    return True, _public_state()


def _run_update() -> None:
    global _git_hint_cache
    temp_dir: Path | None = None
    try:
        with _lock:
            repo, branch = _state['repo'], _state['branch']
        _set(stage='Скачивание архива из GitHub...')
        data = _download_archive(archive_url(repo, branch))
        _set(stage='Сравнение файлов с репозиторием...')
        temp_dir = Path(tempfile.mkdtemp(prefix='father_help_update_'))
        commit, files = _extract_archive(data, temp_dir)

        protected = sorted(rel for rel in files if _is_protected(rel))
        if protected:
            print(f'[Update] Файлы из архива, которые обновление не заменяет: {", ".join(protected)}')
            for rel in protected:
                files.pop(rel)

        base_dir = _base_dir()
        with _lock:
            previous = set(_state.get('files') or [])
        to_write = sorted(
            rel for rel, src in files.items()
            if not (base_dir / rel).is_file() or not _same_content(src, base_dir / rel)
        )
        to_remove = sorted(
            rel for rel in previous
            if rel not in files and (base_dir / rel).is_file() and not _is_protected(rel)
        )
        _set(commit=commit, changed=to_write, removed=to_remove)
        if not to_write and not to_remove:
            _set(
                status='up_to_date',
                stage='Файлы сервера уже актуальны.',
                finished_at=_now_iso(),
                files=sorted(files),
            )
            return

        with_database = _needs_migrate(to_write + to_remove)
        _set(stage='Создание резервной копии...')
        backup = _create_backup(to_write + to_remove, with_database=with_database)

        # Итог «applying» сохраняется до замены файлов: так незавершённую замену видно после сбоя
        _set(
            status='applying',
            stage='Замена файлов...',
            backup=backup.name,
            applied_at=time.time(),
            files=sorted(files),
        )
        failed = []
        for rel in to_write:
            try:
                _install_file(files[rel], base_dir / rel, keep_mtime=_is_watched(rel))
            except UpdateError:
                # Остальные файлы заменяем и так: при повторном обновлении останутся только эти
                failed.append(rel)
            if rel.endswith('.py'):
                _drop_bytecode(base_dir / rel)
        for rel in to_remove:
            try:
                _remove_file(base_dir / rel)
            except OSError as exc:
                print(f'[Update] Не удалось удалить устаревший файл {rel}: {exc}')
        if failed:
            raise UpdateError(
                f'Не удалось заменить: {", ".join(failed)} — файлы заняты другими программами. '
                'Остальные файлы обновлены. Закройте программы, открывшие эти файлы, и нажмите «Обновить» ещё раз.'
            )

        migrations = []
        if with_database:
            _set(stage='Применение миграций базы данных...')
            migrations = _run_migrate()

        _set(
            status='done',
            stage='Обновление завершено.',
            finished_at=_now_iso(),
            migrations=migrations,
        )
        print(
            f'[Update] Файлов заменено: {len(to_write)}, удалено: {len(to_remove)}. '
            f'Резервная копия: {BACKUP_DIR_NAME}/{backup.name}'
        )
        # Итог уже сохранён — теперь новое время изменения файлов перезапустит сервер
        touched = [base_dir / rel for rel in to_write if _is_watched(rel)]
        _touch(touched or [Path(__file__)])
    except Exception as exc:
        detail = str(exc) if isinstance(exc, UpdateError) else f'{type(exc).__name__}: {exc}'
        print(f'[Update] Ошибка: {detail}')
        _set(
            status='error',
            stage=f'Обновление не выполнено: {detail}',
            error=detail,
            finished_at=_now_iso(),
        )
    finally:
        _git_hint_cache = (0.0, None)
        if temp_dir is not None:
            shutil.rmtree(temp_dir, ignore_errors=True)


def update_start(request):
    """Запускает фоновое обновление файлов сервера из GitHub."""
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])
    running = _running_jobs()
    if running:
        return JsonResponse(
            {
                'started': False,
                'error': (
                    f'Дождитесь окончания парсинга ({", ".join(running)}): '
                    'обновление перезапускает сервер и прервало бы задачу.'
                ),
                'job': _public_state(),
            },
            status=409,
            safe=False,
        )
    try:
        started, state = start_update()
    except UpdateError as exc:
        return JsonResponse(
            {'started': False, 'error': str(exc), 'job': _public_state()},
            status=400,
            safe=False,
        )
    return JsonResponse({'started': started, 'error': None if started else 'Обновление уже выполняется.', 'job': state}, safe=False)


def update_status(request):
    """Возвращает состояние выполняющегося либо последнего обновления."""
    state = _public_state()
    if state.get('status') not in _ACTIVE_STATUSES:
        state['git_dirty'] = _git_dirty_count()
    return JsonResponse(state, safe=False)
