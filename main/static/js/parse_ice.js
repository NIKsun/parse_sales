$(document).ready(function() {

  let table = $('#table-ice').DataTable({
    "pageLength": 100,
    "order": [[0, 'asc']],
    "ordering": true,
    columns: [
        {title: "Имя компании"},
        {title: 'УНП'},
        {title: "Предмет"},
        {title: "Ссылка"},
        {title: "Цена"},
        {title: "Дата"},
    ],
    dom: 'Bfrtip',
    select: {
        style: 'multi',
        selector: 'td:first-child',
        info: true,
    },
    buttons: [
        {
            text: 'Завершить',
            className: 'button-table',
            action: function (e, dt, node, config){

                let selectedIds = [];
                let selectedRows = dt.rows({selected: true}).nodes();
                selectedRows.each(function(row) {
                    let tdElement = row.querySelector('td[data-id_purchase]');
                    let rowId = tdElement.getAttribute('data-id_purchase');
                    selectedIds.push(rowId);
                });
                completeFunction(selectedIds);

            }
        },
        {
            text: 'Удалить всё',
            className: 'button-table',
            action: function (e, dt, node, config){
                deleteAllFunction();
            }
        },
        {
            text: 'Завершить всё',
            className: 'button-table',
            action: function (e, dt, node, config){

                completeFunctionAll();

            }
        },
        {
            text: 'Старт',
            className: 'button-table',
            action: function (e, dt, node, config){
                start();
            }
        },
    ]
  });

  const STATUS_LABELS = {
    idle: 'Ожидание',
    running: 'Выполняется',
    completed: 'Завершено',
    blocked: 'Ограничено WAF',
    cancelled: 'Остановлено',
    error: 'Ошибка',
  };

  let pollTimer = null;
  let seenJobItemUrls = new Set();
  let selectedSearchMode = null;
  const MODE_STORAGE_KEY = 'iceTradeSearchMode';

  function applySelectedMode(mode) {
    if (mode !== 'local' && mode !== 'server') {
      return;
    }
    selectedSearchMode = mode;
    $('#ice-mode-toggle .ice-mode-btn').each(function() {
      const isActive = $(this).data('mode') === mode;
      $(this).toggleClass('active', isActive).attr('aria-pressed', isActive ? 'true' : 'false');
    });
    try {
      window.localStorage.setItem(MODE_STORAGE_KEY, mode);
    } catch (e) {}
  }

  function initModeToggle(defaultMode) {
    let storedMode = null;
    try {
      storedMode = window.localStorage.getItem(MODE_STORAGE_KEY);
    } catch (e) {}

    const initial = (storedMode === 'local' || storedMode === 'server')
      ? storedMode
      : (defaultMode === 'server' ? 'server' : 'local');
    applySelectedMode(initial);

    $('#ice-mode-toggle').on('click', '.ice-mode-btn', function() {
      if ($(this).prop('disabled')) {
        return;
      }
      const mode = $(this).data('mode');
      applySelectedMode(mode);
    });
  }

  function collectInitialTableUrls() {
    const urls = new Set();
    $('#table-ice td[data-id_purchase]').each(function() {
      const url = $(this).attr('data-id_purchase');
      if (url) {
        urls.add(url);
      }
    });
    return urls;
  }

  seenJobItemUrls = collectInitialTableUrls();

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

  function renderJobState(job) {
    if (!job) {
      return;
    }

    const isRunning = Boolean(job.is_running);
    const status = job.status || 'idle';

    $('#ice-status-badge')
      .removeClass('ice-badge-idle ice-badge-running ice-badge-completed ice-badge-blocked ice-badge-cancelled ice-badge-error')
      .addClass('ice-badge-' + status)
      .text(STATUS_LABELS[status] || status);

    if (job.proxy_enabled) {
      $('#ice-proxy-badge').show();
    } else {
      $('#ice-proxy-badge').hide();
    }

    $('#ice-btn-start').prop('disabled', isRunning);
    $('#ice-btn-cancel').prop('disabled', !isRunning);
    $('#ice-mode-toggle .ice-mode-btn').prop('disabled', isRunning);
    if (isRunning && (job.search_mode === 'local' || job.search_mode === 'server') && selectedSearchMode !== job.search_mode) {
      applySelectedMode(job.search_mode);
    }

    const $progressBar = $('#ice-progress-bar');
    if (isRunning) {
      $progressBar.addClass('ice-progress-running');
    } else {
      $progressBar.removeClass('ice-progress-running');
    }

    const hasProgress = isRunning || status === 'completed' || status === 'blocked' || status === 'cancelled' || status === 'error';
    if (hasProgress) {
      $('#ice-progress-wrap').show();
      const pct = Math.max(0, Math.min(100, Number(job.progress_percent || 0)));
      $progressBar.css('width', pct + '%');
      $('#ice-progress-pct').text(pct.toFixed(1).replace(/\.0$/, '') + '%');

      let modeStatsPart = '';
      if (job.search_mode === 'local' && job.total_pages) {
        modeStatsPart = 'Страниц: ' + (job.completed_pages || 0) + '/' + job.total_pages + ' · ';
      } else if (job.total_keywords) {
        modeStatsPart = 'Ключевые слова: ' + (job.completed_keywords || 0) + '/' + job.total_keywords + ' · ';
      }
      const savedPart = 'Новых сохранено: ' + (job.new_saved_items || 0);
      $('#ice-stage-text').text(modeStatsPart + (job.stage || '') + ' · ' + savedPart);

      const etaParts = [];
      if (isRunning) {
        etaParts.push('Прошло: ' + formatDuration(job.elapsed_seconds || 0));
        if (job.eta_seconds !== null && job.eta_seconds !== undefined) {
          etaParts.push('Осталось ~' + formatDuration(job.eta_seconds));
        }
      } else if (job.elapsed_seconds !== null && job.elapsed_seconds !== undefined) {
        etaParts.push('Длительность: ' + formatDuration(job.elapsed_seconds));
      }
      $('#ice-eta-text').text(etaParts.join(' · '));
    } else {
      $('#ice-progress-wrap').hide();
    }

    const msg = job.error || job.warning;
    if (msg) {
      $('#ice-warning-box')
        .css({
          background: job.error ? '#fef2f2' : '#fffbeb',
          borderColor: job.error ? '#ef4444' : '#f59e0b',
          color: job.error ? '#991b1b' : '#92400e',
        })
        .text(msg)
        .show();
    } else {
      $('#ice-warning-box').hide().text('');
    }

    if (Array.isArray(job.items) && job.items.length > 0) {
      let added = false;
      const tableIce = $('#table-ice').DataTable();
      job.items.forEach(function(item) {
        if (!item || !item.url || seenJobItemUrls.has(item.url)) {
          return;
        }
        seenJobItemUrls.add(item.url);
        const row = step(item);
        tableIce.row.add(row);
        added = true;
      });
      if (added) {
        tableIce.draw(false);
      }
    }

    if (isRunning) {
      ensurePolling();
    } else {
      stopPolling();
    }
  }

  function pollStatusOnce() {
    $.ajax({
      url: '/status_ice/',
      type: 'GET',
      dataType: 'json',
      success: function(job) {
        renderJobState(job);
      }
    });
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

  function step(item){
    let row = document.createElement('tr');

    let nameCompanyCell = document.createElement('td');
    nameCompanyCell.setAttribute('data-name_company', item.name_company);
    nameCompanyCell.textContent = item.name_company;
    row.appendChild(nameCompanyCell);

    let payerNumberCell = document.createElement('td');
    payerNumberCell.setAttribute('data-payer_number', item.payer_number);
    payerNumberCell.textContent = item.payer_number;
    row.appendChild(payerNumberCell);

    let mainNamePurchaseCell = document.createElement('td');
    mainNamePurchaseCell.setAttribute('data-main_name_purchase', item.main_name_purchase);
    mainNamePurchaseCell.textContent = item.main_name_purchase;
    row.appendChild(mainNamePurchaseCell);

    let idPurchaseCell = document.createElement('td');
    idPurchaseCell.setAttribute('data-id_purchase', item.url);
    idPurchaseCell.textContent = item.url;
    row.appendChild(idPurchaseCell);

    let priceCell = document.createElement('td');
    priceCell.setAttribute('data-price', item.price);
    priceCell.textContent = item.price;
    row.appendChild(priceCell);

    let locationCell = document.createElement('td');
    locationCell.setAttribute('data-location', item.location);
    locationCell.textContent = item.location;
    row.appendChild(locationCell);

    return row;
  }

  function completeFunction(id_list){
   $.ajax({
        url: "/complete_ice/",
        type: "POST",
        data: {
            id_list: id_list,
        },
        dataType: "json",
        success: function(response) {
            let tableIce = $('#table-ice').DataTable();
            tableIce.clear();
            seenJobItemUrls = new Set();
            response.parser_ice.forEach(function(item) {
                let row = step(item);
                seenJobItemUrls.add(item.url);
                tableIce.row.add(row);
            });
            tableIce.draw();
        }
    });
  }

  function deleteAllFunction() {
    $.ajax({
        url: "/delete_all_ice/",
        type: "GET",
        dataType: "json",
        success: function(response) {
            let tableIce = $('#table-ice').DataTable();
            tableIce.clear();
            seenJobItemUrls = new Set();
            tableIce.draw();
        }
    });
  }

  function start(){
    const modeToSend = selectedSearchMode || 'local';
    $.ajax({
        url: "/data_ice/",
        type: "POST",
        data: {
            search_mode: modeToSend,
        },
        dataType: "json",
        success: function(response) {
            if (response.job) {
                renderJobState(response.job);
            }
        },
        error: function(xhr) {
            const resp = xhr.responseJSON;
            if (resp && resp.error) {
                $('#ice-warning-box')
                  .css({background: '#fef2f2', borderColor: '#ef4444', color: '#991b1b'})
                  .text(resp.error)
                  .show();
            }
        }
    });
  }

  function cancelIceJob(){
    $.ajax({
        url: "/cancel_ice/",
        type: "POST",
        dataType: "json",
        success: function(response) {
            if (response.job) {
                renderJobState(response.job);
            }
        }
    });
  }

  function completeFunctionAll(){
    $.ajax({
        url: "/complete_all_ice/",
        type: "GET",
        dataType: "json",
        success: function(response) {
            let tableIce = $('#table-ice').DataTable();
            tableIce.clear();
            seenJobItemUrls = new Set();
            tableIce.draw();
        }
    });
  }

  $('#ice-btn-start').on('click', function() {
    start();
  });

  $('#ice-btn-cancel').on('click', function() {
    cancelIceJob();
  });

  // При открытии или перезагрузке страницы сразу проверяем, не идёт ли уже фоновая задача
  initModeToggle('local');
  pollStatusOnce();

});
