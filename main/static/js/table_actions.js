(function(window) {
  'use strict';

  const FLASH_MS = 1500;

  // Сводит текст ячейки к одной строке, чтобы табы и переносы не ломали таблицу при вставке.
  function cellText(element) {
    return element.textContent.replace(/\s+/g, ' ').trim();
  }

  // Строки таблицы как текст со знаками табуляции, только данные без шапки — так вставляется таблицей в Excel.
  function rowsToText(rows) {
    const lines = [];
    $(rows).each(function() {
      const cells = [];
      $(this).children('td').each(function() {
        cells.push(cellText(this));
      });
      lines.push(cells.join('\t'));
    });
    return lines.join('\r\n');
  }

  // Запасной вариант для страниц, открытых по обычному http, где navigator.clipboard недоступен.
  function legacyCopy(text) {
    const area = document.createElement('textarea');
    area.value = text;
    area.setAttribute('readonly', '');
    area.style.position = 'fixed';
    area.style.top = '-1000px';
    document.body.appendChild(area);
    area.select();
    let copied = false;
    try {
      copied = document.execCommand('copy');
    } catch (e) {
      copied = false;
    }
    document.body.removeChild(area);
    return copied;
  }

  function copyToClipboard(text) {
    if (navigator.clipboard && window.isSecureContext) {
      return navigator.clipboard.writeText(text)
        .then(function() { return true; })
        .catch(function() { return legacyCopy(text); });
    }
    return Promise.resolve(legacyCopy(text));
  }

  // На полторы секунды меняет надпись кнопки, подтверждая действие, затем возвращает прежнюю.
  // Кнопка приходит из DataTables как jQuery-объект, поэтому берём её DOM-элемент.
  function flashButton(button, originalText, message) {
    const node = button.jquery ? button[0] : button;
    const label = node.querySelector('span') || node;
    label.textContent = message;
    clearTimeout(node._flashTimer);
    node._flashTimer = setTimeout(function() {
      label.textContent = originalText;
    }, FLASH_MS);
  }

  // Копирует переданные строки таблицы и показывает результат на нажатой кнопке.
  function copyRows(node, config, rows) {
    const count = rows.count();
    if (count === 0) {
      flashButton(node, config.text, 'Нет строк');
      return;
    }
    copyToClipboard(rowsToText(rows.nodes()))
      .then(function(copied) {
        flashButton(node, config.text, copied ? ('Скопировано: ' + count) : 'Не скопировано');
      });
  }

  // Включает перечисленные кнопки, только пока в таблице есть выделенные строки.
  function trackSelection(table, names) {
    function update() {
      const hasSelection = table.rows({selected: true}).count() > 0;
      names.forEach(function(name) {
        table.button(name + ':name').enable(hasSelection);
      });
    }

    table.on('select deselect', update);
    update();
    return update;
  }

  // Ссылка в ячейке таблицы: только http(s)-адрес и в новой вкладке, иначе — обычный текст.
  function createLink(url) {
    const text = url === null || url === undefined ? '' : String(url);
    if (!/^https?:\/\//i.test(text)) {
      return document.createTextNode(text);
    }
    const link = document.createElement('a');
    link.className = 'table-link';
    link.href = text;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    link.textContent = text;
    return link;
  }

  window.ParserTableActions = {
    copyRows: copyRows,
    createLink: createLink,
    trackSelection: trackSelection,
  };
})(window);
