$(document).ready(function() {

  let table = $('#table').DataTable({
    "pageLength": 100,
    "order": [[0, 'asc']],
    "ordering": true,
    columns: [
        {title: "Имя компании"},
        {title: 'УНП'},
        {title: "Предмет"},
        {title: "Регистрационный номер"},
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
            text: 'Delete',
            name: 'delete',
            className: 'button-table',
            enabled: false,
            action: function (e, dt, node, config) {
                let selectedIds = [];
                let selectedRows = dt.rows({selected: true}).nodes();
                selectedRows.each(function(row) {
                    let tdElement = row.querySelector('td[data-id_purchase]');
                    if (tdElement) {
                        selectedIds.push(tdElement.getAttribute('data-id_purchase'));
                    }
                });
                deleteFunction(selectedIds);
            }
        },
        {
            text: 'Delete all',
            className: 'button-table',
            action: function (e, dt, node, config) {
                deleteAllFunction();
            }
        },
        {
            text: 'Скопировать',
            name: 'copy',
            className: 'button-table',
            enabled: false,
            action: function (e, dt, node, config) {
                window.ParserTableActions.copyRows(node, config, dt.rows({selected: true, order: 'applied'}));
            }
        },
        {
            text: 'Скопировать всё',
            name: 'copyAll',
            className: 'button-table',
            action: function (e, dt, node, config) {
                window.ParserTableActions.copyRows(node, config, dt.rows({order: 'applied'}));
            }
        },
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
    ]
  });

  const updateSelectionButtons = window.ParserTableActions.trackSelection(table, ['delete', 'copy', 'complete']);

  function step(item){
    let row = document.createElement('tr');

    let nameCompanyCell = document.createElement('td');
    nameCompanyCell.setAttribute('data-name_company', item.name_company);
    nameCompanyCell.textContent = item.name_company;
    row.appendChild(nameCompanyCell);

    let payerNumberCell = document.createElement('td');
    payerNumberCell.setAttribute('data-payer-number', item.payer_number);
    payerNumberCell.textContent = item.payer_number;
    row.appendChild(payerNumberCell);

    let namePurchaseCell = document.createElement('td');
    namePurchaseCell.setAttribute('data-name_purchase', item.name_purchase);
    namePurchaseCell.textContent = item.name_purchase;
    row.appendChild(namePurchaseCell);

    let idPurchaseCell = document.createElement('td');
    idPurchaseCell.setAttribute('data-id_purchase', item.id_purchase);
    idPurchaseCell.textContent = item.id_purchase;
    row.appendChild(idPurchaseCell);

    let priceCell = document.createElement('td');
    priceCell.setAttribute('data-price', item.price);
    priceCell.textContent = item.price;
    row.appendChild(priceCell);

    let dateCell = document.createElement('td');
    dateCell.setAttribute('data-date', item.date);
    dateCell.textContent = item.date;
    row.appendChild(dateCell);

    return row;
  }

  let jobPanel = null;
  if (window.ParserJobPanel) {
    jobPanel = window.ParserJobPanel.createJobPanel({
      panelSelector: '#butb-panel',
      tableSelector: '#table',
      startUrl: '/data_butb/',
      statusUrl: '/status_butb/',
      cancelUrl: '/cancel_butb/',
      getItemKey: function(item) { return item.id_purchase; },
      buildRow: step,
    });
  }

  function completeFunction(id_list){
   $.ajax({
        url: "/complete_butb/",
        type: "POST",
        data: {
            id_list: id_list,
        },
        dataType: "json",
        success: function(response) {
            table.clear();
            let remainingIds = [];
            response.parser.forEach(function(item) {
                let row = step(item);
                remainingIds.push(item.id_purchase);
                table.row.add(row);
            });
            table.draw();
            updateSelectionButtons();
            if (jobPanel) {
                jobPanel.resetSeenKeys(remainingIds);
                jobPanel.ignoreKeys(id_list);
            }
        }
    });
  }

  function deleteFunction(id_list) {
    $.ajax({
        url: "/delete_butb/",
        type: "POST",
        data: {
            id_list: id_list,
        },
        dataType: "json",
        success: function(response) {
            table.clear().draw();
            let remainingIds = [];
            response.parser.forEach(function(item) {
                let row = step(item);
                remainingIds.push(item.id_purchase);
                table.row.add(row);
            });
            table.draw();
            updateSelectionButtons();
            if (jobPanel) {
                jobPanel.resetSeenKeys(remainingIds);
                jobPanel.ignoreKeys(id_list);
            }
        },
    });
  }

  function deleteAllFunction() {
    const removedKeys = jobPanel ? Array.from(jobPanel.collectTableKeys()) : [];
    $.ajax({
        url: "/delete_all_butb/",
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
