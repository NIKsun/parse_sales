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
            name: 'complete',
            className: 'button-table',
            enabled: false,
            action: function (e, dt, node, config){

                let selectedIds = [];
                let selectedRows = dt.rows({selected: true}).nodes();
                selectedRows.each(function(row) {
                    let tdElement = row.querySelector('td[data-id_purchase]');
                    if (tdElement) {
                        selectedIds.push(tdElement.getAttribute('data-id_purchase'));
                    }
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
            text: 'Скопировать',
            name: 'copy',
            className: 'button-table',
            enabled: false,
            action: function (e, dt, node, config){

                window.ParserTableActions.copyRows(node, config, dt.rows({selected: true, order: 'applied'}));

            }
        },
        {
            text: 'Скопировать всё',
            name: 'copyAll',
            className: 'button-table',
            action: function (e, dt, node, config){

                window.ParserTableActions.copyRows(node, config, dt.rows({order: 'applied'}));

            }
        },
        {
            text: 'Завершить всё',
            className: 'button-table',
            action: function (e, dt, node, config){

                completeFunctionAll();

            }
        },
    ]
  });

  const updateSelectionButtons = window.ParserTableActions.trackSelection(table, ['complete', 'copy']);

  let selectedSearchMode = null;
  let currentRunningMode = null;
  let selectedDurationMin = null;
  let userEditedDuration = false;
  const MODE_STORAGE_KEY = 'iceTradeSearchMode';
  const DURATION_STORAGE_KEY = 'iceTradeTargetDurationMin';

  function formatDurationValue(val) {
    const num = Number(val);
    if (!Number.isFinite(num) || num < 0) {
      return '60';
    }
    const clamped = Math.min(720, num);
    return Number.isInteger(clamped) ? String(clamped) : String(Number(clamped.toFixed(1)));
  }

  function applyDurationValue(val, persist) {
    const formatted = formatDurationValue(val);
    selectedDurationMin = Number(formatted);
    $('#ice-target-duration').val(formatted);
    if (persist) {
      userEditedDuration = true;
      try {
        window.localStorage.setItem(DURATION_STORAGE_KEY, formatted);
      } catch (e) {}
    }
  }

  function initDurationInput() {
    let storedDuration = null;
    try {
      storedDuration = window.localStorage.getItem(DURATION_STORAGE_KEY);
    } catch (e) {}

    if (storedDuration !== null && storedDuration !== '') {
      applyDurationValue(storedDuration, false);
      userEditedDuration = true;
    } else {
      applyDurationValue(60, false);
    }

    $('#ice-target-duration').on('input change', function() {
      if ($(this).prop('disabled')) {
        return;
      }
      const raw = $(this).val();
      if (raw === '' || raw === null) {
        return;
      }
      const parsed = Number(raw);
      if (Number.isFinite(parsed) && parsed >= 0 && parsed <= 720) {
        selectedDurationMin = parsed;
        userEditedDuration = true;
        try {
          window.localStorage.setItem(DURATION_STORAGE_KEY, formatDurationValue(parsed));
        } catch (e) {}
      }
    }).on('blur', function() {
      if ($(this).prop('disabled')) {
        return;
      }
      applyDurationValue($(this).val(), true);
    });
  }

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
    idPurchaseCell.appendChild(window.ParserTableActions.createLink(item.url));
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

  initModeToggle('local');
  initDurationInput();

  let jobPanel = window.ParserJobPanel.createJobPanel({
    panelSelector: '#ice-panel',
    tableSelector: '#table-ice',
    startUrl: '/data_ice/',
    statusUrl: '/status_ice/',
    cancelUrl: '/cancel_ice/',
    getItemKey: function(item) { return item.url; },
    buildRow: step,
    getStartPayload: function() {
      const rawDur = $('#ice-target-duration').val();
      if (rawDur !== '' && rawDur !== null && rawDur !== undefined) {
        applyDurationValue(rawDur, true);
      }
      return {
        search_mode: selectedSearchMode || 'local',
        target_duration_min: selectedDurationMin !== null ? selectedDurationMin : 60,
      };
    },
    formatStatsPrefix: function(job) {
      if (job.search_mode === 'local' && job.total_pages) {
        return 'Страниц: ' + (job.completed_pages || 0) + '/' + job.total_pages + ' · ';
      }
      if (job.total_keywords) {
        return 'Ключевые слова: ' + (job.completed_keywords || 0) + '/' + job.total_keywords + ' · ';
      }
      return '';
    },
    onRenderJob: function(job) {
      const isRunning = Boolean(job.is_running);
      if (job.proxy_enabled) {
        $('#ice-proxy-badge').show();
      } else {
        $('#ice-proxy-badge').hide();
      }
      $('#ice-mode-toggle .ice-mode-btn').prop('disabled', isRunning);
      $('#ice-target-duration').prop('disabled', isRunning);
      if (isRunning || !userEditedDuration) {
        if (job.target_duration_min !== null && job.target_duration_min !== undefined) {
          applyDurationValue(job.target_duration_min, false);
        }
      }
      if (isRunning && (job.search_mode === 'local' || job.search_mode === 'server') && selectedSearchMode !== job.search_mode) {
        applySelectedMode(job.search_mode);
      }
      currentRunningMode = isRunning ? job.search_mode : null;
    },
  });

  function completeFunction(id_list){
   $.ajax({
        url: "/complete_ice/",
        type: "POST",
        data: {
            id_list: id_list,
        },
        dataType: "json",
        success: function(response) {
            table.clear();
            let remainingUrls = [];
            response.parser_ice.forEach(function(item) {
                let row = step(item);
                remainingUrls.push(item.url);
                table.row.add(row);
            });
            table.draw();
            updateSelectionButtons();
            jobPanel.resetSeenKeys(remainingUrls);
            jobPanel.ignoreKeys(id_list);
        }
    });
  }

  function deleteAllFunction() {
    const removedKeys = Array.from(jobPanel.collectTableKeys());
    $.ajax({
        url: "/delete_all_ice/",
        type: "GET",
        dataType: "json",
        success: function(response) {
            table.clear().draw();
            jobPanel.resetSeenKeys([]);
            jobPanel.ignoreKeys(removedKeys);
        }
    });
  }

  function completeFunctionAll(){
    const removedKeys = Array.from(jobPanel.collectTableKeys());
    $.ajax({
        url: "/complete_all_ice/",
        type: "GET",
        dataType: "json",
        success: function(response) {
            table.clear().draw();
            jobPanel.resetSeenKeys([]);
            jobPanel.ignoreKeys(removedKeys);
        }
    });
  }

});
