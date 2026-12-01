/**
 * Кабинет мастера на телефоне (Voksy Beauty, шаг 1.2): /static/master.html.
 *
 * Мастер (сотрудник с разделом «Свой журнал», вход привязан к его карточке в журнале) видит только своё:
 *   Расписание — лента дней, записи дня и свободные окна; запись: подтвердил / пришёл / не пришёл,
 *                перенести (своё свободное время), заметка, позвонить (если владелец разрешил телефоны);
 *                «Записать» — клиента к себе;
 *   Клиенты    — кто был и будет у мастера, история визитов, «Записать снова»;
 *   Доход      — заработок сегодня / за неделю / за месяц (% с визитов + оклад) и статистика за 30 дней;
 *   Профиль    — фото, «о себе», свои работы (портфолио) — их видят клиенты на странице салона.
 *   Команда    — (01.12.2026) кто работает в какой день (часы, отпуск, сколько записей — без клиентов),
 *                свой график на неделю, кому звонить (администраторы, владелец). /api/booking/me/team.
 * Уведомления на телефон (Web Push) — новая запись к мастеру и отмена его записи (services/booking_alerts.py):
 * карточка «Включите уведомления» сверху расписания. «Записать» прячется, если владелец выключил
 * «Мастер сам записывает клиентов» (booking settings master_can_book).
 * Колокольчик — новые записи и отмены за неделю. Владелец открывает ?resource_id= — «как видит мастер».
 * API: /api/booking/me* (services/master_cabinet.py). Отменить запись или увидеть чужие мастер не может.
 */
(function () {
  'use strict';
  var S = window.StartApp;
  var esc, icon;
  var TZ = 'Asia/Bishkek';
  var WD = ['пн', 'вт', 'ср', 'чт', 'пт', 'сб', 'вс'];
  var WDF = ['понедельник', 'вторник', 'среда', 'четверг', 'пятница', 'суббота', 'воскресенье'];
  var MON = ['января', 'февраля', 'марта', 'апреля', 'мая', 'июня', 'июля', 'августа', 'сентября', 'октября', 'ноября', 'декабря'];
  var MONS = ['янв', 'фев', 'мар', 'апр', 'мая', 'июн', 'июл', 'авг', 'сен', 'окт', 'ноя', 'дек'];
  var DKEYS = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'];
  var STATUS = { booked: 'Записан', confirmed: 'Подтвердил', arrived: 'Пришёл', completed: 'Завершён', no_show: 'Не пришёл', cancelled: 'Отменена' };
  function visited(s) { return s === 'arrived' || s === 'completed'; }
  var TABS = [['day', 'Записи', 'calendar'], ['team', 'Команда', 'users'], ['clients', 'Клиенты', 'contact-round'], ['money', 'Статистика', 'chart-column'], ['me', 'Профиль', 'user-round']];
  var NAV = ['day', 'team', 'money', 'me'];       // телефон: 4 вкладки + «Записать»; клиенты — из профиля
  var st = { tab: 'day', day: null, win: null, data: null, clients: null, q: '', rid: null, err: null, team: null, teamDay: null, metric: 'visits' };
  var root;

  // ── даты ──
  function keyOf(d) { return d.toLocaleDateString('en-CA', { timeZone: TZ }); }
  function parseKey(k) { var p = k.split('-'); return new Date(Date.UTC(+p[0], +p[1] - 1, +p[2], 6)); }
  function addDays(k, n) { var d = parseKey(k); d.setUTCDate(d.getUTCDate() + n); return keyOf(d); }
  function weekday(k) { return (parseKey(k).getUTCDay() + 6) % 7; }
  function hm(iso) { return new Date(iso).toLocaleTimeString('ru-RU', { timeZone: TZ, hour: '2-digit', minute: '2-digit' }); }
  function minOf(iso) { var t = hm(iso).split(':'); return +t[0] * 60 + +t[1]; }
  function toMin(t) { var p = String(t || '0:0').split(':'); return +p[0] * 60 + +(p[1] || 0); }
  function fmtMin(m) { return String(Math.floor(m / 60)).padStart(2, '0') + ':' + String(m % 60).padStart(2, '0'); }
  function today() { return keyOf(new Date()); }
  function dayLong(k) {
    var d = parseKey(k), t = today();
    var rel = k === t ? 'Сегодня' : k === addDays(t, 1) ? 'Завтра' : k === addDays(t, -1) ? 'Вчера' : '';
    var full = WDF[weekday(k)] + ', ' + d.getUTCDate() + ' ' + MON[d.getUTCMonth()];
    return rel ? rel + ', ' + full : full.charAt(0).toUpperCase() + full.slice(1);
  }
  function shortDate(iso) {
    var k = keyOf(new Date(iso)), d = parseKey(k);
    return d.getUTCDate() + ' ' + MONS[d.getUTCMonth()];
  }
  function money(v) { return Math.round(Number(v) || 0).toLocaleString('ru-RU') + ' сом'; }
  function plural(n, one, few, many) {
    var m10 = n % 10, m100 = n % 100;
    return n + ' ' + (m10 === 1 && m100 !== 11 ? one : m10 >= 2 && m10 <= 4 && (m100 < 12 || m100 > 14) ? few : many);
  }
  function ini(name) {
    var p = String(name || '?').trim().split(/\s+/);
    return ((p[0] || '?')[0] + (p[1] ? p[1][0] : '')).toUpperCase();
  }
  function ava(m, size) {
    var s = size || 40;
    var inner = m && m.photo_url ? '<img src="' + esc(m.photo_url) + '" alt="" decoding="async">' : '<b>' + esc((m && m.initials) || ini(m && m.name)) + '</b>';
    return '<span class="bk-ava" style="--c:' + esc((m && m.color) || '#2a5ce8') + ';--s:' + s + 'px">' + inner + '</span>';
  }
  function q(path) {
    if (!st.rid) return path;
    return path + (path.indexOf('?') >= 0 ? '&' : '?') + 'resource_id=' + encodeURIComponent(st.rid);
  }
  function vibrate() { try { if (navigator.vibrate) navigator.vibrate(25); } catch (e) { /* ignore */ } }

  // ── загрузка ──
  function load() {
    var win = addDays(st.day, -7);
    st.win = win;
    return S.api(q('/api/booking/me?date=' + win + '&days=28')).then(function (r) {
      if (!r.ok) {
        st.err = r;
        drawError(r);
        S.ready();
        return;
      }
      var prev = st.data;
      st.data = r.data; st.err = null;
      notifyNew(prev, r.data);
      render();
      S.ready();
    });
  }
  function inWindow(k) { return st.win && k >= st.win && k < addDays(st.win, 28); }
  function master() { return (st.data && st.data.master) || {}; }
  function bookingsOf(k) {
    return ((st.data && st.data.bookings) || []).filter(function (b) { return keyOf(new Date(b.start)) === k; })
      .sort(function (a, b) { return a.start < b.start ? -1 : 1; });
  }

  function drawError(r) {
    var d = r.data && r.data.detail;
    var code = d && d.error;
    var msg = S.apiError(r);
    root.innerHTML = '<div class="mc-empty">' + icon(code === 'master_not_linked' ? 'key-round' : 'circle-alert') +
      '<h3>' + (code === 'master_not_linked' ? 'Кабинет ещё не настроен' : code === 'master_disabled' ? 'Карточка мастера выключена' : 'Не получилось открыть') + '</h3>' +
      '<p>' + esc(msg) + '</p>' +
      '<button class="btn" type="button" data-retry>' + icon('refresh-cw') + '<span>Обновить</span></button></div>';
    S.$('[data-retry]', root).addEventListener('click', function () { load(); });
    navBar();
  }

  // Новое за время, пока страница открыта: короткое уведомление
  function notifyNew(prev, next) {
    if (!prev || !next) return;
    var seen = {};
    (prev.feed || []).forEach(function (f) { seen[f.id + f.kind] = 1; });
    var fresh = (next.feed || []).filter(function (f) { return !seen[f.id + f.kind]; });
    if (!fresh.length) return;
    var f = fresh[0];
    S.toast((f.kind === 'cancelled' ? 'Отменена запись: ' : 'Новая запись: ') + (f.client_name || 'клиент') + ', ' + f.label);
    vibrate();
  }

  // ── каркас ──
  function render() {
    if (!st.data) return;
    var m = master();
    setTitle();
    // владелец смотрит «как видит мастер»: меню владельца (касса, финансы, кошелёк) прячем — мастер его не видит
    document.body.classList.toggle('mc-previewing', !!(st.data.preview && !S.staff()));
    drawActions();
    var html = (st.data.preview && !S.staff() ? '<div class="mc-preview">' + icon('eye') + '<span>Так <b>' + esc(m.name) + '</b> видит свой кабинет. Меню, касса и деньги салона мастеру не видны.</span>' +
      '<a class="btn btn-sm" href="/static/booking.html?view=masters">К мастерам</a></div>' : '') +
      hero() +
      '<div class="mc-tabs" role="tablist">' + TABS.map(function (t) {
        return '<button type="button" role="tab" data-tab="' + t[0] + '" class="' + (st.tab === t[0] ? 'on' : '') + '">' + icon(t[2]) + '<span>' + t[1] + '</span></button>';
      }).join('') + '</div>' +
      '<div class="mc-pane" id="mc-pane"></div>';
    root.innerHTML = html;
    root.setAttribute('data-tab', st.tab);
    drawPane();
    navBar();
  }

  function hero() {
    var m = master(), e = st.data.earnings || {}, t = today();
    var list = bookingsOf(t).filter(function (b) { return b.status !== 'cancelled'; });
    var done = list.filter(function (b) { return visited(b.status); }).length;
    var next = list.filter(function (b) { return new Date(b.end) > new Date() && (b.status === 'booked' || b.status === 'confirmed'); })[0];
    var hour = +new Date().toLocaleString('en-GB', { timeZone: TZ, hour: '2-digit', hour12: false }) % 24;
    var hello = hour < 5 ? 'Доброй ночи' : hour < 12 ? 'Доброе утро' : hour < 18 ? 'Добрый день' : 'Добрый вечер';
    var pct = list.length ? Math.round(done * 100 / list.length) : 0;
    return '<section class="mc-hero" style="--c:' + esc(m.color || '#2a5ce8') + '">' +
      '<div class="mc-hero-top">' + ava(m, 52) + '<div class="mc-hello"><div class="mc-hi">' + hello + ', ' + esc(String(m.name || '').split(' ')[0]) + '</div>' +
      '<div class="mc-sub">' + esc(dayLong(t)) + (st.data.company ? ' · ' + esc(st.data.company) : '') + '</div></div></div>' +
      '<div class="mc-hero-grid">' +
      '<div class="mc-stat"><span>Записей сегодня</span><b>' + list.length + '</b><small>' + (list.length ? 'пришли ' + done + ' из ' + list.length : 'свободный день') + '</small></div>' +
      '<div class="mc-stat"><span>Заработано сегодня</span><b>' + money(e.today ? e.today.salary : 0) + '</b><small>' +
      (e.expected_today && e.expected_today.salary ? 'ещё ≈ ' + money(e.expected_today.salary) : (e.configured ? 'по вашей ставке' : 'ставку укажет администратор')) + '</small></div></div>' +
      (list.length ? '<div class="mc-bar"><i style="width:' + pct + '%"></i></div>' : '') +
      (next ? '<button type="button" class="mc-next" data-bk="' + esc(next.id) + '">' + icon('clock') + '<span>Дальше: <b>' + esc(hm(next.start)) + '</b> · ' + esc(next.client_name || 'Клиент') +
        (next.service ? ' · ' + esc(next.service) : '') + '</span>' + icon('chevron-right') + '</button>' : '') +
      heroChips() +
      '</section>';
  }

  // Виджеты под приветствием: неделя вперёд, рейтинг, визиты за 30 дней — нажатие открывает «Статистику»
  function heroChips() {
    var s = (st.data && st.data.stats) || {}, w = s.week_ahead || {}, out = [];
    out.push('<button type="button" class="mc-chip" data-goto="money">' + icon('calendar') + '<span>Неделя: <b>' + plural(w.bookings || 0, 'запись', 'записи', 'записей') +
      '</b>' + (w.work_min ? ' · загрузка ' + (w.load_pct || 0) + '%' : '') + '</span></button>');
    if (s.rating && s.rating.count) out.push('<button type="button" class="mc-chip" data-goto="money"><span class="mc-star">★</span><span><b>' + String(s.rating.avg).replace('.', ',') + '</b> · ' + plural(s.rating.count, 'оценка', 'оценки', 'оценок') + '</span></button>');
    out.push('<button type="button" class="mc-chip" data-goto="money">' + icon('trending-up') + '<span>30 дней: <b>' + plural(s.visits || 0, 'визит', 'визита', 'визитов') + '</b>' + delta(s.visits, s.prev && s.prev.visits) + '</span></button>');
    return '<div class="mc-chips">' + out.join('') + '</div>';
  }
  function delta(cur, prev) {
    if (prev == null || (!cur && !prev)) return '';
    if (!prev) return ' <i class="mc-d up">новое</i>';
    var p = Math.round(((cur || 0) - prev) * 100 / prev);
    if (!p) return ' <i class="mc-d">= как раньше</i>';
    return ' <i class="mc-d ' + (p > 0 ? 'up' : 'down') + '">' + (p > 0 ? '+' : '') + p + '%</i>';
  }

  // Когда мастер последний раз смотрел «новое». Первый заход — новым считаем только последние сутки.
  function feedSeenAt() {
    var key = 'mc_feed_seen_' + master().id, v = 0;
    try {
      v = +localStorage.getItem(key) || 0;
      if (!v) { v = Date.now() - 864e5; localStorage.setItem(key, String(v)); }
    } catch (e) { v = Date.now() - 864e5; }
    return v;
  }
  function drawActions() {
    var box = S.$('#mc-actions');
    var feed = (st.data && st.data.feed) || [];
    var seenAt = feedSeenAt();
    var unread = feed.filter(function (f) { return new Date(f.at).getTime() > seenAt; }).length;
    box.innerHTML = '<button class="btn btn-ghost btn-icon mc-bell" type="button" id="mc-bell" aria-label="Новое">' + icon('bell') +
      (unread ? '<i>' + (unread > 9 ? '9+' : unread) + '</i>' : '') + '</button>' +
      (canBook() ? '<button class="btn btn-primary btn-sm mc-desk" type="button" id="mc-new">' + icon('plus') + '<span>Записать</span></button>' : '');
    S.$('#mc-bell').addEventListener('click', openFeed);
    var nb = S.$('#mc-new');
    if (nb) nb.addEventListener('click', function () { newBooking({}); });
  }

  // своя нижняя панель на телефоне (общая панель кабинета здесь не нужна)
  function navBar() {
    var bar = document.getElementById('mc-nav');
    if (!bar) {
      bar = document.createElement('nav');
      bar.id = 'mc-nav'; bar.className = 'mc-nav'; bar.setAttribute('aria-label', 'Разделы');
      document.body.appendChild(bar);
      bar.addEventListener('click', function (e) {
        var b = e.target.closest('[data-tab]');
        if (b) { setTab(b.getAttribute('data-tab')); return; }
        if (e.target.closest('[data-fab]')) newBooking({});
      });
    }
    var nav = TABS.filter(function (t) { return NAV.indexOf(t[0]) >= 0; });
    bar.innerHTML = nav.slice(0, 2).map(navBtn).join('') +
      (canBook() ? '<button type="button" class="mc-fab" data-fab aria-label="Записать клиента">' + icon('plus') + '</button>' : '') +
      nav.slice(2).map(navBtn).join('');
    function navBtn(t) {
      return '<button type="button" data-tab="' + t[0] + '" class="' + (st.tab === t[0] ? 'on' : '') + '">' + icon(t[2]) + '<span>' + t[1] + '</span></button>';
    }
  }
  function setTab(t) {
    st.tab = t;
    if (root) root.setAttribute('data-tab', t);
    try { sessionStorage.setItem('mc_tab', t); } catch (e) { /* ignore */ }
    if (!st.data) return;
    S.$$('.mc-tabs [data-tab]', root).forEach(function (b) { b.classList.toggle('on', b.getAttribute('data-tab') === t); });
    S.$$('#mc-nav [data-tab]').forEach(function (b) { b.classList.toggle('on', b.getAttribute('data-tab') === t); });
    setTitle();
    drawPane();
    var tabs = S.$('.mc-tabs', root);
    if (tabs && tabs.getBoundingClientRect().top < 0) tabs.scrollIntoView({ block: 'start' });
  }
  var TITLES = { day: 'Мой день', team: 'Команда', clients: 'Мои клиенты', money: 'Моя статистика', me: 'Мой профиль' };
  function setTitle() {
    var el = S.$('#mc-title');
    if (el && st.data) el.textContent = st.data.preview && !S.staff() ? 'Кабинет мастера' : (TITLES[st.tab] || 'Мой день');
  }
  function canBook() { return !st.data || st.data.can_book !== false; }
  function drawPane() {
    var p = S.$('#mc-pane', root);
    if (!p) return;
    if (st.tab === 'day') p.innerHTML = pushCard() + paneDay();
    else if (st.tab === 'team') { p.innerHTML = paneTeam(); if (!st.team) loadTeam(); }
    else if (st.tab === 'clients') { p.innerHTML = paneClients(); if (!st.clients) loadClients(); }
    else if (st.tab === 'money') p.innerHTML = paneMoney();
    else p.innerHTML = paneMe();
    bindPane(p);
  }

  // ── расписание ──
  function paneDay() {
    var start = addDays(today(), -2), strip = '';
    for (var i = 0; i < 16; i++) {
      var k = addDays(start, i), d = parseKey(k);
      var n = bookingsOf(k).filter(function (b) { return b.status !== 'cancelled'; }).length;
      var off = isOff(k);
      strip += '<button type="button" class="mc-dpill' + (k === st.day ? ' on' : '') + (k === today() ? ' today' : '') + (off ? ' off' : '') + '" data-day="' + k + '">' +
        '<span class="w">' + WD[weekday(k)] + '</span><span class="d">' + d.getUTCDate() + '</span><span class="c">' + (n ? n : off ? '—' : '') + '</span></button>';
    }
    return '<div class="mc-strip" id="mc-strip">' + strip + '</div>' +
      '<div class="mc-dayh"><div><b>' + esc(dayLong(st.day)) + '</b><span>' + esc(workText(st.day)) + '</span></div>' +
      '<div class="mc-dnav"><button type="button" class="btn btn-ghost btn-icon btn-sm" data-shift="-1" aria-label="Предыдущий день">' + icon('chevron-left') + '</button>' +
      '<button type="button" class="btn btn-ghost btn-icon btn-sm" data-shift="1" aria-label="Следующий день">' + icon('chevron-right') + '</button></div></div>' +
      '<div class="mc-timeline">' + timeline(st.day) + '</div>';
  }
  function workIntervals(k) {
    if (isOff(k)) return [];
    return ((master().schedule || {})[DKEYS[weekday(k)]] || []).map(function (iv) { return [toMin(iv[0]), toMin(iv[1])]; });
  }
  function isOff(k) {
    var m = master();
    return (m.days_off || []).indexOf(k) >= 0 || !((m.schedule || {})[DKEYS[weekday(k)]] || []).length;
  }
  function workText(k) {
    var iv = workIntervals(k);
    if (!iv.length) return 'Выходной';
    return 'Работаю ' + fmtMin(iv[0][0]) + '–' + fmtMin(iv[iv.length - 1][1]) + (iv.length > 1 ? ', перерыв ' + fmtMin(iv[0][1]) + '–' + fmtMin(iv[1][0]) : '');
  }
  function timeline(k) {
    var list = bookingsOf(k);
    var active = list.filter(function (b) { return b.status !== 'cancelled'; });
    var items = [];
    list.forEach(function (b) { items.push({ t: minOf(b.start), b: b }); });
    // свободные окна ≥ 30 минут в рабочее время (сегодня — только впереди)
    var nowMin = k === today() ? minOf(new Date().toISOString()) : (k < today() ? 24 * 60 : -1);
    workIntervals(k).forEach(function (iv) {
      var cur = Math.max(iv[0], nowMin);
      active.filter(function (b) { var s = minOf(b.start); return s < iv[1] && s + b.duration_min > iv[0]; }).forEach(function (b) {
        var s = minOf(b.start);
        if (s - cur >= 30) items.push({ t: cur, gap: [cur, s] });
        cur = Math.max(cur, s + b.duration_min);
      });
      if (iv[1] - cur >= 30) items.push({ t: cur, gap: [cur, iv[1]] });
    });
    items.sort(function (a, b) { return a.t - b.t || (a.gap ? 1 : -1); });
    if (!items.length) {
      return '<div class="mc-empty sm">' + icon('calendar') + '<p>' + (isOff(k) ? 'Выходной день. Отдыхайте!' : k < today() ? 'В этот день записей не было.' : 'Записей пока нет.') + '</p>' +
        (k >= today() && canBook() ? '<button class="btn btn-sm" type="button" data-newday>' + icon('plus') + '<span>Записать клиента</span></button>' : '') + '</div>';
    }
    var nowLine = k === today() ? nowMin : -1, placed = false;
    return items.map(function (it) {
      var line = '';
      if (nowLine >= 0 && !placed && it.t >= nowLine) { placed = true; line = '<div class="mc-now"><span>' + fmtMin(nowLine) + '</span></div>'; }
      if (it.gap) {
        if (!canBook()) return line + '<div class="mc-gap ro"><span class="t">' + fmtMin(it.gap[0]) + '</span><span class="g">Свободно ' + fmtMin(it.gap[0]) + '–' + fmtMin(it.gap[1]) + ' · ' + durText(it.gap[1] - it.gap[0]) + '</span></div>';
        return line + '<button type="button" class="mc-gap" data-gap="' + fmtMin(it.gap[0]) + '">' +
          '<span class="t">' + fmtMin(it.gap[0]) + '</span><span class="g">Свободно ' + fmtMin(it.gap[0]) + '–' + fmtMin(it.gap[1]) + ' · ' + durText(it.gap[1] - it.gap[0]) + '</span>' +
          '<span class="add">' + icon('plus') + '</span></button>';
      }
      var b = it.b;
      return line + '<article class="mc-bk ' + esc(b.status) + '" data-bk="' + esc(b.id) + '" tabindex="0">' +
        '<div class="t"><b>' + esc(hm(b.start)) + '</b><span>' + esc(hm(b.end)) + '</span></div>' +
        '<div class="c"><div class="n">' + esc(b.client_name || 'Клиент') + '</div>' +
        '<div class="s">' + esc(b.service || 'Без услуги') + ' · ' + durText(b.duration_min) + (b.price != null ? ' · ' + money(b.price) : '') + '</div>' +
        (b.note ? '<div class="note">' + icon('sticky-note') + esc(b.note) + '</div>' : '') +
        (b.prepay_amount && b.status !== 'cancelled' ? '<div class="pp' + (b.prepaid ? ' ok' : '') + '">' + icon('wallet') +
          (b.prepaid ? 'Предоплата ' + money(b.prepay_amount) + ' получена' : 'Ждём предоплату ' + money(b.prepay_amount)) + '</div>' : '') + '</div>' +
        '<span class="chip ' + esc(b.status) + '">' + esc(STATUS[b.status] || b.status) + '</span></article>';
    }).join('') + (nowLine >= 0 && !placed && nowLine < 24 * 60 ? '<div class="mc-now"><span>' + fmtMin(nowLine) + '</span></div>' : '');
  }
  function durText(m) { return m >= 60 ? (Math.floor(m / 60) + ' ч' + (m % 60 ? ' ' + (m % 60) + ' мин' : '')) : m + ' мин'; }

  // ── клиенты ──
  function loadClients() {
    S.api(q('/api/booking/me/clients')).then(function (r) {
      st.clients = r.ok ? r.data.clients : [];
      if (st.tab === 'clients') drawPane();
    });
  }
  function paneClients() {
    if (!st.clients) return '<div class="skeleton" style="height:64px;border-radius:14px;margin-bottom:8px"></div><div class="skeleton" style="height:64px;border-radius:14px"></div>';
    var list = st.clients.filter(function (c) { return !st.q || (c.name || '').toLowerCase().indexOf(st.q) >= 0 || (c.phone || '').indexOf(st.q) >= 0; });
    return '<div class="mc-search">' + icon('search') + '<input type="search" id="mc-q" placeholder="Найти клиента" value="' + esc(st.q) + '"></div>' +
      (st.clients.length ? '<div class="mc-count">' + plural(st.clients.length, 'клиент', 'клиента', 'клиентов') + '</div>' : '') +
      (list.length ? '<div class="mc-clients">' + list.map(function (c, i) {
        return '<button type="button" class="mc-cl" data-cl="' + i + '"><span class="mc-ini">' + esc(ini(c.name)) + '</span>' +
          '<span class="b"><b>' + esc(c.name) + '</b><span>' + (c.visits ? plural(c.visits, 'визит', 'визита', 'визитов') : 'ещё не был') +
          (c.last_visit ? ' · был ' + esc(shortDate(c.last_visit)) : '') + (c.no_show ? ' · неявок ' + c.no_show : '') + '</span></span>' +
          (c.next_visit ? '<span class="nx">' + esc(shortDate(c.next_visit)) + '<small>' + esc(hm(c.next_visit)) + '</small></span>' : '') + '</button>';
      }).join('') + '</div>' : '<div class="mc-empty sm">' + icon('users') + '<p>' + (st.q ? 'Никого не нашли.' : 'Здесь появятся ваши клиенты — все, кто записывался к вам.') + '</p></div>');
  }
  function filteredClients() {
    return (st.clients || []).filter(function (c) { return !st.q || (c.name || '').toLowerCase().indexOf(st.q) >= 0 || (c.phone || '').indexOf(st.q) >= 0; });
  }
  function openClient(c) {
    var dlg = S.dialog({
      title: c.name,
      body: '<div class="mc-cstats"><div><b>' + c.visits + '</b><span>визитов</span></div><div><b>' + money(c.spent) + '</b><span>оплачено</span></div>' +
        '<div><b>' + (c.no_show || 0) + '</b><span>неявок</span></div></div>' +
        (c.phone ? '<a class="btn btn-sm" href="tel:' + esc(c.phone) + '" style="margin-bottom:12px">' + icon('phone') + '<span>' + esc(c.phone) + '</span></a>' : '') +
        (c.next_visit ? '<div class="mc-note-in">' + icon('calendar') + '<span>Следующий визит: <b>' + esc(dayLong(keyOf(new Date(c.next_visit)))) + ', ' + esc(hm(c.next_visit)) + '</b></span></div>' : '') +
        '<div class="mc-hist">' + (c.history || []).map(function (h) {
          return '<div class="mc-hrow ' + esc(h.status) + '"><span class="d">' + esc(shortDate(h.start)) + '</span><span class="b"><b>' + esc(h.service || 'Без услуги') + '</b>' +
            (h.note ? '<small>' + esc(h.note) + '</small>' : '') + '</span><span class="chip ' + esc(h.status) + '">' + esc(h.status_title) + '</span></div>';
        }).join('') + '</div>',
      foot: '<button class="btn" type="button" data-c>Закрыть</button><button class="btn btn-primary" type="button" data-again>' + icon('calendar-plus') + '<span>Записать снова</span></button>'
    });
    S.$('[data-c]', dlg.el).addEventListener('click', dlg.close);
    S.$('[data-again]', dlg.el).addEventListener('click', function () {
      dlg.close();
      newBooking({ name: c.name, phone: c.phone || '', contact_id: c.contact_id });
    });
  }

  // ── доход и статистика ──
  function paneMoney() {
    var e = st.data.earnings || {}, s = st.data.stats || {};
    function card(key, title) {
      var x = e[key] || {};
      return '<div class="mc-money"><span>' + title + '</span><b>' + money(x.salary) + '</b><small>' + plural(x.visits || 0, 'визит', 'визита', 'визитов') + ' · выручка ' + money(x.revenue) + '</small></div>';
    }
    var maxTop = Math.max.apply(null, [1].concat((s.top_services || []).map(function (t) { return t.count; })));
    return statsBlock(s) +
      '<h3 class="mc-h3">Мой заработок</h3>' +
      '<div class="mc-moneys">' + card('today', 'Сегодня') + card('week', 'Эта неделя') + card('month', 'Этот месяц') + '</div>' +
      (e.expected_today && e.expected_today.visits ? '<div class="mc-note-in good">' + icon('trending-up') + '<span>Сегодня ещё ' + plural(e.expected_today.visits, 'запись', 'записи', 'записей') +
        ' — это ≈ <b>' + money(e.expected_today.salary) + '</b> к заработку.</span></div>' : '') +
      payrollBlock(e.payroll) +
      '<div class="mc-how">' + icon('info') + '<span>' + (e.configured ? 'Ваша ставка: <b>' + esc(e.scheme_text) + '</b>. Процент — с оплаченных услуг (пока салон не работает через кассу — с визитов «пришёл»), материалы не вычитаются' +
        (e.pay_shift ? '; выход отмечает администратор' : '') + '.'
        : 'Администратор ещё не указал вашу ставку — заработок появится, как только он её внесёт. Выручку по визитам видно уже сейчас.') + '</span></div>' +

      (s.rating ? '<h3 class="mc-h3">Отзывы клиентов</h3><div class="mc-rv"><div class="mc-rv-top"><b>' + String(s.rating.avg).replace('.', ',') +
        '</b><span class="mc-stars">' + stars(s.rating.avg) + '</span><small>' + plural(s.rating.count, 'оценка', 'оценки', 'оценок') + '</small></div>' +
        (s.reviews || []).map(function (r) {
          return '<div class="mc-rv-it"><div class="mc-rv-h"><span class="mc-stars">' + stars(r.score) + '</span><span>' + esc(r.author || 'Клиент') +
            (r.date ? ' · ' + esc(shortDate(r.date)) : '') + '</span></div><p>' + esc(r.text) + '</p></div>';
        }).join('') + '</div>' : '') +
      ((s.top_services || []).length ? '<h3 class="mc-h3">Чаще всего делаете</h3><div class="mc-top">' + s.top_services.map(function (t) {
        return '<div class="mc-trow"><span class="n">' + esc(t.title) + '</span><span class="bar"><i style="width:' + Math.round(t.count * 100 / maxTop) + '%"></i></span><b>' + t.count + '</b></div>';
      }).join('') + '</div>' : '');
  }
  // Моя статистика (01.12.2026): цифры за 30 дней со сравнением с прошлыми 30, график по дням, неделя вперёд,
  // дни недели. Только свои записи — данные считает сервер по этому мастеру (master_cabinet.stats).
  function statsBlock(s) {
    var w = s.week_ahead || {}, pv = s.prev || {};
    var html = '<div class="mc-week-ahead"><div class="h">' + icon('calendar') + '<b>Ближайшие 7 дней</b><span>' + plural(w.bookings || 0, 'запись', 'записи', 'записей') + '</span></div>' +
      (w.work_min ? '<div class="mc-load"><i style="width:' + Math.min(100, w.load_pct || 0) + '%"></i></div><div class="mc-load-t"><span>Загрузка по графику</span><b>' + (w.load_pct || 0) + '%</b></div>'
        : '<div class="mc-load-t"><span>На неделю нет рабочих часов в графике</span></div>') + '</div>' +
      '<h3 class="mc-h3">Мои цифры <small>за 30 дней · к прошлым 30</small></h3>' +
      '<div class="mc-kpis">' +
      kpi2('Визитов', s.visits || 0, delta(s.visits, pv.visits)) +
      kpi2('Выручка с моих услуг', money(s.revenue || 0), delta(s.revenue, pv.revenue)) +
      kpi('Средний чек', s.avg_check ? money(s.avg_check) : '—') +
      kpi('Новых клиентов', s.new_clients || 0, s.clients ? 'из ' + s.clients : '') +
      kpi('Вернулись', (s.returning_pct || 0) + '%', s.clients ? s.returning + ' из ' + s.clients : '') +
      kpi('Неявки', (s.no_show_pct || 0) + '%', s.no_show ? plural(s.no_show, 'раз', 'раза', 'раз') : '', s.no_show_pct > 15 ? 'bad' : '') + '</div>';
    var ser = s.series || [];
    if (ser.length) {
      var key = st.metric === 'revenue' ? 'revenue' : 'visits';
      var max = Math.max.apply(null, [1].concat(ser.map(function (x) { return x[key]; })));
      var total = ser.reduce(function (a, x) { return a + (x[key] || 0); }, 0);
      html += '<div class="mc-chart-card"><div class="mc-chart-h"><b>По дням</b>' +
        '<div class="mc-seg"><button type="button" data-metric="visits" class="' + (key === 'visits' ? 'on' : '') + '">Визиты</button>' +
        '<button type="button" data-metric="revenue" class="' + (key === 'revenue' ? 'on' : '') + '">Выручка</button></div></div>' +
        (total ? '<div class="mc-chart" role="img" aria-label="' + esc((key === 'visits' ? 'Визиты' : 'Выручка') + ' по дням за 30 дней') + '">' + ser.map(function (x) {
          var d = parseKey(x.date), v = x[key] || 0;
          var tip = d.getUTCDate() + ' ' + MONS[d.getUTCMonth()] + ': ' + (key === 'visits' ? plural(v, 'визит', 'визита', 'визитов') : money(v));
          return '<span class="col' + (x.date === today() ? ' today' : '') + '" title="' + esc(tip) + '"><i style="height:' + (v ? Math.max(4, Math.round(v * 100 / max)) : 0) + '%"></i></span>';
        }).join('') + '</div><div class="mc-chart-x"><span>' + esc(shortDate(ser[0].date + 'T12:00:00')) + '</span><span>' + esc(shortDate(ser[Math.floor(ser.length / 2)].date + 'T12:00:00')) +
          '</span><span>сегодня</span></div>'
          : '<div class="mc-empty sm"><p>За 30 дней пока нет визитов — график появится с первыми «пришёл».</p></div>') + '</div>';
    }
    var wd = s.weekdays || [];
    if (wd.some(function (x) { return x.visits; })) {
      var wmax = Math.max.apply(null, wd.map(function (x) { return x.visits; }));
      html += '<div class="mc-wdays">' + wd.map(function (x) {
        return '<div class="' + (x.day === s.best_weekday ? 'best' : '') + '"><span class="bar"><i style="height:' + (x.visits ? Math.max(6, Math.round(x.visits * 100 / wmax)) : 0) + '%"></i></span><b>' + x.visits + '</b><small>' + x.day + '</small></div>';
      }).join('') + '</div>' + (s.best_weekday ? '<div class="hint" style="margin:6px 2px 0">Больше всего визитов — по дням «' + esc(s.best_weekday) + '».</div>' : '');
    }
    return html;
  }
  function kpi2(t, v, d) { return '<div class="mc-kpi"><span>' + esc(t) + '</span><b>' + esc(v) + '</b>' + (d ? '<small>' + d + '</small>' : '') + '</div>'; }

  // Зарплата за месяц (шаг 3.3): начислено, премии, штрафы с причиной, авансы, выплаты — «К выплате»
  function payrollBlock(p) {
    if (!p || (!p.accrued && !p.paid && !p.advances && !(p.adjustments || []).length)) return '';
    var rows = '<div><span>Начислено' + (p.label ? ' за ' + esc(p.label) : '') + '</span><b>' + money(p.accrued) + '</b></div>';
    if (p.shifts && p.shifts.count) rows += '<div class="sub"><span>в том числе выходы · ' + plural(p.shifts.count, 'день', 'дня', 'дней') + '</span><b>' + money(p.shifts.amount) + '</b></div>';
    (p.adjustments || []).forEach(function (a) {
      var minus = a.kind !== 'bonus';
      rows += '<div class="' + (a.kind === 'fine' ? 'bad' : a.kind === 'bonus' ? 'good' : '') + '"><span>' + esc(a.title) + ' · ' + esc(shortDate(a.day)) + (a.comment ? ' · ' + esc(a.comment) : '') + '</span><b>' +
        (a.kind === 'advance' ? '−' : minus ? '−' : '+') + money(a.amount) + '</b></div>';
    });
    (p.payouts || []).forEach(function (x) { rows += '<div><span>Выплачено · за ' + esc(x.period) + '</span><b>−' + money(x.amount) + '</b></div>'; });
    return '<h3 class="mc-h3">Зарплата за месяц</h3><div class="mc-pay">' + rows +
      '<div class="tot"><span>К выплате</span><b>' + money(p.to_pay) + '</b></div></div>';
  }
  function stars(v) { var n = Math.round(+v || 0), o = ''; for (var i = 1; i <= 5; i++) o += '<i class="' + (i <= n ? 'on' : '') + '">★</i>'; return o; }
  function kpi(t, v, sub, cls) { return '<div class="mc-kpi ' + (cls || '') + '"><span>' + esc(t) + '</span><b>' + esc(v) + '</b>' + (sub ? '<small>' + esc(sub) + '</small>' : '') + '</div>'; }

  // ── профиль ──
  function paneMe() {
    var m = master(), pf = m.portfolio || [];
    var staff = S.staff();
    var yr = new Date().getFullYear();
    return '<div class="mc-me">' + '<div class="mc-ava-edit">' + ava(m, 88) + '<button type="button" class="mc-ava-btn" data-avatar aria-label="Сменить фото">' + icon('image') + '</button></div>' +
      '<div><h3>' + esc(m.name) + '</h3><span>' + esc(m.role || 'Мастер') + (m.experience_years ? ' · опыт ' + plural(m.experience_years, 'год', 'года', 'лет') : '') + '</span>' +
      '<div class="mc-me-acts"><button type="button" class="btn btn-sm" data-avatar>' + icon('image') + '<span>' + (m.photo_url ? 'Сменить фото' : 'Добавить фото') + '</span></button>' +
      (m.photo_url ? '<button type="button" class="btn btn-ghost btn-sm" data-rmavatar>Убрать</button>' : '') + '</div></div></div>' +
      '<div class="mc-prog" id="mc-ava-prog" hidden></div>' +
      '<div class="field"><label class="label" for="mc-bio">О себе <span class="muted">— видят клиенты на странице салона</span></label>' +
      '<textarea class="textarea" id="mc-bio" rows="4" maxlength="1500" placeholder="Чем вы особенно хороши, на каких материалах работаете, что любите делать">' + esc(m.bio || '') + '</textarea></div>' +
      '<div class="field"><label class="label" for="mc-since">Работаю с <span class="muted">— год, клиенты увидят «опыт N лет»</span></label>' +
      '<input class="input" id="mc-since" type="number" inputmode="numeric" min="1960" max="' + yr + '" placeholder="' + (yr - 3) + '" value="' + esc(m.experience_since || '') + '" style="max-width:160px"></div>' +
      '<button class="btn btn-primary btn-sm" type="button" data-savebio>' + icon('check') + '<span>Сохранить</span></button>' +
      '<div class="hint" style="margin-top:8px">Имя, телефон, график и услуги меняет администратор.</div>' +
      '<div class="mc-sec-h"><div><b>Мои работы</b><span class="muted small"> · ' + pf.length + ' из 30</span></div>' +
      (pf.length < 30 ? '<button class="btn btn-sm" type="button" data-addwork>' + icon('upload') + '<span>Добавить</span></button>' : '') + '</div>' +
      (pf.length ? '<div class="mc-gal">' + pf.map(function (it) {
        return '<figure><img src="' + esc(it.url) + '" alt="' + esc(it.caption || '') + '" loading="lazy">' + (it.caption ? '<figcaption>' + esc(it.caption) + '</figcaption>' : '') +
          '<button type="button" data-rmwork="' + esc(it.id) + '" aria-label="Удалить">' + icon('trash-2') + '</button></figure>';
      }).join('') + '</div>' : '<button type="button" class="mc-drop" data-addwork>' + icon('image') + '<b>Покажите свои работы</b><span>Фото маникюра, стрижек, окрашивания — клиенты чаще записываются к мастеру с портфолио.</span></button>') +
      '<div class="mc-prog" id="mc-prog" hidden></div>' +
      '<div class="mc-acc">' +
      '<button class="btn" type="button" data-goclients>' + icon('contact-round') + '<span>Мои клиенты</span></button>' +
      (staff && pushState() !== 'on' && pushState() !== 'no' ? '<button class="btn" type="button" data-push-on>' + icon('bell') + '<span>Уведомления о записях</span></button>' : '') +
      (staff ? '<button class="btn" type="button" data-pw>' + icon('key-round') + '<span>Сменить пароль</span></button>' : '') +
      (staff ? '<button class="btn btn-ghost" type="button" data-out style="color:var(--vf-danger)">' + icon('log-out') + '<span>Выйти</span></button>' : '') + '</div>';
  }

  // ── команда: кто работает, мой график, кому звонить ──
  function loadTeam() {
    var d0 = today();
    return S.api(q('/api/booking/me/team?date=' + d0 + '&days=7')).then(function (r) {
      st.team = r.ok ? r.data : { error: S.apiError(r) };
      if (!st.teamDay) st.teamDay = d0;
      if (st.tab === 'team') drawPane();
    });
  }
  function paneTeam() {
    var t = st.team;
    if (!t) return '<div class="skeleton" style="height:56px;border-radius:14px;margin-bottom:8px"></div><div class="skeleton" style="height:200px;border-radius:14px"></div>';
    if (t.error) return '<div class="mc-empty sm">' + icon('circle-alert') + '<p>' + esc(t.error) + '</p></div>';
    var day = (t.days || []).filter(function (x) { return x.date === st.teamDay; })[0] || (t.days || [])[0];
    if (!day) return '';
    var strip = (t.days || []).map(function (x) {
      var d = parseKey(x.date);
      return '<button type="button" class="mc-dpill' + (x.date === day.date ? ' on' : '') + (x.date === today() ? ' today' : '') + '" data-tday="' + x.date + '">' +
        '<span class="w">' + WD[weekday(x.date)] + '</span><span class="d">' + d.getUTCDate() + '</span><span class="c">' + (x.working || '—') + '</span></button>';
    }).join('');
    var rows = (day.masters || []).map(function (m) {
      var st2 = m.away ? '<span class="chip no_show">' + esc(m.away) + '</span>' : m.off ? '<span class="chip">выходной</span>'
        : '<span class="mc-tm-h">' + esc(m.hours) + '</span>';
      return '<div class="mc-tm' + (m.off || m.away ? ' off' : '') + (m.me ? ' me' : '') + '">' + ava(m, 40) +
        '<div class="b"><b>' + esc(m.name) + (m.me ? ' <small>это вы</small>' : '') + '</b><span>' + esc(m.role || 'Мастер') +
        (!m.off && !m.away ? ' · ' + (m.bookings ? plural(m.bookings, 'запись', 'записи', 'записей') : 'записей нет') : '') + '</span></div>' + st2 + '</div>';
    }).join('');
    var week = (t.my_week || []).map(function (w) {
      return '<div class="mc-wk' + (w.hours ? '' : ' off') + (w.date === today() ? ' today' : '') + '"><span>' + WD[weekday(w.date)] + ' ' + parseKey(w.date).getUTCDate() + '</span><b>' +
        (w.hours ? esc(w.hours) : 'выходной') + '</b>' + (w.breaks && w.breaks.length ? '<small>перерыв ' + esc(w.breaks.join(', ')) + '</small>' : '') + '</div>';
    }).join('');
    var contacts = (t.contacts || []).map(function (c) {
      return '<div class="mc-ct"><span class="mc-ini">' + esc(ini(c.name)) + '</span><div class="b"><b>' + esc(c.name) + '</b><span>' + esc(c.role || '') + '</span></div>' +
        (c.phone ? '<a class="btn btn-sm" href="tel:' + esc(c.phone) + '">' + icon('phone') + '<span>Позвонить</span></a>' : '') + '</div>';
    }).join('');
    return '<div class="mc-strip">' + strip + '</div>' +
      '<div class="mc-dayh"><div><b>' + esc(dayLong(day.date)) + '</b><span>Работают ' + day.working + ' из ' + (day.masters || []).length + '</span></div></div>' +
      '<div class="mc-team">' + rows + '</div>' +
      '<div class="mc-sec-h"><div><b>Мой график на неделю</b></div></div><div class="mc-week">' + week + '</div>' +
      '<div class="hint" style="margin:6px 2px 14px">График ставит администратор. Нужен выходной или другие часы — напишите ему.</div>' +
      (contacts ? '<div class="mc-sec-h"><div><b>Администрация</b></div></div><div class="mc-contacts">' + contacts + '</div>' : '');
  }

  // ── уведомления на телефон (Web Push): новая запись к мастеру, отмена ──
  function pushState() {
    if (!S.staff()) return 'owner';
    if (!('serviceWorker' in navigator) || !('PushManager' in window) || !('Notification' in window)) {
      var ios = /iPhone|iPad|iPod/.test(navigator.userAgent || '');
      var standalone = (window.matchMedia && matchMedia('(display-mode: standalone)').matches) || navigator.standalone === true;
      return ios && !standalone ? 'ios' : 'no';
    }
    if (Notification.permission === 'granted' && st.pushOn) return 'on';
    if (Notification.permission === 'denied') return 'denied';
    return Notification.permission === 'granted' ? 'granted' : 'off';
  }
  function pushCard() {
    var s0 = pushState();
    if (s0 === 'owner' || s0 === 'on' || s0 === 'no' || s0 === 'granted') return '';
    var hid = 0;
    try { hid = +localStorage.getItem('mc_push_hide') || 0; } catch (e) { /* ignore */ }
    if (hid && Date.now() - hid < 3 * 864e5) return '';
    var txt = s0 === 'ios' ? 'На iPhone: «Поделиться» → «На экран Домой», откройте Voksy AI с экрана — и включите уведомления.'
      : s0 === 'denied' ? 'Уведомления запрещены в настройках телефона для этого сайта — разрешите их, и новые записи будут приходить сразу.'
      : 'Новая запись или отмена — сразу на экран телефона, даже когда приложение закрыто.';
    return '<div class="mc-push">' + icon('bell') + '<div><b>Уведомления о новых записях</b><span>' + txt + '</span></div>' +
      (s0 === 'off' ? '<button class="btn btn-primary btn-sm" type="button" data-push-on>Включить</button>' : '') +
      '<button class="btn btn-ghost btn-icon btn-sm" type="button" data-push-x aria-label="Скрыть">' + icon('x') + '</button></div>';
  }
  function b64ToBytes(b64) {
    var pad = '='.repeat((4 - b64.length % 4) % 4), raw = atob((b64 + pad).replace(/-/g, '+').replace(/_/g, '/'));
    var out = new Uint8Array(raw.length);
    for (var i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
    return out;
  }
  function enablePush(btn) {
    if (!('serviceWorker' in navigator) || !('PushManager' in window)) { S.toast('Этот браузер не умеет уведомления', 'error'); return; }
    if (btn) btn.disabled = true;
    Notification.requestPermission().then(function (perm) {
      if (perm !== 'granted') throw new Error('Разрешите уведомления для Voksy AI в настройках телефона');
      return navigator.serviceWorker.register('/static/sw.js', { scope: '/static/' }).then(function () { return navigator.serviceWorker.ready; });
    }).then(function (reg) {
      return S.api('/api/push/key').then(function (r) {
        if (!r.ok) throw new Error(S.apiError(r));
        return reg.pushManager.getSubscription().then(function (old) {
          return old || reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: b64ToBytes(r.data.key) });
        });
      });
    }).then(function (sub) {
      return S.api('/api/push/subscribe', { method: 'POST', body: { subscription: sub.toJSON() } });
    }).then(function (r) {
      if (!r.ok) throw new Error(S.apiError(r));
      st.pushOn = true;
      S.toast('Готово: новые записи будут приходить на этот телефон');
      S.api('/api/push/test', { method: 'POST' });
      drawPane();
    }).catch(function (e) {
      if (btn) btn.disabled = false;
      S.toast((e && e.message) || 'Не получилось включить уведомления', 'error');
    });
  }
  // уже подписан этот телефон? (разрешение есть и подписка жива) — карточку не показываем
  function checkPush() {
    if (!S.staff() || !('serviceWorker' in navigator) || !('PushManager' in window) || !('Notification' in window)) return;
    if (Notification.permission !== 'granted') return;
    navigator.serviceWorker.getRegistration('/static/').then(function (reg) {
      if (!reg) return null;
      return reg.pushManager.getSubscription();
    }).then(function (sub) {
      if (sub) {
        st.pushOn = true;
        // подписка могла остаться от входа владельца на этом телефоне — переписываем на сотрудника
        S.api('/api/push/subscribe', { method: 'POST', body: { subscription: sub.toJSON() } });
      }
      if (st.data && st.tab === 'day') drawPane();
    }).catch(function () { /* ignore */ });
  }

  // ── события на панели ──
  function bindPane(p) {
    var strip = S.$('#mc-strip', p);
    if (strip) { var on = S.$('.mc-dpill.on', strip); if (on && on.scrollIntoView) on.scrollIntoView({ inline: 'center', block: 'nearest' }); }
    var qi = S.$('#mc-q', p);
    if (qi) qi.addEventListener('input', function () {
      st.q = qi.value.trim().toLowerCase();
      var pos = qi.selectionStart;
      drawPane();
      var n = S.$('#mc-q', root); if (n) { n.focus(); try { n.setSelectionRange(pos, pos); } catch (e) { /* ignore */ } }
    });
    var bio = S.$('[data-savebio]', p);
    if (bio) bio.addEventListener('click', function () {
      bio.disabled = true;
      var since = (S.$('#mc-since', p) || {}).value;
      S.api(q('/api/booking/me/profile'), { method: 'PATCH', body: { bio: S.$('#mc-bio', p).value, experience_since: since ? +since : null } }).then(function (r) {
        bio.disabled = false;
        if (!r.ok) { S.toast(S.apiError(r), 'error'); return; }
        st.data.master = r.data.master; render(); S.toast('Сохранено — клиенты увидят это на странице салона');
      });
    });
    S.$$('[data-addwork]', p).forEach(function (b) { b.addEventListener('click', addWorks); });
    S.$$('[data-rmwork]', p).forEach(function (b) {
      b.addEventListener('click', function (e) {
        e.stopPropagation();
        S.confirm({ title: 'Удалить фото?', message: 'Фото пропадёт и со страницы салона.', confirmText: 'Удалить', danger: true }).then(function (yes) {
          if (!yes) return;
          S.api(q('/api/booking/me/media/' + b.getAttribute('data-rmwork')), { method: 'DELETE' }).then(function (r) {
            if (!r.ok) { S.toast(S.apiError(r), 'error'); return; }
            st.data.master = r.data.master; drawPane();
          });
        });
      });
    });
    var pw = S.$('[data-pw]', p);
    if (pw) pw.addEventListener('click', function () { if (window.VoksiAISidebar && VoksiAISidebar.openStaffPassword) VoksiAISidebar.openStaffPassword(); });
    var out = S.$('[data-out]', p);
    if (out) out.addEventListener('click', function () { if (window.VoksiAISidebar) VoksiAISidebar.logout(); });
  }
  function pickAvatar() {
    var inp = document.createElement('input');
    inp.type = 'file'; inp.accept = 'image/*';
    inp.addEventListener('change', function () {
      var f = (inp.files || [])[0];
      if (!f) return;
      var prog = S.$('#mc-ava-prog', root);
      if (prog) { prog.hidden = false; prog.innerHTML = '<span class="mc-spin"></span>Загружаем фото…'; }
      S.upload(q('/api/booking/me/media?kind=avatar'), f).then(function (r) {
        if (prog) prog.hidden = true;
        if (!r.ok) { S.toast(S.apiError(r), 'error'); return; }
        st.data.master = r.data.master;
        render();
        S.toast('Фото обновлено — клиенты увидят его на странице салона');
      });
    });
    inp.click();
  }
  function removeAvatar() {
    var m = master();
    if (!m.photo_id) return;
    S.confirm({ title: 'Убрать фото?', message: 'На странице салона будут инициалы.', confirmText: 'Убрать', danger: true }).then(function (yes) {
      if (!yes) return;
      S.api(q('/api/booking/me/media/' + m.photo_id), { method: 'DELETE' }).then(function (r) {
        if (!r.ok) { S.toast(S.apiError(r), 'error'); return; }
        st.data.master = r.data.master; render();
      });
    });
  }
  function addWorks() {
    var inp = document.createElement('input');
    inp.type = 'file'; inp.accept = 'image/*'; inp.multiple = true;
    inp.addEventListener('change', function () {
      var files = Array.prototype.slice.call(inp.files || []).slice(0, 30 - ((master().portfolio || []).length));
      if (!files.length) return;
      var i = 0, ok = 0, prog = S.$('#mc-prog', root);
      (function next() {
        if (i >= files.length) {
          if (prog) prog.hidden = true;
          drawPane();
          S.toast(ok === files.length ? (ok === 1 ? 'Фото добавлено' : 'Добавлено фото: ' + ok) : 'Добавлено ' + ok + ' из ' + files.length, ok === files.length ? '' : 'error');
          return;
        }
        if (prog) { prog.hidden = false; prog.innerHTML = '<span class="mc-spin"></span>Загружаем ' + (i + 1) + ' из ' + files.length + '…'; }
        S.upload(q('/api/booking/me/media'), files[i]).then(function (r) {
          i++;
          if (r.ok) { ok++; st.data.master = r.data.master; } else if (!ok) S.toast(S.apiError(r), 'error');
          next();
        });
      })();
    });
    inp.click();
  }

  // ── запись: карточка ──
  function openBooking(id) {
    var b = ((st.data && st.data.bookings) || []).filter(function (x) { return x.id === id; })[0];
    if (!b) return;
    var past = new Date(b.end) < new Date();
    var acts = '';
    if (b.status !== 'cancelled') {
      if (b.status === 'arrived') acts += '<button class="btn mc-act good" type="button" data-st="completed">' + icon('check-check') + '<span>Завершить визит</span></button>';
      if (!visited(b.status)) acts += '<button class="btn mc-act good" type="button" data-st="arrived">' + icon('circle-check') + '<span>Пришёл</span></button>';
      if (b.status !== 'no_show' && b.status !== 'completed') acts += '<button class="btn mc-act bad" type="button" data-st="no_show">' + icon('circle-x') + '<span>Не пришёл</span></button>';
      if (b.status === 'booked' && !past) acts += '<button class="btn mc-act" type="button" data-st="confirmed">' + icon('check') + '<span>Подтвердил</span></button>';
      if (b.status === 'completed') acts += '<button class="btn mc-act" type="button" data-st="arrived">' + icon('rotate-ccw') + '<span>Вернуть «пришёл»</span></button>';
      if (b.status === 'arrived' || b.status === 'no_show') acts += '<button class="btn mc-act" type="button" data-st="booked">' + icon('rotate-ccw') + '<span>Вернуть «записан»</span></button>';
    }
    var dlg = S.dialog({
      title: b.client_name || 'Клиент',
      body: '<div class="mc-bhead ' + esc(b.status) + '"><div class="w"><b>' + esc(hm(b.start)) + '–' + esc(hm(b.end)) + '</b><span>' + esc(dayLong(keyOf(new Date(b.start)))) + '</span></div>' +
        '<span class="chip ' + esc(b.status) + '">' + esc(STATUS[b.status] || b.status) + '</span></div>' +
        '<dl class="mc-dl"><dt>Услуга</dt><dd>' + esc(b.service || 'Без услуги') + ' · ' + durText(b.duration_min) + '</dd>' +
        '<dt>Цена</dt><dd>' + (b.price != null ? money(b.price) : '—') + '</dd>' +
        (b.source_title ? '<dt>Записал</dt><dd>' + esc(b.source_title) + '</dd>' : '') +
        (b.client_phone ? '<dt>Телефон</dt><dd><a href="tel:' + esc(b.client_phone) + '">' + esc(b.client_phone) + '</a></dd>' : '') + '</dl>' +
        (acts ? '<div class="mc-acts">' + acts + '</div>' : '') +
        '<div class="field" style="margin-top:14px"><label class="label" for="mc-note">Заметка о визите</label><textarea class="textarea" id="mc-note" rows="2" maxlength="2000" placeholder="Например: оттенок 105, любит короткую длину">' + esc(b.note || '') + '</textarea></div>',
      foot: (b.client_phone ? '<a class="btn" href="tel:' + esc(b.client_phone) + '">' + icon('phone') + '<span>Позвонить</span></a>' : '') +
        (b.status !== 'cancelled' && !past ? '<button class="btn" type="button" data-move>' + icon('calendar') + '<span>Перенести</span></button>' : '') +
        '<button class="btn btn-primary" type="button" data-savenote>Сохранить</button>'
    });
    function patch(body, msg) {
      return S.api(q('/api/booking/me/bookings/' + b.id), { method: 'PATCH', body: body }).then(function (r) {
        if (!r.ok) { S.toast(S.apiError(r), 'error'); return; }
        vibrate(); S.toast(msg || 'Сохранено'); dlg.close(); load();
      });
    }
    S.$$('[data-st]', dlg.el).forEach(function (btn) {
      btn.addEventListener('click', function () { patch({ status: btn.getAttribute('data-st') }, STATUS[btn.getAttribute('data-st')]); });
    });
    S.$('[data-savenote]', dlg.el).addEventListener('click', function () { patch({ note: S.$('#mc-note', dlg.el).value }, 'Заметка сохранена'); });
    var mv = S.$('[data-move]', dlg.el);
    if (mv) mv.addEventListener('click', function () { dlg.close(); newBooking({ move: b }); });
  }

  // ── записать к себе / перенести ──
  function newBooking(pre) {
    if (!canBook()) { S.toast('Записывает администратор — попросите его записать клиента'); return; }
    pre = pre || {};
    var move = pre.move || null;
    var services = (st.data && st.data.services) || [];
    var day = move ? keyOf(new Date(move.start)) : (st.day < today() ? today() : st.day);
    if (!move && day === today()) {   // рабочий день уже кончился — сразу завтрашний
      var iv = workIntervals(day), nowM = minOf(new Date().toISOString());
      if (!iv.length || nowM >= iv[iv.length - 1][1] - 30) day = addDays(day, 1);
    }
    var chosen = null;
    var dlg = S.dialog({
      title: move ? 'Перенести запись' : 'Записать клиента',
      body: (move ? '<p class="muted" style="margin:0 0 12px">' + esc((move.client_name || 'Клиент') + ' · ' + (move.service || '') + ' · сейчас ' + move.label) + '</p>' :
        '<div class="field"><label class="label" for="nb-name">Клиент</label><input class="input" id="nb-name" maxlength="200" placeholder="Имя" value="' + esc(pre.name || '') + '"></div>' +
        '<div class="field"><label class="label" for="nb-phone">Телефон</label><input class="input" id="nb-phone" type="tel" inputmode="tel" maxlength="40" placeholder="+996 700 123 456" value="' + esc(pre.phone || '') + '"></div>' +
        (services.length ? '<div class="field"><label class="label" for="nb-svc">Услуга</label><select class="select-native" id="nb-svc"><option value="">Без услуги (60 мин)</option>' +
          services.map(function (s) { return '<option value="' + esc(s.id) + '">' + esc(s.title) + ' · ' + s.duration_min + ' мин' + (s.price != null ? ' · ' + money(s.price) : '') + '</option>'; }).join('') + '</select></div>' : '')) +
        '<div class="field"><label class="label" for="nb-day">День</label><input class="input" id="nb-day" type="date" min="' + today() + '" value="' + esc(day) + '"></div>' +
        '<div class="field"><label class="label">Свободное время</label><div class="bk-slots" id="nb-slots"><span class="muted small">Загружаем…</span></div></div>' +
        (move ? '' : '<div class="field"><label class="label" for="nb-note">Комментарий</label><input class="input" id="nb-note" maxlength="500" placeholder="Пожелания клиента"></div>'),
      foot: '<button class="btn" type="button" data-c>Отмена</button><button class="btn btn-primary" type="button" data-ok>' + (move ? 'Перенести' : 'Записать') + '</button>'
    });
    var $ = function (s) { return S.$(s, dlg.el); };
    function loadSlots() {
      var p = new URLSearchParams({ date: $('#nb-day').value || day, days: '1' });
      var svc = move ? move.service_id : ($('#nb-svc') && $('#nb-svc').value);
      if (svc) p.set('service_id', svc);
      $('#nb-slots').innerHTML = '<span class="muted small">Загружаем…</span>';
      chosen = null;
      S.api(q('/api/booking/me/slots?' + p.toString())).then(function (r) {
        var slots = (r.ok && r.data.days && r.data.days[0] && r.data.days[0].slots) || [];
        if (pre.time) { chosen = slots.filter(function (s) { return s.time === pre.time; })[0] || null; pre.time = null; }
        $('#nb-slots').innerHTML = slots.length ? slots.map(function (s) {
          return '<button type="button" class="bk-slot' + (chosen && chosen.start === s.start ? ' on' : '') + '" data-s="' + esc(s.start) + '">' + esc(s.time) + '</button>';
        }).join('') : '<span class="muted small" id="nb-none">' + (r.ok ? 'В этот день свободного времени нет — выберите другой.' : esc(S.apiError(r))) + '</span>';
        if (r.ok && !slots.length) {   // подсказка: ближайший день со свободным временем (до двух недель)
          var q2 = new URLSearchParams(p.toString()); q2.set('date', addDays($('#nb-day').value || day, 1)); q2.set('days', '14');
          S.api(q('/api/booking/me/slots?' + q2.toString())).then(function (r2) {
            var next = ((r2.ok && r2.data.days) || []).filter(function (x) { return x.slots.length; })[0];
            var none = $('#nb-none'); if (!next || !none) return;
            none.innerHTML = 'В этот день свободного времени нет. <button type="button" class="btn btn-sm" id="nb-next">Ближайшее: ' +
              esc(dayLong(next.date).split(',')[0].toLowerCase()) + ', ' + esc(next.slots[0].time) + '</button>';
            $('#nb-next').addEventListener('click', function () { $('#nb-day').value = next.date; pre.time = next.slots[0].time; loadSlots(); });
          });
        }
        S.$$('.bk-slot', dlg.el).forEach(function (btn) {
          btn.addEventListener('click', function () {
            chosen = slots.filter(function (s) { return s.start === btn.getAttribute('data-s'); })[0];
            S.$$('.bk-slot', dlg.el).forEach(function (x) { x.classList.toggle('on', x === btn); });
          });
        });
      });
    }
    ['#nb-day', '#nb-svc'].forEach(function (s) { var el = $(s); if (el) el.addEventListener('change', loadSlots); });
    loadSlots();
    $('[data-c]').addEventListener('click', dlg.close);
    $('[data-ok]').addEventListener('click', function () {
      if (!chosen) { S.toast('Выберите время', 'error'); return; }
      var btn = $('[data-ok]'), req;
      if (move) {
        req = S.api(q('/api/booking/me/bookings/' + move.id), { method: 'PATCH', body: { start: chosen.start } });
      } else {
        var name = $('#nb-name').value.trim();
        if (!name && !pre.contact_id) { S.toast('Укажите имя клиента', 'error'); $('#nb-name').focus(); return; }
        req = S.api(q('/api/booking/me/bookings'), { method: 'POST', body: {
          start: chosen.start, service_id: ($('#nb-svc') && $('#nb-svc').value) || null, client_name: name || null,
          client_phone: $('#nb-phone').value.trim() || null, contact_id: pre.contact_id || null, note: $('#nb-note').value.trim() || null } });
      }
      btn.disabled = true;
      req.then(function (r) {
        btn.disabled = false;
        if (!r.ok) { S.toast(S.apiError(r), 'error'); return; }
        vibrate();
        S.toast(move ? 'Запись перенесена' : 'Клиент записан: ' + r.data.booking.label);
        dlg.close();
        st.day = keyOf(new Date(r.data.booking.start)); st.tab = 'day'; st.clients = null;
        load();
      });
    });
  }

  // ── новое (колокольчик) ──
  function openFeed() {
    var feed = (st.data && st.data.feed) || [];
    var seenAt = feedSeenAt();
    var dlg = S.dialog({
      title: 'Новое за неделю',
      body: feed.length ? '<div class="mc-feed">' + feed.map(function (f) {
        var fresh = new Date(f.at).getTime() > seenAt;
        return '<button type="button" class="mc-fi ' + esc(f.kind) + (fresh ? ' fresh' : '') + '" data-goto="' + esc(f.id) + '" data-day="' + esc(keyOf(new Date(f.start))) + '">' +
          '<span class="ic-w">' + icon(f.kind === 'cancelled' ? 'circle-x' : 'calendar-plus') + '</span>' +
          '<span class="b"><b>' + (f.kind === 'cancelled' ? 'Отменена запись' : 'Новая запись') + ' · ' + esc(f.client_name || 'клиент') + '</b>' +
          '<span>' + esc(f.label) + (f.service ? ' · ' + esc(f.service) : '') + (f.source_title && f.kind === 'new' ? ' · ' + esc(f.source_title) : '') + '</span></span></button>';
      }).join('') + '</div>' : '<div class="mc-empty sm">' + icon('bell') + '<p>Пока тихо. Здесь появятся новые записи к вам и отмены.</p></div>'
    });
    try { localStorage.setItem('mc_feed_seen_' + master().id, String(Date.now())); } catch (e) { /* ignore */ }
    drawActions();
    S.$$('[data-goto]', dlg.el).forEach(function (b) {
      b.addEventListener('click', function () {
        dlg.close();
        var k = b.getAttribute('data-day'), id = b.getAttribute('data-goto');
        st.day = k; st.tab = 'day';
        var go = function () { render(); openBooking(id); };
        if (inWindow(k)) go(); else load().then(function () { openBooking(id); });
      });
    });
  }

  // ── клики по странице ──
  function onClick(e) {
    var t = e.target;
    var tb = t.closest('.mc-tabs [data-tab]');
    if (tb) { setTab(tb.getAttribute('data-tab')); return; }
    var dp = t.closest('[data-day]');
    if (dp && root.contains(dp)) { goDay(dp.getAttribute('data-day')); return; }
    var sh = t.closest('[data-shift]');
    if (sh) { goDay(addDays(st.day, +sh.getAttribute('data-shift'))); return; }
    var bk = t.closest('[data-bk]');
    if (bk) { openBooking(bk.getAttribute('data-bk')); return; }
    var gap = t.closest('[data-gap]');
    if (gap) { newBooking({ time: gap.getAttribute('data-gap') }); return; }
    var td = t.closest('[data-tday]');
    if (td) { st.teamDay = td.getAttribute('data-tday'); drawPane(); return; }
    if (t.closest('[data-push-on]')) { enablePush(t.closest('[data-push-on]')); return; }
    if (t.closest('[data-push-x]')) { try { localStorage.setItem('mc_push_hide', String(Date.now())); } catch (e) { /* ignore */ } drawPane(); return; }
    if (t.closest('[data-goclients]')) { setTab('clients'); return; }
    var go = t.closest('[data-goto]');
    if (go) { setTab(go.getAttribute('data-goto')); return; }
    var mt = t.closest('[data-metric]');
    if (mt) { st.metric = mt.getAttribute('data-metric'); drawPane(); return; }
    if (t.closest('[data-avatar]')) { pickAvatar(); return; }
    if (t.closest('[data-rmavatar]')) { removeAvatar(); return; }
    if (t.closest('[data-newday]')) { newBooking({}); return; }
    var cl = t.closest('[data-cl]');
    if (cl) { var c = filteredClients()[+cl.getAttribute('data-cl')]; if (c) openClient(c); }
  }
  function goDay(k) {
    st.day = k;
    if (inWindow(k)) { drawPane(); return; }
    load();
  }

  function init() {
    root = document.getElementById('mc');
    esc = S.esc; icon = S.icon;
    S.initMobileMenu();
    var qs = new URLSearchParams(location.search);
    st.rid = qs.get('resource_id');
    st.day = qs.get('date') || today();
    try { var t = sessionStorage.getItem('mc_tab'); if (t && TABS.some(function (x) { return x[0] === t; })) st.tab = t; } catch (e) { /* ignore */ }
    root.addEventListener('click', onClick);
    root.addEventListener('keydown', function (e) { if (e.key === 'Enter' && e.target.matches('[data-bk]')) openBooking(e.target.getAttribute('data-bk')); });
    load();
    checkPush();
    // Изменения журнала (администратор перенёс, бот записал) приходят сразу — поток /api/booking/stream
    var pending = false;
    function refresh() { if (document.hidden || document.querySelector('.vf-backdrop')) { pending = true; return; } pending = false; st.team = null; load(); }
    var live = S.live ? S.live('/api/booking/stream', function (ev) { if (ev === 'changed' || ev === 'resync') refresh(); }) : null;
    var lastPoll = Date.now();
    setInterval(function () {
      if (pending && !document.hidden && !document.querySelector('.vf-backdrop')) { refresh(); return; }
      if (Date.now() - lastPoll < (live && live.on() ? 300000 : 60000)) return;
      lastPoll = Date.now();
      if (!document.hidden && !document.querySelector('.vf-backdrop')) load();
    }, 2000);
    document.addEventListener('visibilitychange', function () { if (!document.hidden && st.data && !document.querySelector('.vf-backdrop')) load(); });
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init); else init();
})();
