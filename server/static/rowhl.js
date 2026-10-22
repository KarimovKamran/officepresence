/* Подсветка ряда сотрудника: клик по имени подсвечивает весь ряд, повторный клик (или клик по другому имени) снимает/переносит.
   Общий для календарей ассистентов, HR и публичного. Выбор переживает перерисовку таблицы и перезагрузку страницы вкладки. */
(function () {
    var table = document.querySelector('table.cal');
    if (!table) return;
    var STORE = 'rowhl:' + location.pathname, current = null;
    function load() { try { return sessionStorage.getItem(STORE) || null; } catch (e) { return null; } }
    function save(v) { try { if (v) sessionStorage.setItem(STORE, v); else sessionStorage.removeItem(STORE); } catch (e) {} }
    function keyOf(tr) { return tr.dataset.emp ? 'e' + tr.dataset.emp : (tr.dataset.name ? 'n' + tr.dataset.name : null); }
    function isPerson(tr) { return tr && tr.parentNode && tr.parentNode.tagName === 'TBODY' && !tr.classList.contains('holiday-row') && keyOf(tr) !== null; }
    function paint() {
        var found = false;
        table.querySelectorAll('tbody tr').forEach(function (tr) {
            var on = current !== null && isPerson(tr) && keyOf(tr) === current;
            tr.classList.toggle('row-hl', on); if (on) found = true;
        });
        return found;
    }
    table.addEventListener('click', function (ev) {
        var td = ev.target.closest('td.name-col'); if (!td) return;
        var tr = td.parentNode; if (!isPerson(tr)) return;
        var k = keyOf(tr); current = (current === k) ? null : k; save(current); paint();
    });
    new MutationObserver(function () { if (current !== null) paint(); }).observe(table, { childList: true });   // таблицу перестроили — подсветка остаётся
    current = load(); if (current !== null) paint();
})();
