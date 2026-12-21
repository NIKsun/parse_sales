$(document).ready(function() {

  let table = $('#table-zaku').DataTable({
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

  let jobPanel = null;
  if (window.ParserJobPanel) {
    jobPanel = window.ParserJobPanel.createJobPanel({
      panelSelector: '#zaku-panel',
      tableSelector: '#table-zaku',
      startUrl: '/data_zaku/',
      statusUrl: '/status_zaku/',
      cancelUrl: '/cancel_zaku/',
      getItemKey: function(item) { return item.url; },
      buildRow: step,
    });
  }

  function completeFunction(id_list){
   $.ajax({
        url: "/complete_zaku/",
        type: "POST",
        data: {
            id_list: id_list,
        },
        dataType: "json",
        success: function(response) {
            table.clear();
            let remainingUrls = [];
            response.parser_zaku.forEach(function(item) {
                let row = step(item);
                remainingUrls.push(item.url);
                table.row.add(row);
            });
            table.draw();
            updateSelectionButtons();
            if (jobPanel) {
                jobPanel.resetSeenKeys(remainingUrls);
                jobPanel.ignoreKeys(id_list);
            }
        }
    });
  }

  function deleteAllFunction() {
    const removedKeys = jobPanel ? Array.from(jobPanel.collectTableKeys()) : [];
    $.ajax({
        url: "/delete_all_zaku/",
        type: "GET",
        dataType: "json",
        success: function(response) {
            table.clear().draw();
            if (jobPanel) {
                jobPanel.resetSeenKeys([]);
                jobPanel.ignoreKeys(removedKeys);
            }
        }
    });
  }

  function completeFunctionAll(){
    const removedKeys = jobPanel ? Array.from(jobPanel.collectTableKeys()) : [];
    $.ajax({
        url: "/complete_all_zaku/",
        type: "GET",
        dataType: "json",
        success: function(response) {
            table.clear().draw();
            if (jobPanel) {
                jobPanel.resetSeenKeys([]);
                jobPanel.ignoreKeys(removedKeys);
            }
        }
    });
  }

});
