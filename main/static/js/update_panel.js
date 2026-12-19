(function(window) {
  'use strict';

  const POLL_MS = 1000;
  // Сколько ждать сервер, который перезапускается после обновления
  const RESTART_WAIT_MS = 30000;
  const RELOAD_DELAY_MS = 1500;
  const ACTIVE_STATUSES = ['running', 'applying'];

  function plural(count, one, few, many) {
    const n = Math.abs(count) % 100;
    const n1 = n % 10;
    if (n > 10 && n < 20) {
      return many;
    }
    if (n1 > 1 && n1 < 5) {
      return few;
    }
    return n1 === 1 ? one : many;
  }

  function fileCount(count) {
    return count + ' ' + plural(count, 'файл', 'файла', 'файлов');
  }

  // "2026-12-19T23:10:05" → "19.12 23:10"
  function formatDateTime(iso) {
    const match = iso ? /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/.exec(iso) : null;
    return match ? (match[3] + '.' + match[2] + ' ' + match[4] + ':' + match[5]) : '';
  }

  // Ветка и короткий хеш коммита установленной версии
  function versionLabel(job) {
    const parts = [];
    if (job.branch) {
      parts.push(job.branch);
    }
    if (job.commit) {
      parts.push(job.commit.slice(0, 7));
    }
    return parts.join(' · ');
  }

  function doneMessage(job) {
    const parts = [];
    if (job.changed_count || job.removed_count) {
      if (job.changed_count) {
        parts.push('заменено ' + fileCount(job.changed_count));
      }
      if (job.removed_count) {
        parts.push('удалено ' + fileCount(job.removed_count));
      }
    }
    if (job.migrations && job.migrations.length) {
      parts.push('миграции: ' + job.migrations.join(', '));
    }
    return 'Обновлено ' + formatDateTime(job.finished_at) + ' · ' + versionLabel(job)
      + (parts.length ? ' · ' + parts.join(', ') : '');
  }

  function createUpdatePanel() {
    const $panel = $('#update-bar');
    const $btn = $panel.find('.js-update-btn');
    const $status = $panel.find('.js-update-status');
    const updateUrl = $panel.attr('data-update-url');
    const statusUrl = $panel.attr('data-status-url');

    let pollTimer = null;
    // С какого момента сервер не отвечает на запросы и с какого ждём его перезапуск
    let waitingSince = null;
    let restartWaitSince = null;
    let lastJob = null;
    // Идёт ли обновление, запущенное с этой страницы (тогда после него страница перезагружается)
    let tracking = false;

    function render(message, kind) {
      $status.text(message);
      $status.css('color', kind === 'error' ? '#b91c1c' : kind === 'ok' ? '#15803d' : '');
    }

    function isActive(job) {
      return ACTIVE_STATUSES.indexOf(job.status) !== -1;
    }

    function schedulePoll() {
      if (pollTimer === null) {
        pollTimer = window.setTimeout(pollOnce, POLL_MS);
      }
    }

    function stopPolling() {
      if (pollTimer !== null) {
        window.clearTimeout(pollTimer);
        pollTimer = null;
      }
    }

    // Надпись рядом с кнопкой, когда обновление не выполняется
    function renderIdle(job) {
      if (job.status === 'up_to_date') {
        render('Актуально · ' + versionLabel(job) + ' · проверено ' + formatDateTime(job.finished_at), 'ok');
      } else if (job.status === 'done' && (job.finished_at || job.commit)) {
        if (job.restart_required) {
          render('Файлы обновлены (' + versionLabel(job) + '), но сервер ещё работает на старой версии — перезапустите его.', 'error');
        } else {
          render(doneMessage(job), 'ok');
        }
      } else if (job.status === 'error' || job.status === 'interrupted') {
        render(job.stage || 'Обновление не выполнено.', 'error');
      } else {
        render('GitHub: ' + (job.repo || '') + ' · ветка ' + (job.branch || ''));
      }
    }

    function renderJob(job) {
      lastJob = job;
      if (isActive(job)) {
        tracking = true;
        $btn.prop('disabled', true);
        render(job.stage || 'Обновление...');
        schedulePoll();
        return;
      }
      stopPolling();
      $btn.prop('disabled', false);
      if (!tracking) {
        renderIdle(job);
        return;
      }

      if (job.status === 'done' && job.restart_required) {
        // С автоперезагрузкой сервер перезапускается сам через секунду-две — ждём, пока он вернётся
        if (job.autoreload && restartWaitSince === null) {
          restartWaitSince = Date.now();
        }
        if (job.autoreload && Date.now() - restartWaitSince < RESTART_WAIT_MS) {
          render('Файлы обновлены. Сервер перезапускается...', 'ok');
          schedulePoll();
          return;
        }
        tracking = false;
        render(doneMessage(job) + ' Перезапустите сервер, чтобы изменения вступили в силу.', job.autoreload ? 'error' : null);
        return;
      }
      if (job.status === 'done') {
        render(doneMessage(job) + ' Страница перезагрузится...', 'ok');
        window.setTimeout(function() { window.location.reload(); }, RELOAD_DELAY_MS);
        return;
      }
      tracking = false;
      if (job.status === 'up_to_date') {
        render('Изменений нет — файлы сервера уже актуальны (' + versionLabel(job) + ').', 'ok');
      } else {
        render(job.stage || 'Обновление не выполнено.', 'error');
      }
    }

    function pollOnce() {
      pollTimer = null;
      $.ajax({
        url: statusUrl,
        type: 'GET',
        dataType: 'json',
        success: function(job) {
          waitingSince = null;
          renderJob(job);
        },
        error: function(xhr) {
          // Маршрут исчез — сервер уже перезапустился на версию без кнопки обновления
          if (xhr.status === 404 && tracking) {
            window.location.reload();
            return;
          }
          if (waitingSince === null) {
            waitingSince = Date.now();
          }
          if (Date.now() - waitingSince > RESTART_WAIT_MS) {
            stopPolling();
            $btn.prop('disabled', false);
            render('Сервер не отвечает после обновления. Запустите его заново и обновите страницу.', 'error');
            return;
          }
          // После завершённого обновления пропавший сервер — это перезапуск, а не авария
          const restarting = !xhr.status && lastJob && lastJob.status === 'done';
          render(
            restarting
              ? 'Файлы обновлены. Сервер перезапускается...'
              : ('Сервер не отвечает' + (xhr.status ? ' (HTTP ' + xhr.status + ')' : '') + '. Повторяем...'),
            restarting ? 'ok' : 'error'
          );
          schedulePoll();
        },
      });
    }

    function confirmUpdate() {
      const job = lastJob || {};
      const lines = [
        'Обновить файлы сервера из GitHub (ветка ' + (job.branch || '') + ')?',
        '',
        'Изменённые файлы будут заменены версиями из репозитория ' + (job.repo || '') + '.',
        'Старые версии сохранятся в папку backups/. База данных и .env не трогаются.',
      ];
      if (job.git_dirty) {
        lines.push('', 'Внимание: в папке проекта есть незакоммиченные изменения (' + fileCount(job.git_dirty) + ') — они будут перезаписаны.');
      }
      return window.confirm(lines.join('\n'));
    }

    function start() {
      if (!confirmUpdate()) {
        return;
      }
      $.ajax({
        url: updateUrl,
        type: 'POST',
        data: {},
        dataType: 'json',
        headers: {'X-CSRFToken': $panel.attr('data-csrf') || ''},
        success: function(response) {
          if (!response || !response.started) {
            render((response && response.error) || 'Не удалось запустить обновление.', 'error');
            return;
          }
          tracking = true;
          waitingSince = null;
          renderJob(response.job);
        },
        error: function(xhr) {
          const response = xhr.responseJSON;
          render(
            response && response.error ? response.error : 'Не удалось запустить обновление (HTTP ' + xhr.status + ').',
            'error'
          );
        },
      });
    }

    $btn.on('click', function() {
      start();
    });

    pollOnce();
  }

  window.UpdatePanel = {
    createUpdatePanel: createUpdatePanel,
  };

  $(function() {
    if ($('#update-bar').length) {
      createUpdatePanel();
    }
  });
})(window);
