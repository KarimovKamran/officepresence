/* "Наша команда": поиск по карточкам и сторона, в которую карточка увеличивается при наведении. */
(function () {
    var cards = Array.prototype.slice.call(document.querySelectorAll('.tc'));
    var box = document.getElementById('team-search');
    var counter = document.getElementById('team-count');
    var none = document.getElementById('team-none');
    function norm(s) { return (s || '').toLowerCase().replace(/ё/g, 'е'); }
    function apply() {
        var q = norm(box ? box.value : '').trim(), shown = 0;
        cards.forEach(function (c) {
            var ok = !q || norm(c.getAttribute('data-search')).indexOf(q) !== -1;
            c.hidden = !ok;
            if (ok) shown++;
        });
        document.querySelectorAll('.ts-sub').forEach(function (s) { s.hidden = !s.querySelector('.tc:not([hidden])'); });
        if (counter) counter.textContent = (window.TEAM_COUNT_TEXT || '{n}').replace('{n}', shown);
        if (none) none.hidden = shown > 0;
    }
    if (box) box.addEventListener('input', apply);
    /* карточка растёт от ближайшего к центру экрана угла: у края страницы не вылезает за экран */
    function origin(c) {
        var r = c.getBoundingClientRect(), vw = document.documentElement.clientWidth;
        var x = Math.max(0, Math.min(1, (r.left + r.width / 2) / vw));
        var y = r.top < 200 ? 0 : 0.35;
        c.style.transformOrigin = Math.round(x * 100) + '% ' + Math.round(y * 100) + '%';
    }
    /* личный QR грузится только когда карточку впервые наводят / касаются: на странице 80+ карточек */
    function loadQr(c) {
        var img = c.querySelector('.tc-qr-img');
        if (img && !img.getAttribute('src')) img.setAttribute('src', img.getAttribute('data-src'));
    }
    cards.forEach(function (c) {
        c.addEventListener('mouseenter', function () { origin(c); loadQr(c); });
        c.addEventListener('focus', function () { origin(c); loadQr(c); });
        c.addEventListener('touchstart', function () { loadQr(c); }, { passive: true });
        /* касание: первая — увеличить (фокус), повторная — вернуть */
        c.addEventListener('click', function (e) {
            if (e.target.closest('a, button, input, select')) return;
            if (document.activeElement === c && c.classList.contains('tc-open')) { c.classList.remove('tc-open'); c.blur(); }
            else { c.classList.add('tc-open'); }
        });
        c.addEventListener('blur', function () { c.classList.remove('tc-open'); });
    });
    apply();
})();
