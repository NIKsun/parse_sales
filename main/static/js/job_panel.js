(function(window) {
  'use strict';

  const STATUS_LABELS = {
    idle: 'Ожидание',
    running: 'Выполняется',
    completed: 'Завершено',
    blocked: 'Ограничено WAF',
    cancelled: 'Остановлено',
    error: 'Ошибка',
  };

  function formatDuration(seconds) {
    if (seconds === null || seconds === undefined) {
      return '';
    }
    const sec = Math.max(0, Math.round(seconds));
    if (sec < 60) {
      return sec + ' с';
    }
    const mins = Math.floor(sec / 60);
    const remSec = sec % 60;
    if (mins < 60) {
      return remSec > 0 ? (mins + ' мин ' + remSec + ' с') : (mins + ' мин');
    }
    const hours = Math.floor(mins / 60);
    const remMins = mins % 60;
    return hours + ' ч ' + (remMins > 0 ? (remMins + ' мин') : '');
  }

  function createJobPanel(options) {
    const panelSelector = options.panelSelector;
    const tableSelector = options.tableSelector;
    const startUrl = options.startUrl;
    const statusUrl = options.statusUrl;
    const cancelUrl = options.cancelUrl;
    const getItemKey = options.getItemKey;
    const buildRow = options.buildRow;
    const getStartPayload = options.getStartPayload || function() { return {}; };
    const formatStatsPrefix = options.formatStatsPrefix || function(job) {
      return job.total_keywords
        ? ('Ключевые слова: ' + (job.completed_keywords || 0) + '/' + job.total_keywords + ' · ')
        : '';
    };
    const onRenderJob = options.onRenderJob || null;
    const onRequestError = options.onRequestError || null;

    const $panel = $(panelSelector);
    const $statusBadge = $panel.find('.js-job-status-badge');
    const $btnStart = $panel.find('.js-job-btn-start');
    const $btnCancel = $panel.find('.js-job-btn-cancel');
    const $progressWrap = $panel.find('.js-job-progress-wrap');
    const $progressBar = $panel.find('.js-job-progress-bar');
    const $progressPct = $panel.find('.js-job-progress-pct');
    const $stageText = $panel.find('.js-job-stage-text');
    const $etaText = $panel.find('.js-job-eta-text');
    const $warningBox = $panel.find('.js-job-warning-box');

    let pollTimer = null;
    let seenKeys = new Set();

    function collectTableKeys() {
      const keys = new Set();
      const $table = $(tableSelector);
      const rows = $.fn.DataTable.isDataTable($table)
        ? $table.DataTable().rows().nodes()
        : $table.find('tbody tr');
      $(rows).find('td[data-id_purchase]').each(function() {
        const key = $(this).attr('data-id_purchase');
        if (key) {
          keys.add(key);
        }
      });
      seenKeys = keys;
      return keys;
    }

    function resetSeenKeys(keysIterable) {
      seenKeys = new Set(keysIterable || []);
    }

    // Запоминает ключи, которые уже убраны из таблицы, чтобы запоздавший ответ
    // /status_* с тем же списком items не вернул их обратно.
    function ignoreKeys(keysIterable) {
      (keysIterable || []).forEach(function(key) {
        if (key) {
          seenKeys.add(key);
        }
      });
    }

    function showWarning(message, isError) {
      if (!message) {
        $warningBox.hide().text('');
        return;
      }
      $warningBox
        .css({
          background: isError ? '#fef2f2' : '#fffbeb',
          borderColor: isError ? '#ef4444' : '#f59e0b',
          color: isError ? '#991b1b' : '#92400e',
        })
        .text(message)
        .show();
    }

    function ensurePolling() {
      if (pollTimer === null) {
        pollTimer = setInterval(pollStatusOnce, 2000);
      }
    }

    function stopPolling() {
      if (pollTimer !== null) {
        clearInterval(pollTimer);
        pollTimer = null;
      }
    }

    function renderJobState(job) {
      if (!job) {
        return;
      }

      const isRunning = Boolean(job.is_running);
      const status = job.status || 'idle';

      $statusBadge
        .removeClass('ice-badge-idle ice-badge-running ice-badge-completed ice-badge-blocked ice-badge-cancelled ice-badge-error')
        .addClass('ice-badge-' + status)
        .text(STATUS_LABELS[status] || status);

      $btnStart.prop('disabled', isRunning);
      $btnCancel.prop('disabled', !isRunning);

      if (isRunning) {
        $progressBar.addClass('ice-progress-running');
      } else {
        $progressBar.removeClass('ice-progress-running');
      }

      const hasProgress = isRunning || status === 'completed' || status === 'blocked' || status === 'cancelled' || status === 'error';
      if (hasProgress) {
        $progressWrap.show();
        const pct = Math.max(0, Math.min(100, Number(job.progress_percent || 0)));
        $progressBar.css('width', pct + '%');
        $progressPct.text(pct.toFixed(1).replace(/\.0$/, '') + '%');

        const prefix = formatStatsPrefix(job) || '';
        const savedPart = 'Новых сохранено: ' + (job.new_saved_items || 0);
        $stageText.text(prefix + (job.stage || '') + ' · ' + savedPart);

        const etaParts = [];
        if (isRunning) {
          etaParts.push('Прошло: ' + formatDuration(job.elapsed_seconds || 0));
          if (job.eta_seconds !== null && job.eta_seconds !== undefined) {
            etaParts.push('Осталось ~' + formatDuration(job.eta_seconds));
          }
        } else if (job.elapsed_seconds !== null && job.elapsed_seconds !== undefined) {
          etaParts.push('Длительность: ' + formatDuration(job.elapsed_seconds));
        }
        $etaText.text(etaParts.join(' · '));
      } else {
        $progressWrap.hide();
      }

      const msg = job.error || job.warning;
      showWarning(msg, Boolean(job.error));

      if (Array.isArray(job.items) && job.items.length > 0) {
        let added = false;
        const dt = $(tableSelector).DataTable();
        job.items.forEach(function(item) {
          const key = item ? getItemKey(item) : null;
          if (!key || seenKeys.has(key)) {
            return;
          }
          seenKeys.add(key);
          dt.row.add(buildRow(item));
          added = true;
        });
        if (added) {
          dt.draw(false);
        }
      }

      if (typeof onRenderJob === 'function') {
        onRenderJob(job);
      }

      if (isRunning) {
        ensurePolling();
      } else {
        stopPolling();
      }
    }

    function pollStatusOnce() {
      $.ajax({
        url: statusUrl,
        type: 'GET',
        dataType: 'json',
        success: function(job) {
          renderJobState(job);
        },
      });
    }

    function start() {
      const payload = getStartPayload() || {};
      $.ajax({
        url: startUrl,
        type: 'POST',
        data: payload,
        dataType: 'json',
        success: function(response) {
          if (response && response.job) {
            renderJobState(response.job);
          }
        },
        error: function(xhr) {
          const resp = xhr.responseJSON;
          if (resp && resp.error) {
            showWarning(resp.error, true);
          }
          if (typeof onRequestError === 'function') {
            onRequestError(xhr);
          }
        },
      });
    }

    function cancel() {
      $.ajax({
        url: cancelUrl,
        type: 'POST',
        dataType: 'json',
        success: function(response) {
          if (response && response.job) {
            renderJobState(response.job);
          }
        },
      });
    }

    $btnStart.on('click', function() {
      start();
    });

    $btnCancel.on('click', function() {
      cancel();
    });

    collectTableKeys();
    pollStatusOnce();

    return {
      start: start,
      cancel: cancel,
      poll: pollStatusOnce,
      render: renderJobState,
      collectTableKeys: collectTableKeys,
      resetSeenKeys: resetSeenKeys,
      ignoreKeys: ignoreKeys,
    };
  }

  window.ParserJobPanel = {
    createJobPanel: createJobPanel,
    formatDuration: formatDuration,
  };
})(window);
