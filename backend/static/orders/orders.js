/* ============================================================================
 * orders/orders.js — «Заказы» (ветка 1811-niche-admin-speed): магазины, доставка еды, цветы, запчасти.
 * Компьютер: итоги дня, доска по статусам (перетаскивание карточек), список с поиском и периодом.
 * Телефон: фильтр статусов чипсами, карточки, большая кнопка следующего шага в карточке заказа.
 * Новый заказ: клиент из CRM или новый, позиции из каталога (размер/цвет с остатком) или своей строкой,
 * доставка/самовывоз, оплата. Данные — /api/orders (services/order_service.py), на StartApp (start/common.js).
 * ========================================================================== */
(function () {
  'use strict';
  var S, esc, icon;
  var COLORS = { wait: '#d08a00', new: '#2a5ce8', confirmed: '#6250d6', packed: '#eb6834', delivering: '#0891b2', done: '#1baf7a', cancelled: '#94a3b8' };
  var BOARD = ['new', 'confirmed', 'packed', 'delivering', 'done'];
  var PAY = [['cash', 'Наличными'], ['card', 'Картой'], ['transfer', 'Переводом'], ['qr', 'По QR']];
  var PHONE_TABS = [['new', 'Новые'], ['work', 'В работе'], ['delivering', 'В пути'], ['done', 'Выданы'], ['all', 'Все']];
  var st = { orders: [], counts: {}, titles: {}, food: false, settings: {}, enabled: true, view: 'board', period: '', q: '', tab: 'new', loading: false,
    mode: '', sound: true, known: null, ready: null, pushOn: false };
  var root, timer, remindTimer, actx;
  // Экраны для работы (05.12.2026, «кухня видит заказ, принимает, готовит, отдаёт на доставку»):
  // «Кухня» (у магазина — «Сборка»): Новые → Готовится → Готов; «Курьер»: готовые к доставке → В пути → Доставлен.
  var KITCHEN_ROLE = /кухн|повар|сушист|кондитер|пицц|бариста|ашкан|сборщ|склад/i;
  var COURIER_ROLE = /курьер|доставк|водител/i;

  function api(path, opts) { return S.api('/api/orders' + path, opts); }
  function title(s) { return st.titles[s] || s; }
  function money(v) { return S.fmtMoney(v || 0, 'KGS') || '0 сом'; }
  function isPhone() { return window.matchMedia && window.matchMedia('(max-width: 760px)').matches; }
  function todayKey() { return new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Bishkek' }).format(new Date()); }
  function dayKey(iso) { return iso ? new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Bishkek' }).format(new Date(iso)) : ''; }
  // Зона доставки по адресу — как на сервере (order_service.zone_for): слово зоны с начала слова в адресе
  function zoneFor(addr) {
    var a = String(addr || '').toLowerCase().replace(/ё/g, 'е').replace(/\s+/g, ' ').trim();
    if (!a) return null;
    var zones = (st.settings && st.settings.delivery_zones) || [];
    for (var i = 0; i < zones.length; i++) {
      var ws = zones[i].words || [];
      for (var j = 0; j < ws.length; j++) {
        var w = String(ws[j] || '').toLowerCase().replace(/ё/g, 'е').replace(/\s+/g, ' ').trim();
        if (!w) continue;
        var k = a.indexOf(w);
        while (k >= 0) {
          if (k === 0 || !/[0-9a-zа-яңөү]/.test(a.charAt(k - 1))) return zones[i];
          k = a.indexOf(w, k + 1);
        }
      }
    }
    return null;
  }
  function nextLabel(o) {
    var n = o.next_status;
    if (!n) return '';
    if (n === 'confirmed') return st.food ? 'Принять и готовить' : 'Подтвердить заказ';
    if (n === 'packed') return o.delivery_type === 'pickup' ? (st.food ? 'Готов — можно забирать' : 'Собран — можно забирать') : (st.food ? 'Готово' : 'Собран');
    if (n === 'delivering') return 'Передать курьеру';
    if (n === 'done') return o.delivery_type === 'pickup' ? 'Клиент забрал' : 'Доставлен';
    return title(n);
  }

  // ── загрузка ────────────────────────────────────────────────────────────
  function load(quiet) {
    if (st.loading) return Promise.resolve();
    st.loading = true;
    var q = '?limit=300' + (st.period ? '&period=' + st.period : '') + (st.q ? '&q=' + encodeURIComponent(st.q) : '');
    return api(q).then(function (r) {
      st.loading = false;
      S.ready();
      if (!r.ok) { if (!quiet) root.innerHTML = '<div class="od-empty"><h3>Не удалось загрузить заказы</h3><p>' + esc(S.apiError(r)) + '</p></div>'; return; }
      st.orders = r.data.orders || [];
      noticeFresh();
      st.counts = r.data.counts || {};
      st.titles = r.data.titles || {};
      st.food = !!r.data.food;
      st.settings = r.data.settings || {};
      st.enabled = r.data.enabled !== false;
      render();
    });
  }

  // ── каркас ──────────────────────────────────────────────────────────────
  function render() {
    var c = st.counts, inWork = (c.confirmed || 0) + (c.packed || 0);
    var today = st.orders.filter(function (o) { return dayKey(o.created_at) === todayKey() && o.status !== 'cancelled'; });
    var revenue = today.reduce(function (a, o) { return a + (o.total || 0); }, 0);
    var html = '';
    if (!st.enabled && !S.staff()) {
      html += '<div class="st-note" style="margin:0">Заказы не включены для вашей сферы бизнеса — бот пока не оформляет их сам. ' +
        'Включить: <a href="/static/settings.html#business">Настройки → Мой бизнес → Заказы</a>.</div>';
    }
    if (!st.mode) html += '<div class="od-kpis">' +
      kpi('new', 'Новые', c.new || 0, c.new ? 'ждут подтверждения' : 'новых нет', 'shopping-cart', !!c.new) +
      kpi('work', 'В работе', inWork, (c.confirmed || 0) + ' подтверждено · ' + (c.packed || 0) + (st.food ? ' готовится' : ' собрано'), 'package', false) +
      kpi('delivering', 'В пути', c.delivering || 0, (c.done_today || 0) + ' выдано сегодня', 'truck', false) +
      kpi('today', 'Сегодня', today.length, today.length ? money(revenue) : 'заказов ещё не было', 'receipt', false) +
      '</div>';
    if (st.mode) { root.innerHTML = html + modeBar() + (st.mode === 'courier' ? courier() : kitchen()); bindMode(); return; }
    html += '<div class="od-bar">' +
      '<div class="od-search">' + icon('search') + '<input class="input" id="od-q" type="search" placeholder="№ заказа, имя, телефон, адрес, товар" value="' + esc(st.q) + '"></div>' +
      '<div class="od-seg period">' + [['', 'Все'], ['today', 'Сегодня'], ['7d', '7 дней'], ['30d', '30 дней']].map(function (p) {
        return '<button type="button" data-period="' + p[0] + '" class="' + (st.period === p[0] ? 'on' : '') + '">' + p[1] + '</button>';
      }).join('') + '</div>' +
      '<div class="od-seg view"><button type="button" data-view="board" class="' + (st.view === 'board' ? 'on' : '') + '">' + icon('layout-grid') + 'Доска</button>' +
      '<button type="button" data-view="list" class="' + (st.view === 'list' ? 'on' : '') + '">' + icon('list') + 'Список</button></div>' +
      modeButtons() + '</div>';
    html += '<div class="od-phone-tabs">' + PHONE_TABS.map(function (t) {
      var n = t[0] === 'new' ? c.new : t[0] === 'work' ? inWork : t[0] === 'delivering' ? c.delivering : t[0] === 'done' ? c.done_today : null;
      return '<button type="button" data-tab="' + t[0] + '" class="' + (st.tab === t[0] ? 'on' : '') + '">' + t[1] + (n ? '<span class="c">' + n + '</span>' : '') + '</button>';
    }).join('') + '</div>';
    html += st.orders.length ? (st.view === 'board' ? board() : table()) + phoneList() : empty();
    root.innerHTML = html;
    bind();
  }

  function kpi(id, label, value, sub, ic, hot) {
    return '<button type="button" class="od-kpi' + (hot ? ' hot' : '') + '" data-kpi="' + id + '"><div class="k">' + icon(ic) + esc(label) + '</div>' +
      '<div class="v">' + esc(value) + '</div><div class="s">' + esc(sub) + '</div></button>';
  }

  function empty() {
    var word = st.food ? 'заказ еды' : 'заказ';
    return '<div class="od-empty"><div class="ic-big">' + icon('shopping-cart') + '</div>' +
      '<h3>' + (st.q || st.period ? 'Ничего не нашлось' : 'Заказов пока нет') + '</h3>' +
      '<p>' + (st.q || st.period ? 'Попробуйте другой запрос или период.' :
        'Бот оформляет ' + word + ' прямо в переписке: уточнит размер, адрес и время и пришлёт его сюда. Можно оформить и самому.') + '</p>' +
      (st.q || st.period ? '' : '<button type="button" class="btn btn-primary" data-new>' + icon('plus') + '<span>Новый заказ</span></button>') + '</div>';
  }

  function deliveryTag(o) {
    if (o.delivery_type === 'pickup') return '<span class="od-tag">' + icon('store') + 'самовывоз</span>';
    return '<span class="od-tag" title="' + esc(o.address || '') + '">' + icon('truck') + esc(o.delivery_when || 'доставка') + '</span>';
  }

  // Оплата по QR (05.12.2026): агент шлёт QR и сам проверяет чек; «Кухня готовит после оплаты» — заказ ждёт.
  function waitsPay(o) { return !!(st.settings && st.settings.pay_first) && !!o.pay_online && !o.paid && o.status === 'new'; }
  function payTag(o) {
    var c = o.payment_check || null;
    if (o.paid) return '<span class="od-tag paid">' + icon('check') + (c && c.status === 'ok' ? 'оплачен по чеку' : 'оплачен') + '</span>';
    if (o.status === 'cancelled' || o.status === 'done') return '';
    if (c && c.status === 'failed') return '<span class="od-tag warn" title="' + esc((c.problems || []).join('; ')) + '">' + icon('triangle-alert') + 'чек не прошёл</span>';
    if (o.pay_online) return '<span class="od-tag wait">' + icon('hourglass') + 'ждём оплату</span>';
    return '';
  }

  function card(o, drag, withStatus) {
    return '<div class="od-card" data-id="' + esc(o.id) + '"' + (drag ? ' draggable="true"' : '') + '>' +
      '<div class="top"><span class="num">' + esc(o.label) + '</span><span>' + esc(String(o.created_label || '').replace(/^сегодня /, '')) + '</span>' +
      (o.source === 'bot' ? '<span class="src od-tag bot">' + icon('bot') + 'бот</span>' : (o.created_by ? '<span class="src">' + icon('user') + esc(o.created_by) + '</span>' : '')) + '</div>' +
      '<div class="who">' + esc(o.client_name || S.fmtPhone(o.client_phone) || 'Клиент') + '</div>' +
      '<div class="what">' + esc(o.items_text) + '</div>' +
      (o.note ? '<div class="od-card-note" title="' + esc(o.note) + '">' + icon('message-square') + esc(o.note) + '</div>' : '') +
      '<div class="foot"><span class="sum">' + money(o.total) + '</span>' +
      (withStatus ? '<span class="od-tag" style="color:' + COLORS[o.status] + '">' + esc(o.status_title) + '</span>' : '') +
      deliveryTag(o) + payTag(o) + '</div></div>';
  }

  function board() {
    var today = todayKey();
    return '<div class="od-board">' + BOARD.map(function (s) {
      var list = st.orders.filter(function (o) { return o.status === s && (s !== 'done' || dayKey(o.done_at || o.created_at) === today); });
      var head = s === 'done' ? title('done') + ' сегодня' : title(s);
      return '<div class="od-col" data-col="' + s + '"><div class="od-col-h"><span class="od-dot" style="--c:' + COLORS[s] + '"></span>' + esc(head) +
        '<span class="n">' + list.length + '</span></div>' +
        (list.length ? list.map(function (o) { return card(o, true, false); }).join('') : '<div class="od-col-empty">' + (s === 'new' ? 'Новых заказов нет' : 'Пусто') + '</div>') +
        '</div>';
    }).join('') + '</div>';
  }

  function table() {
    return '<div class="od-table-wrap" style="overflow-x:auto"><table class="od-table"><thead><tr><th>№</th><th>Клиент</th><th>Состав</th><th>Сумма</th><th>Получение</th><th>Статус</th><th>Создан</th></tr></thead><tbody>' +
      st.orders.map(function (o) {
        return '<tr data-id="' + esc(o.id) + '"><td><b>' + esc(o.number) + '</b></td>' +
          '<td>' + esc(o.client_name || 'Клиент') + '<div class="muted">' + esc(S.fmtPhone(o.client_phone) || '') + '</div></td>' +
          '<td>' + esc(o.items_text) + '</td><td><b>' + money(o.total) + '</b>' + (payTag(o) ? '<div>' + payTag(o) + '</div>' : '') + '</td>' +
          '<td>' + (o.delivery_type === 'pickup' ? 'Самовывоз' : esc(o.address || 'Доставка')) + '<div class="muted">' + esc(o.delivery_when || '') + '</div></td>' +
          '<td><span class="od-st"><span class="od-dot" style="--c:' + COLORS[o.status] + '"></span>' + esc(o.status_title) + '</span></td>' +
          '<td class="muted">' + esc(o.created_label) + '</td></tr>';
      }).join('') + '</tbody></table></div>';
  }

  function phoneList() {
    var today = todayKey();
    var list = st.orders.filter(function (o) {
      if (st.tab === 'new') return o.status === 'new';
      if (st.tab === 'work') return o.status === 'confirmed' || o.status === 'packed';
      if (st.tab === 'delivering') return o.status === 'delivering';
      if (st.tab === 'done') return o.status === 'done' && dayKey(o.done_at || o.created_at) === today;
      return true;
    });
    return '<div class="od-mlist">' + (list.length ? list.map(function (o) { return card(o, false, st.tab === 'all'); }).join('')
      : '<div class="od-col-empty" style="padding:30px 10px">В этом списке заказов нет</div>') + '</div>';
  }

  function find(id) { return st.orders.filter(function (o) { return o.id === id; })[0]; }

  function bind() {
    var q = S.$('#od-q', root);
    if (q) q.addEventListener('input', S.debounce(function () { st.q = q.value.trim(); load(); }, 300));
    S.$$('[data-period]', root).forEach(function (b) { b.addEventListener('click', function () { st.period = b.dataset.period; load(); }); });
    S.$$('[data-view]', root).forEach(function (b) {
      b.addEventListener('click', function () { st.view = b.dataset.view; try { localStorage.setItem('vf_orders_view', st.view); } catch (e) { /* ignore */ } render(); });
    });
    S.$$('[data-tab]', root).forEach(function (b) { b.addEventListener('click', function () { st.tab = b.dataset.tab; render(); }); });
    S.$$('[data-mode]', root).forEach(function (b) { b.addEventListener('click', function () { setMode(b.dataset.mode); }); });
    S.$$('[data-kpi]', root).forEach(function (b) {
      b.addEventListener('click', function () {
        var k = b.dataset.kpi;
        if (k === 'today') { st.period = 'today'; st.view = 'list'; load(); return; }
        st.tab = k; st.view = 'board'; render();
        var col = S.$('[data-col="' + (k === 'work' ? 'confirmed' : k) + '"]', root);
        if (col) col.scrollIntoView({ behavior: 'smooth', inline: 'center', block: 'nearest' });
      });
    });
    S.$$('[data-new]', root).forEach(function (b) { b.addEventListener('click', function () { editor(null); }); });
    S.$$('.od-card, .od-table tbody tr', root).forEach(function (el) {
      el.addEventListener('click', function () { openOrder(el.dataset.id); });
    });
    // перетаскивание карточек между колонками доски
    S.$$('.od-card[draggable]', root).forEach(function (el) {
      el.addEventListener('dragstart', function (e) { e.dataTransfer.setData('text/plain', el.dataset.id); el.classList.add('dragging'); });
      el.addEventListener('dragend', function () { el.classList.remove('dragging'); });
    });
    S.$$('.od-col', root).forEach(function (col) {
      col.addEventListener('dragover', function (e) { e.preventDefault(); col.classList.add('drop'); });
      col.addEventListener('dragleave', function () { col.classList.remove('drop'); });
      col.addEventListener('drop', function (e) {
        e.preventDefault(); col.classList.remove('drop');
        var id = e.dataTransfer.getData('text/plain'), o = find(id);
        if (o && o.status !== col.dataset.col) setStatus(o, col.dataset.col);
      });
    });
  }

  // ── «Кухня» и «Курьер» ───────────────────────────────────────────────────
  function kitchenWord() { return st.food ? 'Кухня' : 'Сборка'; }
  function modeButtons() {
    return '<div class="od-seg mode">' +
      '<button type="button" data-mode="kitchen">' + icon(st.food ? 'chef-hat' : 'package') + kitchenWord() + '</button>' +
      '<button type="button" data-mode="courier">' + icon('truck') + 'Курьер</button></div>';
  }
  function modeBar() {
    var n = st.orders.filter(function (o) { return o.status === 'new' && !waitsPay(o); }).length;
    return '<div class="od-bar od-mode-bar">' +
      '<div class="od-seg mode">' +
      '<button type="button" data-mode="" >' + icon('layout-grid') + 'Все заказы</button>' +
      '<button type="button" data-mode="kitchen" class="' + (st.mode === 'kitchen' ? 'on' : '') + '">' + icon(st.food ? 'chef-hat' : 'package') + kitchenWord() +
        (n ? '<span class="c">' + n + '</span>' : '') + '</button>' +
      '<button type="button" data-mode="courier" class="' + (st.mode === 'courier' ? 'on' : '') + '">' + icon('truck') + 'Курьер</button></div>' +
      '<button type="button" class="btn btn-sm od-sound' + (st.sound ? ' on' : '') + '" id="od-sound" title="Звук новых заказов">' +
        icon(st.sound ? 'bell' : 'bell-off') + '<span>' + (st.sound ? 'Звук включён' : 'Без звука') + '</span></button>' +
      '</div>';
  }
  function minutesSince(iso) { return iso ? Math.max(0, Math.floor((Date.now() - new Date(iso).getTime()) / 60000)) : 0; }
  function ageText(m) { return m < 1 ? 'только что' : m < 60 ? m + ' мин' : Math.floor(m / 60) + ' ч ' + (m % 60) + ' мин'; }
  function itemsList(o) {
    return '<ul class="od-tk-items">' + (o.items || []).map(function (i) {
      var v = [i.size, i.color].filter(Boolean).join(', ');
      return '<li><b>' + esc(i.qty || 1) + '×</b><span>' + esc(i.title) + (v ? ' <i>(' + esc(v) + ')</i>' : '') + '</span></li>';
    }).join('') + '</ul>';
  }
  function howLine(o) {
    return o.delivery_type === 'pickup' ? icon('store') + 'Самовывоз' + (o.delivery_when ? ' · ' + esc(o.delivery_when) : '')
      : icon('truck') + 'Доставка' + (o.delivery_when ? ' · ' + esc(o.delivery_when) : '');
  }
  function goButton(o) {
    var n = o.next_status;
    if (!n) return '';
    // курьер не отмечает кухню: у «Скоро будут готовы» кнопки нет
    if (st.mode === 'courier' && (o.status === 'new' || o.status === 'confirmed')) return '';
    var lbl = st.mode === 'courier'
      ? (n === 'delivering' ? 'Забрал — еду' : n === 'done' ? 'Доставлен' : nextLabel(o))
      : (n === 'delivering' ? 'Отдал курьеру' : nextLabel(o));
    return '<button type="button" class="btn btn-primary od-tk-go" data-go="' + esc(n) + '" data-id="' + esc(o.id) + '">' +
      icon(n === 'delivering' ? 'truck' : n === 'done' ? 'package-check' : 'check') + '<span>' + esc(lbl) + '</span></button>';
  }
  function ticket(o) {
    var since = o.status === 'new' ? o.created_at : (o.confirmed_at || o.created_at);
    var m = minutesSince(since);
    var late = o.status === 'new' ? (m >= 10 ? ' late2' : m >= 5 ? ' late1' : '') : o.status === 'confirmed' ? (m >= 35 ? ' late2' : m >= 20 ? ' late1' : '') : '';
    return '<div class="od-tk' + late + '" data-id="' + esc(o.id) + '">' +
      '<div class="od-tk-h"><span class="num">' + esc(o.label) + '</span><span class="age">' + icon('clock') + ageText(m) + '</span></div>' +
      '<div class="od-tk-how">' + howLine(o) + '</div>' + itemsList(o) +
      (o.note ? '<div class="od-tk-note">' + icon('message-square') + esc(o.note) + '</div>' : '') +
      (waitsPay(o) ? ((o.payment_check && o.payment_check.status === 'failed')
          ? '<div class="od-tk-wait bad">' + icon('triangle-alert') + 'Чек не прошёл проверку — администратор проверит сам</div>'
          : '<div class="od-tk-wait">' + icon('hourglass') + 'Ждём оплату по QR — агент проверит чек, и заказ станет новым</div>')
        : (payTag(o) ? '<div class="od-tk-pay-tag">' + payTag(o) + '</div>' : '') + goButton(o)) + '</div>';
  }
  function courierCard(o) {
    var addr = o.address || '';
    var map = addr ? 'https://2gis.kg/bishkek/search/' + encodeURIComponent(addr) : '';
    var phone = o.client_phone || '';
    var pay = o.paid ? payTag(o)
      : '<span class="od-tk-pay">К оплате: <b>' + money(o.total) + '</b>' + (o.payment_title ? ' · ' + esc(o.payment_title.charAt(0).toLowerCase() + o.payment_title.slice(1)) : '') + '</span>';
    if (o.status === 'new' || o.status === 'confirmed') {
      return '<div class="od-tk od-tk-courier soon" data-id="' + esc(o.id) + '">' +
        '<div class="od-tk-h"><span class="num">' + esc(o.label) + '</span><span class="age">' + icon('clock') + esc(o.delivery_when || ageText(minutesSince(o.created_at))) + '</span></div>' +
        (addr ? '<div class="od-tk-addr">' + icon('map-pin') + esc(addr) + '</div>' : '') +
        '<div class="od-tk-what">' + esc(o.items_text) + ' · ' + esc(o.status_title.toLowerCase()) + '</div></div>';
    }
    return '<div class="od-tk od-tk-courier" data-id="' + esc(o.id) + '">' +
      '<div class="od-tk-h"><span class="num">' + esc(o.label) + '</span><span class="age">' + icon('clock') + esc(o.delivery_when || ageText(minutesSince(o.created_at))) + '</span></div>' +
      '<div class="od-tk-who"><b>' + esc(o.client_name || 'Клиент') + '</b>' + (phone ? ' · ' + esc(S.fmtPhone(phone)) : '') + '</div>' +
      (addr ? '<div class="od-tk-addr">' + icon('map-pin') + esc(addr) + '</div>' : '') +
      '<div class="od-tk-sum">' + pay + '</div>' +
      '<div class="od-tk-what">' + esc(o.items_text) + '</div>' +
      (o.note ? '<div class="od-tk-note">' + icon('message-square') + esc(o.note) + '</div>' : '') +
      '<div class="od-tk-acts">' +
        (phone ? '<a class="btn btn-sm" href="tel:' + esc(phone) + '" data-stop>' + icon('phone') + 'Позвонить</a>' : '') +
        (map ? '<a class="btn btn-sm" href="' + esc(map) + '" target="_blank" rel="noopener" data-stop>' + icon('map-pin') + 'Маршрут</a>' : '') +
        (!o.paid && o.status === 'delivering' ? '<button type="button" class="btn btn-sm" data-paid="' + esc(o.id) + '">' + icon('check') + 'Оплачен</button>' : '') +
      '</div>' + goButton(o) + '</div>';
  }
  function kcol(key, head, hint, list, fn) {
    return '<section class="od-kcol od-kcol-' + key + '"><h3><span class="od-dot" style="--c:' + (COLORS[key] || '#94a3b8') + '"></span>' + esc(head) +
      '<span class="n">' + list.length + '</span></h3>' +
      (list.length ? list.map(fn).join('') : '<div class="od-col-empty">' + esc(hint) + '</div>') + '</section>';
  }
  function byTime(a, b) { return String(a.created_at).localeCompare(String(b.created_at)); }
  function kitchen() {
    var pick = function (s) { return st.orders.filter(function (o) { return o.status === s && !waitsPay(o); }).sort(byTime); };
    var wait = st.orders.filter(waitsPay).sort(byTime);
    // «Ждут оплату» — последней колонкой: сначала то, что кухне надо делать сейчас (на телефоне — внизу)
    return '<div class="od-kitchen' + (wait.length ? ' with-wait' : '') + '">' +
      kcol('new', 'Новые — примите', 'Новых заказов нет', pick('new'), ticket) +
      kcol('confirmed', title('confirmed'), st.food ? 'Сейчас ничего не готовится' : 'Пусто', pick('confirmed'), ticket) +
      kcol('packed', title('packed') + ' — ждут выдачи', 'Готовых нет', pick('packed'), ticket) +
      (wait.length ? kcol('wait', 'Ждут оплату по QR', '', wait, ticket) : '') + '</div>';
  }
  function courier() {
    var ready = st.orders.filter(function (o) { return o.status === 'packed' && o.delivery_type !== 'pickup'; }).sort(byTime);
    var road = st.orders.filter(function (o) { return o.status === 'delivering'; }).sort(byTime);
    var soon = st.orders.filter(function (o) { return (o.status === 'confirmed' || o.status === 'new') && o.delivery_type !== 'pickup'; }).sort(byTime);
    return '<div class="od-kitchen od-courier">' +
      kcol('packed', 'Готовы — забрать', 'Готовых к доставке нет', ready, courierCard) +
      kcol('delivering', 'В пути', 'Сейчас никто не в пути', road, courierCard) +
      kcol('confirmed', st.food ? 'Скоро будут готовы' : 'Собираются', 'Пусто', soon, courierCard) + '</div>';
  }
  function setMode(m) {
    st.mode = m || '';
    try { localStorage.setItem('vf_orders_mode', st.mode || 'none'); } catch (e) { /* ignore */ }
    document.body.classList.toggle('od-mode', !!st.mode);
    render();
  }
  function bindMode() {
    S.$$('[data-mode]', root).forEach(function (b) { b.addEventListener('click', function () { setMode(b.dataset.mode); }); });
    var snd = S.$('#od-sound', root);
    if (snd) snd.addEventListener('click', function () {
      st.sound = !st.sound;
      try { localStorage.setItem('vf_orders_sound', st.sound ? '1' : '0'); } catch (e) { /* ignore */ }
      if (st.sound) beep();
      render();
    });
    S.$$('[data-stop]', root).forEach(function (a) { a.addEventListener('click', function (e) { e.stopPropagation(); }); });
    S.$$('[data-go]', root).forEach(function (b) {
      b.addEventListener('click', function (e) {
        e.stopPropagation();
        var o = find(b.dataset.id);
        if (!o) return;
        b.disabled = true;
        setStatus(o, b.dataset.go).then(function (no) { if (!no) b.disabled = false; });
      });
    });
    S.$$('[data-paid]', root).forEach(function (b) {
      b.addEventListener('click', function (e) {
        e.stopPropagation();
        b.disabled = true;
        api('/' + b.dataset.paid, { method: 'PATCH', body: { paid: true } }).then(function (r) {
          if (!r.ok) { b.disabled = false; S.toast(S.apiError(r), 'error'); return; }
          var no = r.data.order || r.data;
          st.orders = st.orders.map(function (x) { return x.id === no.id ? no : x; });
          S.toast(no.label + ': оплачен', 'success');
          render();
        });
      });
    });
    S.$$('.od-tk', root).forEach(function (el) { el.addEventListener('click', function () { openOrder(el.dataset.id); }); });
  }

  // ── новые заказы: звук и уведомление ─────────────────────────────────────
  function unlockAudio() {
    try {
      actx = actx || new (window.AudioContext || window.webkitAudioContext)();
      if (actx.state === 'suspended') actx.resume();
    } catch (e) { /* ignore */ }
  }
  function beep() {
    if (!st.sound) return;
    try {
      unlockAudio();
      if (!actx) return;
      [0, 0.24, 0.48].forEach(function (t, i) {
        var osc = actx.createOscillator(), g = actx.createGain(), at = actx.currentTime + t;
        osc.type = 'sine'; osc.frequency.value = [784, 988, 1175][i];
        g.gain.setValueAtTime(0.0001, at);
        g.gain.exponentialRampToValueAtTime(0.4, at + 0.02);
        g.gain.exponentialRampToValueAtTime(0.0001, at + 0.22);
        osc.connect(g); g.connect(actx.destination); osc.start(at); osc.stop(at + 0.24);
      });
    } catch (e) { /* ignore */ }
    try { if (navigator.vibrate) navigator.vibrate([180, 80, 180]); } catch (e) { /* ignore */ }
  }
  // Новый заказ (кухне, продавцу) или готовый к доставке (курьеру) — звук и всплывающее сообщение.
  // Первая загрузка только запоминает, что уже есть.
  function noticeFresh() {
    var fresh = [], ready = [];
    var nowNew = {}, nowReady = {};
    st.orders.forEach(function (o) {
      if (o.status === 'new' && !waitsPay(o)) nowNew[o.id] = 1;
      if (o.status === 'packed' && o.delivery_type !== 'pickup') nowReady[o.id] = 1;
    });
    if (st.known) Object.keys(nowNew).forEach(function (id) { if (!st.known[id]) fresh.push(find(id)); });
    if (st.ready) Object.keys(nowReady).forEach(function (id) { if (!st.ready[id]) ready.push(find(id)); });
    st.known = Object.assign(st.known || {}, nowNew);
    st.ready = nowReady;
    var courierMode = st.mode === 'courier';
    var list = courierMode ? ready : fresh;
    if (!list.length) return;
    beep();
    var o = list[0];
    S.toast((courierMode ? 'Готов к доставке ' : 'Новый заказ ') + o.label + ' · ' + (o.items_text || ''), 'success');
    if (document.hidden) document.title = '🔔 ' + (courierMode ? 'Готов ' : 'Новый ') + o.label + ' — Заказы';
  }
  // Пока на «Кухне» висит непринятый заказ — напоминаем звуком раз в 30 с.
  function remind() {
    if (st.mode !== 'kitchen' || document.hidden) return;
    var waiting = st.orders.some(function (o) { return o.status === 'new' && !waitsPay(o) && minutesSince(o.created_at) >= 1; });
    if (waiting) beep();
  }

  // ── уведомления на телефон ───────────────────────────────────────────────
  function b64ToBytes(b64) {
    var pad = '='.repeat((4 - b64.length % 4) % 4), raw = atob((b64 + pad).replace(/-/g, '+').replace(/_/g, '/'));
    var out = new Uint8Array(raw.length);
    for (var i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
    return out;
  }
  function pushSupported() { return 'serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window; }
  function enablePush(btn) {
    if (!pushSupported()) {
      S.toast(/iphone|ipad/i.test(navigator.userAgent) ? 'На iPhone: «Поделиться» → «На экран Домой», откройте Voksy AI с экрана и включите уведомления'
        : 'Этот браузер не умеет уведомления', 'error');
      return;
    }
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
      var b = document.getElementById('od-push');
      if (b) b.remove();
      S.toast('Готово: новые заказы будут приходить на этот телефон', 'success');
    }).catch(function (e) {
      if (btn) btn.disabled = false;
      S.toast((e && e.message) || 'Не получилось включить уведомления', 'error');
    });
  }
  function checkPush(acts) {
    var add = function () {
      if (document.getElementById('od-push')) return;
      var b = document.createElement('button');
      b.className = 'btn btn-sm'; b.type = 'button'; b.id = 'od-push'; b.title = 'Новые заказы — сразу на экран телефона';
      b.innerHTML = icon('bell') + '<span>Уведомления</span>';
      b.addEventListener('click', function () { enablePush(b); });
      acts.insertBefore(b, acts.firstChild);
    };
    if (!pushSupported()) { if (/iphone|ipad/i.test(navigator.userAgent)) add(); return; }
    if (Notification.permission === 'denied') return;
    if (Notification.permission !== 'granted') { add(); return; }
    navigator.serviceWorker.getRegistration('/static/').then(function (reg) {
      return reg ? reg.pushManager.getSubscription() : null;
    }).then(function (sub) {
      if (sub) {
        st.pushOn = true;
        // подписка могла остаться от другого входа на этом телефоне — переписываем на того, кто вошёл
        S.api('/api/push/subscribe', { method: 'POST', body: { subscription: sub.toJSON() } });
      } else add();
    }).catch(function () { /* ignore */ });
  }

  // ── статус ──────────────────────────────────────────────────────────────
  function setStatus(o, status, reason, after) {
    return api('/' + o.id + '/status', { method: 'POST', body: { status: status, reason: reason || null } }).then(function (r) {
      if (!r.ok) { S.toast(S.apiError(r), 'error'); return null; }
      var no = r.data.order;
      if (o.call && !no.call) no.call = o.call;
      if (o.client_profile && !no.client_profile) no.client_profile = o.client_profile;
      st.orders = st.orders.map(function (x) { return x.id === no.id ? no : x; });
      st.counts = r.data.counts || st.counts;
      S.toast(no.label + ': ' + no.status_title.toLowerCase() + (r.data.client_notified ? ' · клиенту отправлено сообщение' : ''), 'success');
      render();
      if (after) after(no);
      return no;
    });
  }

  function cancelDialog(o, after) {
    var d = S.dialog({ title: 'Отменить ' + o.label + '?', size: 'sm',
      body: '<div class="field"><label class="label" for="od-reason">Причина (для себя)</label><input class="input" id="od-reason" placeholder="Например: клиент передумал"></div>' +
        '<div class="hint">Товары вернутся на склад. Клиенту сообщение не уйдёт — напишите ему сами, если нужно.</div>',
      foot: '<button class="btn" type="button" data-c>Не отменять</button><button class="btn btn-danger btn-solid" type="button" data-ok>Отменить заказ</button>' });
    S.$('[data-c]', d.el).addEventListener('click', d.close);
    S.$('[data-ok]', d.el).addEventListener('click', function () {
      var reason = S.$('#od-reason', d.el).value.trim();
      d.close();
      setStatus(o, 'cancelled', reason, after);
    });
  }

  // ── карточка заказа ──────────────────────────────────────────────────────
  var drawer = null;
  function openOrder(id) {
    var o = find(id);
    if (!o) return;
    drawer = S.drawer({ title: '', onClose: function () { drawer = null; } });
    drawOrder(o);
    // Звонок, на котором приняли заказ (запись послушать) — только у карточки одного заказа
    api('/' + o.id).then(function (r) {
      if (!r.ok || !drawer || !r.data || !r.data.order) return;
      var full = r.data.order;
      if (!full.call && !full.client_profile) return;
      st.orders = st.orders.map(function (x) { return x.id === full.id ? Object.assign(x, { call: full.call, client_profile: full.client_profile }) : x; });
      drawOrder(find(full.id) || full);
    });
  }

  // Постоянный клиент (05.12.2026): сколько раз заказывал, что берёт чаще, обычный адрес и пожелания
  function profileBlock(p) {
    if (!p) return '';
    var bits = [];
    if (p.top && p.top.length) bits.push('чаще берёт: ' + p.top.join(', '));
    if (p.pickup) bits.push('обычно самовывоз'); else if (p.address) bits.push('обычно доставка: ' + p.address);
    if (p.payment) bits.push('оплата обычно ' + p.payment.charAt(0).toLowerCase() + p.payment.slice(1));
    if (p.note) bits.push('обычно просит: ' + p.note);
    return '<div class="od-profile">' + icon('star') + '<div><b>Постоянный клиент · ' + esc(p.count) + '-й заказ</b>' +
      (bits.length ? '<span>' + esc(bits.join(' · ')) + '</span>' : '') + '</div></div>';
  }
  function callBlock(o) {
    var c = o.call;
    if (!c) return '';
    var dur = c.duration_sec ? (Math.floor(c.duration_sec / 60) + ':' + ('0' + (c.duration_sec % 60)).slice(-2)) : '';
    var head = (c.channel === 'whatsapp' ? 'Звонок WhatsApp' : 'Звонок') + (c.direction === 'outbound' ? ' (исходящий)' : '') +
      (c.label ? ' · ' + esc(c.label) : '') + (dur ? ' · ' + dur : '');
    return '<div class="od-sec"><h4>Запись звонка</h4><div class="od-call"><div class="od-call-h">' + icon('phone') + '<span>' + head + '</span></div>' +
      (c.record_url ? '<audio controls preload="none" src="' + esc(c.record_url) + '"></audio>' :
        '<div class="hint">Запись появится через минуту после конца звонка.</div>') + '</div></div>';
  }

  // Что показала проверка чека агентом (05.12.2026)
  function payCheckBlock(o) {
    var c = o.payment_check;
    var when = function (iso) { return iso ? new Date(iso).toLocaleString('ru-RU', { timeZone: 'Asia/Bishkek', day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' }) : ''; };
    if (c && c.status === 'ok' && o.paid) {
      return '<div class="od-paycheck ok">' + icon('receipt-text') + '<div><b>Оплачен по чеку</b> — агент проверил получателя, сумму и дату' +
        (c.amount ? ' · в чеке ' + money(c.amount) : '') + (c.checked_at ? ' · ' + esc(when(c.checked_at)) : '') + '</div></div>';
    }
    if (c && c.status === 'failed' && !o.paid) {
      return '<div class="od-paycheck bad">' + icon('triangle-alert') + '<div><b>Чек не прошёл проверку</b>: ' + esc((c.problems || []).join('; ')) +
        '. Посмотрите чек в чате с клиентом; всё верно — нажмите «Отметить оплату».</div></div>';
    }
    if (o.pay_online && !o.paid && o.status !== 'cancelled') {
      return '<div class="od-paycheck wait">' + icon('hourglass') + '<div>Ждём оплату: агент отправил клиенту QR и проверит чек сам' +
        ((st.settings && st.settings.pay_first) ? '. Кухня начнёт готовить после оплаты.' : '.') + '</div></div>';
    }
    return '';
  }

  function drawOrder(o) {
    if (!drawer) return;
    drawer.setTitle('<b>' + esc(o.label) + '</b> <span class="od-st" style="margin-left:8px"><span class="od-dot" style="--c:' + COLORS[o.status] + '"></span>' + esc(o.status_title) + '</span>');
    var by = o.source === 'bot' ? 'оформил бот' : (o.created_by ? 'оформил(а) ' + o.created_by : 'оформлен вручную');
    var ch = { whatsapp: 'WhatsApp', telegram: 'Telegram', instagram: 'Instagram', call: 'звонок' }[o.channel] || '';
    var digits = String(o.client_phone || '').replace(/\D/g, '');
    var wa = digits.length >= 11 ? 'https://wa.me/' + digits : '';
    var notified = (o.client_notified || []).map(function (s) { return title(s).toLowerCase(); });
    var items = (o.items || []).map(function (it) {
      var v = [it.size, it.color].filter(Boolean).join(', ');
      return '<div class="od-item"><div class="t">' + esc(it.title) + (v ? '<small>' + esc(v) + '</small>' : '') + '</div>' +
        '<div class="q">' + esc(it.qty) + ' × ' + money(it.price) + '</div><div class="p">' + money((it.price || 0) * (it.qty || 1)) + '</div></div>';
    }).join('');
    var body = '<div class="od-dr">' +
      '<div class="od-dr-st">' + esc(o.created_label) + ' · ' + esc(by) + (ch ? ' · ' + esc(ch) : '') + '</div>' +
      (o.next_status ? '<button type="button" class="btn btn-primary od-next" id="od-next">' + icon(o.next_status === 'delivering' ? 'truck' : o.next_status === 'done' ? 'package-check' : 'check') + '<span>' + esc(waitsPay(o) ? 'Принять без оплаты' : nextLabel(o)) + '</span></button>' : '') +
      '<div class="od-acts">' +
      (o.status === 'cancelled' ? '<button type="button" class="btn btn-sm" id="od-reopen">' + icon('refresh-cw') + '<span>Вернуть в работу</span></button>' :
        (o.status !== 'done' ? '<button type="button" class="btn btn-sm" id="od-edit">' + icon('pencil') + '<span>Изменить состав</span></button>' : '') +
        '<button type="button" class="btn btn-sm" id="od-pay">' + icon(o.paid ? 'check' : 'banknote') + '<span>' + (o.paid ? 'Оплачен' : 'Отметить оплату') + '</span></button>' +
        (o.status !== 'done' ? '<button type="button" class="btn btn-sm btn-danger" id="od-cancel">' + icon('circle-x') + '<span>Отменить</span></button>' : '')) +
      '</div>' +
      (o.status === 'cancelled' && o.cancel_reason ? '<div class="od-note">Причина отмены: ' + esc(o.cancel_reason) + '</div>' : '') +
      '<div class="od-sec"><h4>Состав</h4><div class="od-items">' + items +
      '<div class="od-sum"><div><span>Товары</span><span>' + money(o.subtotal) + '</span></div>' +
      (o.delivery_type === 'delivery' ? '<div><span>Доставка</span><span>' + (o.delivery_fee ? money(o.delivery_fee) : ((st.settings && st.settings.delivery_note) ? 'отдельно' : 'бесплатно')) + '</span></div>' : '') +
      (o.discount ? '<div><span>Скидка</span><span>−' + money(o.discount) + '</span></div>' : '') +
      '<div class="total"><span>Итого</span><span>' + money(o.total) + '</span></div></div></div></div>' +
      // Пожелания клиента (владелец 05.12.2026: «без соуса или нет — комментарий агента, что хочет клиент и как»):
      // бот пишет их в note заказа, кухня видит сразу под составом; поправить можно здесь же.
      '<div class="od-sec"><h4>Пожелания клиента' + (o.source === 'bot' && o.note ? ' <span class="od-bot">' + icon('bot') + 'записал агент</span>' : '') + '</h4>' +
      '<textarea class="textarea od-wish" id="od-note" rows="2" placeholder="Без соуса, не острое, приборы на 3, домофон…">' + esc(o.note || '') + '</textarea></div>' +
      callBlock(o) +
      '<div class="od-sec"><h4>Клиент</h4>' + profileBlock(o.client_profile) + '<div class="od-kv">' +
      icon('user') + '<div>' + esc(o.client_name || 'Клиент') + '</div><div class="acts">' +
      (o.contact_id && S.staffCan('inbox') ? '<a class="btn btn-sm" href="/static/inbox.html?contact=' + esc(o.contact_id) + '">' + icon('message-circle') + '<span>Чат</span></a>' : '') + '</div>' +
      (o.client_phone ? icon('phone') + '<div><a href="tel:' + esc(o.client_phone) + '">' + esc(S.fmtPhone(o.client_phone)) + '</a></div><div class="acts">' +
        (wa ? '<a class="btn btn-sm" href="' + esc(wa) + '" target="_blank" rel="noopener">WhatsApp</a>' : '') + '</div>' : '') +
      '</div></div>' +
      '<div class="od-sec"><h4>' + (o.delivery_type === 'pickup' ? 'Самовывоз' : 'Доставка') + '</h4>' +
      '<div class="od-chips" style="margin-bottom:10px"><button type="button" class="od-chip' + (o.delivery_type !== 'pickup' ? ' on' : '') + '" data-dt="delivery">' + icon('truck') + 'Доставка</button>' +
      '<button type="button" class="od-chip' + (o.delivery_type === 'pickup' ? ' on' : '') + '" data-dt="pickup">' + icon('store') + 'Самовывоз</button></div>' +
      (o.delivery_type !== 'pickup' ? '<div class="field"><label class="label" for="od-addr">Адрес</label><textarea class="textarea" id="od-addr" rows="2" placeholder="Улица, дом, квартира, ориентир">' + esc(o.address || '') + '</textarea></div>' : '') +
      '<div class="field"><label class="label" for="od-when">Когда</label><input class="input" id="od-when" value="' + esc(o.delivery_when || '') + '" placeholder="Сегодня после 18:00"></div>' +
      '</div>' +
      '<div class="od-sec"><h4>Оплата</h4><div class="od-chips">' + PAY.map(function (p) {
        return '<button type="button" class="od-chip' + (o.payment_method === p[0] ? ' on' : '') + '" data-pm="' + p[0] + '">' + p[1] + '</button>';
      }).join('') + '</div>' + payCheckBlock(o) + '</div>' +
      (notified.length ? '<div class="od-sent">' + icon('circle-check') + 'Клиенту сообщили: ' + esc(notified.join(', ')) + '</div>' : '') +
      '</div>';
    drawer.body.innerHTML = body;
    var b = drawer.body;
    var nx = S.$('#od-next', b);
    if (nx) nx.addEventListener('click', function () { nx.disabled = true; setStatus(o, o.next_status, null, drawOrder).then(function () { nx.disabled = false; }); });
    var cn = S.$('#od-cancel', b);
    if (cn) cn.addEventListener('click', function () { cancelDialog(o, drawOrder); });
    var ro = S.$('#od-reopen', b);
    if (ro) ro.addEventListener('click', function () { setStatus(o, 'new', null, drawOrder); });
    var ed = S.$('#od-edit', b);
    if (ed) ed.addEventListener('click', function () { editor(o); });
    var pay = S.$('#od-pay', b);
    if (pay) pay.addEventListener('click', function () { patch(o, { paid: !o.paid }); });
    S.$$('[data-pm]', b).forEach(function (x) { x.addEventListener('click', function () { patch(o, { payment_method: o.payment_method === x.dataset.pm ? null : x.dataset.pm }); }); });
    S.$$('[data-dt]', b).forEach(function (x) { x.addEventListener('click', function () { if (x.dataset.dt !== o.delivery_type) patch(o, { delivery_type: x.dataset.dt }); }); });
    var addr = S.$('#od-addr', b), when = S.$('#od-when', b);
    if (addr) addr.addEventListener('change', function () { patch(o, { address: addr.value.trim() }, true); });
    if (when) when.addEventListener('change', function () { patch(o, { delivery_when: when.value.trim() }, true); });
    var note = S.$('#od-note', b);
    if (note) note.addEventListener('change', function () { patch(o, { note: note.value.trim() }, true); });
  }

  function patch(o, body, quiet) {
    return api('/' + o.id, { method: 'PATCH', body: body }).then(function (r) {
      if (!r.ok) { S.toast(S.apiError(r), 'error'); return; }
      var no = r.data.order;
      if (o.call && !no.call) no.call = o.call;
      if (o.client_profile && !no.client_profile) no.client_profile = o.client_profile;
      st.orders = st.orders.map(function (x) { return x.id === no.id ? no : x; });
      if (quiet) S.toast('Сохранено', 'success');
      drawOrder(no);
      render();
    });
  }

  // ── новый заказ / изменить состав ────────────────────────────────────────
  function editor(o, preset) {
    var isNew = !o;
    preset = preset || {};
    var form = {
      contact_id: o ? o.contact_id : (preset.contact_id || null), client_name: o ? o.client_name || '' : (preset.client_name || ''),
      client_phone: o ? o.client_phone || '' : (preset.client_phone || ''),
      delivery_type: o ? o.delivery_type : 'delivery', address: o ? o.address || '' : '', delivery_when: o ? o.delivery_when || '' : '',
      payment_method: o ? o.payment_method : null, paid: o ? !!o.paid : false, note: o ? o.note || '' : '',
      lines: (o ? o.items : []).map(function (it) { return Object.assign({}, it); })
    };
    var products = {};   // id → product (размеры, цвета, варианты)
    var d = S.dialog({
      title: isNew ? 'Новый заказ' : 'Состав ' + o.label, size: 'lg',
      body: '<div class="od-form">' +
        (isNew ? '<div class="label" style="margin-bottom:6px">Клиент</div><div id="od-client"></div>' : '') +
        '<div class="label" style="margin:10px 0 6px">Что заказали</div>' +
        '<div class="od-pick"><div class="od-search">' + icon('search') + '<input class="input" id="od-psearch" placeholder="Найти в каталоге: название, артикул" autocomplete="off"></div><div class="od-results" id="od-presults" hidden></div></div>' +
        '<div class="od-lines" id="od-lines"></div>' +
        '<button type="button" class="btn btn-ghost btn-sm" id="od-free">' + icon('plus') + '<span>Своя позиция (нет в каталоге)</span></button>' +
        (isNew ? '<div class="label" style="margin:14px 0 6px">Получение</div>' +
          '<div class="od-chips" style="margin-bottom:10px"><button type="button" class="od-chip" data-fdt="delivery">' + icon('truck') + 'Доставка</button>' +
          '<button type="button" class="od-chip" data-fdt="pickup">' + icon('store') + 'Самовывоз</button></div>' +
          '<div class="field" id="od-faddr-wrap"><label class="label" for="od-faddr">Адрес</label><input class="input" id="od-faddr" placeholder="Улица, дом, квартира"></div>' +
          '<div class="field"><label class="label" for="od-fwhen">Когда</label><input class="input" id="od-fwhen" placeholder="Сегодня после 18:00">' +
          '<div class="od-chips" style="margin-top:6px">' + ['Как можно скорее', 'Сегодня', 'Завтра'].map(function (w) { return '<button type="button" class="od-chip" data-when="' + w + '">' + w + '</button>'; }).join('') + '</div></div>' +
          '<div class="label" style="margin:6px 0 6px">Оплата</div><div class="od-chips">' + PAY.map(function (p) { return '<button type="button" class="od-chip" data-fpm="' + p[0] + '">' + p[1] + '</button>'; }).join('') +
          '<label class="od-chip" style="cursor:pointer"><input type="checkbox" id="od-fpaid" style="margin:0"> Уже оплачен</label></div>' +
          '<div class="field" style="margin-top:12px"><label class="label" for="od-fnote">Комментарий</label><textarea class="textarea" id="od-fnote" rows="2" placeholder="Пожелания клиента"></textarea></div>' : '') +
        '<div class="od-totalbar"><span id="od-tsub"></span><b id="od-ttotal"></b></div>' +
        '<div id="od-ferr" class="hint" style="color:var(--vf-danger);margin-top:8px" hidden></div></div>',
      foot: '<button class="btn" type="button" data-c>Отмена</button><button class="btn btn-primary" type="button" id="od-save">' + (isNew ? 'Оформить заказ' : 'Сохранить состав') + '</button>'
    });
    d.el.querySelector('.vf-dialog').classList.add('od-dlg');
    var el = d.el;
    S.$('[data-c]', el).addEventListener('click', d.close);

    // клиент: имя + телефон, подсказки из CRM
    function drawClient() {
      var box = S.$('#od-client', el);
      if (!box) return;
      if (form.contact_id) {
        box.innerHTML = '<div class="od-client-hit"><span class="st-avatar">' + esc(S.initial(form.client_name)) + '</span><div class="t"><b>' + esc(form.client_name || 'Клиент') + '</b>' +
          '<span>' + esc(S.fmtPhone(form.client_phone) || 'из CRM') + '</span></div><button type="button" class="btn btn-ghost btn-sm" id="od-cl-x">Другой</button></div>';
        S.$('#od-cl-x', box).addEventListener('click', function () { form.contact_id = null; form.client_name = ''; form.client_phone = ''; drawClient(); });
        return;
      }
      box.innerHTML = '<div class="grid2"><div class="field"><input class="input" id="od-cname" placeholder="Имя клиента" value="' + esc(form.client_name) + '"></div>' +
        '<div class="field"><input class="input" id="od-cphone" type="tel" placeholder="+996 700 123 456" value="' + esc(form.client_phone) + '"></div></div><div class="od-pick"><div class="od-results" id="od-cres" hidden></div></div>';
      var nm = S.$('#od-cname', box), ph = S.$('#od-cphone', box), res = S.$('#od-cres', box);
      var search = S.debounce(function (q) {
        if (!q || q.length < 2) { res.hidden = true; return; }
        S.api('/api/agent/contacts?limit=5&search=' + encodeURIComponent(q)).then(function (r) {
          var list = (r.ok && r.data.contacts) || [];
          if (!list.length) { res.hidden = true; return; }
          res.innerHTML = list.map(function (c) {
            return '<div class="od-res" data-cid="' + esc(c.id) + '"><span class="st-avatar">' + esc(S.initial(c.name || c.phone)) + '</span><div class="t"><b>' + esc(c.name || 'Без имени') + '</b><span>' + esc(S.fmtPhone(c.phone) || '') + '</span></div></div>';
          }).join('');
          res.hidden = false;
          S.$$('[data-cid]', res).forEach(function (x) {
            x.addEventListener('mousedown', function (e) {
              e.preventDefault();
              var c = list.filter(function (y) { return y.id === x.dataset.cid; })[0];
              form.contact_id = c.id; form.client_name = c.name || ''; form.client_phone = /^\+/.test(c.phone || '') ? c.phone : '';
              drawClient();
            });
          });
        });
      }, 250);
      nm.addEventListener('input', function () { form.client_name = nm.value; search(nm.value.trim()); });
      ph.addEventListener('input', function () { form.client_phone = ph.value; search(ph.value.replace(/\D/g, '').length >= 4 ? ph.value.trim() : ''); });
      [nm, ph].forEach(function (x) { x.addEventListener('blur', function () { setTimeout(function () { res.hidden = true; }, 150); }); });
    }
    drawClient();

    // позиции
    function drawLines() {
      var box = S.$('#od-lines', el);
      box.innerHTML = form.lines.length ? form.lines.map(function (l, i) {
        var p = l.entry_id ? products[l.entry_id] : null;
        var sizes = p ? uniq(p.variants.map(function (v) { return v.size; }).concat(p.variants.length ? [] : (p.sizes || []))) : [];
        var colors = p ? uniq(p.variants.map(function (v) { return v.color; })) : [];
        var left = p ? stockLeft(p, l) : null;
        var vars = (sizes.length ? '<select data-ls="' + i + '"><option value="">Размер…</option>' + sizes.map(function (s) { return '<option' + (s === l.size ? ' selected' : '') + '>' + esc(s) + '</option>'; }).join('') + '</select>' : '') +
          (colors.length ? '<select data-lc="' + i + '"><option value="">Цвет…</option>' + colors.map(function (c) { return '<option' + (c === l.color ? ' selected' : '') + '>' + esc(c) + '</option>'; }).join('') + '</select>' : '') +
          (left !== null ? '<span class="hint" style="align-self:center;' + (left < l.qty ? 'color:var(--vf-danger)' : '') + '">' + (left > 0 ? 'в наличии ' + left + ' шт.' : 'нет в наличии') + '</span>' : '');
        return '<div class="od-line"><div class="nm">' + (l.entry_id ? esc(l.title) : '<input class="input" data-lt="' + i + '" placeholder="Название" value="' + esc(l.title || '') + '">') +
          (vars ? '<div class="var">' + vars + '</div>' : '') + '</div>' +
          '<div class="od-qty"><button type="button" data-lm="' + i + '">−</button><input data-lq="' + i + '" inputmode="numeric" value="' + esc(l.qty) + '"><button type="button" data-lp="' + i + '">+</button></div>' +
          '<div class="od-price"><input class="input" data-lpr="' + i + '" inputmode="decimal" value="' + esc(l.price == null ? '' : l.price) + '" placeholder="Цена"></div>' +
          '<button type="button" class="btn btn-ghost btn-icon od-x" data-lx="' + i + '" aria-label="Убрать">' + icon('x') + '</button></div>';
      }).join('') : '<div class="hint" style="padding:6px 2px">Найдите товар в каталоге или добавьте свою позицию.</div>';
      S.$$('[data-lm]', box).forEach(function (b) { b.addEventListener('click', function () { var l = form.lines[+b.dataset.lm]; l.qty = Math.max(1, (+l.qty || 1) - 1); drawLines(); }); });
      S.$$('[data-lp]', box).forEach(function (b) { b.addEventListener('click', function () { var l = form.lines[+b.dataset.lp]; l.qty = Math.min(999, (+l.qty || 1) + 1); drawLines(); }); });
      S.$$('[data-lq]', box).forEach(function (x) { x.addEventListener('change', function () { form.lines[+x.dataset.lq].qty = Math.max(1, Math.min(999, parseInt(x.value, 10) || 1)); drawLines(); }); });
      S.$$('[data-lpr]', box).forEach(function (x) { x.addEventListener('input', function () { var v = parseFloat(String(x.value).replace(',', '.')); form.lines[+x.dataset.lpr].price = isNaN(v) ? null : v; totals(); }); });
      S.$$('[data-lt]', box).forEach(function (x) { x.addEventListener('input', function () { form.lines[+x.dataset.lt].title = x.value; }); });
      S.$$('[data-ls]', box).forEach(function (x) { x.addEventListener('change', function () { form.lines[+x.dataset.ls].size = x.value; drawLines(); }); });
      S.$$('[data-lc]', box).forEach(function (x) { x.addEventListener('change', function () { form.lines[+x.dataset.lc].color = x.value; drawLines(); }); });
      S.$$('[data-lx]', box).forEach(function (b) { b.addEventListener('click', function () { form.lines.splice(+b.dataset.lx, 1); drawLines(); }); });
      totals();
    }
    function uniq(a) { var o = []; a.forEach(function (x) { if (x && o.indexOf(x) < 0) o.push(x); }); return o; }
    function stockLeft(p, l) {
      if (p.variants && p.variants.length) {
        if (!l.size && !l.color) return null;
        var v = p.variants.filter(function (x) { return (!l.size || x.size === l.size) && (!l.color || x.color === l.color); });
        return v.reduce(function (a, x) { return a + (x.qty || 0); }, 0);
      }
      return p.stock_qty == null ? null : p.stock_qty;
    }
    function totals() {
      var sub = form.lines.reduce(function (a, l) { return a + (Number(l.price) || 0) * (Number(l.qty) || 1); }, 0);
      var fee = 0;
      if (form.delivery_type === 'delivery') {
        var zn = zoneFor((S.$('#od-faddr', el) || {}).value);
        fee = zn ? (Number(zn.fee) || 0) : (Number(st.settings.delivery_fee) || 0);
        var free = Number(st.settings.free_delivery_from) || 0;
        if (free && sub >= free) fee = 0;
        if (!isNew) fee = o.delivery_type === 'delivery' ? (o.delivery_fee || 0) : fee;
      }
      var minOrder = Number(st.settings.min_order) || 0;
      S.$('#od-tsub', el).textContent = form.lines.length ? 'Товары ' + money(sub) + (fee ? ' + доставка ' + money(fee) : '') +
        (zn ? ' · зона «' + zn.name + '»' + (zn.eta ? ', ' + zn.eta : '') : '') +
        (form.delivery_type === 'delivery' && minOrder && sub < minOrder ? ' · до минимального заказа не хватает ' + money(minOrder - sub) : '')
        : 'Добавьте позиции';
      S.$('#od-ttotal', el).textContent = money(sub + fee);
      var save = S.$('#od-save', el);
      if (isNew) save.textContent = form.lines.length ? 'Оформить заказ · ' + money(sub + fee) : 'Оформить заказ';
    }
    // поиск по каталогу
    var ps = S.$('#od-psearch', el), pr = S.$('#od-presults', el);
    function findProducts(q) {
      api('/products' + (q ? '?q=' + encodeURIComponent(q) : '')).then(function (r) {
        var list = (r.ok && r.data.products) || [];
        list.forEach(function (p) { products[p.id] = p; });
        if (!list.length) { pr.innerHTML = '<div class="od-res"><div class="t"><span>Ничего не нашлось — добавьте свою позицию</span></div></div>'; pr.hidden = false; return; }
        pr.innerHTML = list.map(function (p) {
          var out = !p.in_stock;
          var vars = (p.sizes || []).length ? 'размеры: ' + p.sizes.join(', ') : (p.collection || '');
          return '<div class="od-res" data-pid="' + esc(p.id) + '"><div class="t"><b>' + esc(p.title) + '</b><span>' + esc(vars) + '</span></div>' +
            (out ? '<span class="out">нет в наличии</span>' : '') + '<span class="p">' + (p.price != null ? money(p.price) : '') + '</span></div>';
        }).join('');
        pr.hidden = false;
        S.$$('[data-pid]', pr).forEach(function (x) {
          x.addEventListener('mousedown', function (e) {
            e.preventDefault();
            var p = products[x.dataset.pid];
            var one = p.variants && p.variants.length === 1 ? p.variants[0] : null;
            form.lines.push({ entry_id: p.id, title: p.title, size: one ? one.size : '', color: one ? one.color : '', qty: 1, price: p.price || 0 });
            ps.value = ''; pr.hidden = true;
            drawLines();
          });
        });
      });
    }
    ps.addEventListener('focus', function () { findProducts(ps.value.trim()); });
    ps.addEventListener('input', S.debounce(function () { findProducts(ps.value.trim()); }, 220));
    ps.addEventListener('blur', function () { setTimeout(function () { pr.hidden = true; }, 150); });
    S.$('#od-free', el).addEventListener('click', function () { form.lines.push({ entry_id: null, title: '', qty: 1, price: null }); drawLines(); var t = S.$$('[data-lt]', el); if (t.length) t[t.length - 1].focus(); });
    // для правки: подтянуть варианты позиций из каталога
    if (!isNew) {
      form.lines.forEach(function (l) {
        if (l.entry_id) api('/products?q=' + encodeURIComponent(l.title)).then(function (r) {
          ((r.ok && r.data.products) || []).forEach(function (p) { products[p.id] = p; });
          drawLines();
        });
      });
    }
    // получение и оплата (только новый заказ: в карточке они правятся отдельно)
    function syncChips() {
      S.$$('[data-fdt]', el).forEach(function (b) { b.classList.toggle('on', b.dataset.fdt === form.delivery_type); });
      S.$$('[data-fpm]', el).forEach(function (b) { b.classList.toggle('on', b.dataset.fpm === form.payment_method); });
      var aw = S.$('#od-faddr-wrap', el); if (aw) aw.hidden = form.delivery_type === 'pickup';
      totals();
    }
    S.$$('[data-fdt]', el).forEach(function (b) { b.addEventListener('click', function () { form.delivery_type = b.dataset.fdt; syncChips(); }); });
    S.$$('[data-fpm]', el).forEach(function (b) { b.addEventListener('click', function () { form.payment_method = form.payment_method === b.dataset.fpm ? null : b.dataset.fpm; syncChips(); }); });
    S.$$('[data-when]', el).forEach(function (b) { b.addEventListener('click', function () { S.$('#od-fwhen', el).value = b.dataset.when; }); });
    var faddr = S.$('#od-faddr', el);
    if (faddr) faddr.addEventListener('input', S.debounce(totals, 250));
    if (isNew) syncChips();
    drawLines();

    S.$('#od-save', el).addEventListener('click', function () {
      var err = S.$('#od-ferr', el);
      function fail(t) { err.textContent = t; err.hidden = !t; }
      var lines = form.lines.filter(function (l) { return (l.title || '').trim() || l.entry_id; });
      if (!lines.length) { fail('Добавьте хотя бы одну позицию'); return; }
      var noPrice = lines.filter(function (l) { return !l.entry_id && (l.price == null || l.price === ''); });
      if (noPrice.length) { fail('У своей позиции укажите цену'); return; }
      var items = lines.map(function (l) { return { entry_id: l.entry_id || null, title: l.title, size: l.size || null, color: l.color || null, qty: +l.qty || 1, price: l.price }; });
      var btn = this; btn.disabled = true; fail('');
      var req;
      if (isNew) {
        if (!form.contact_id && !(form.client_name || '').trim() && !(form.client_phone || '').trim()) { btn.disabled = false; fail('Укажите имя или телефон клиента'); return; }
        req = api('', { method: 'POST', body: {
          items: items, contact_id: form.contact_id, client_name: (form.client_name || '').trim() || null, client_phone: (form.client_phone || '').trim() || null,
          delivery_type: form.delivery_type, address: (S.$('#od-faddr', el) || {}).value || null, delivery_when: (S.$('#od-fwhen', el) || {}).value || null,
          payment_method: form.payment_method, paid: !!(S.$('#od-fpaid', el) || {}).checked, note: (S.$('#od-fnote', el) || {}).value || null } });
      } else {
        req = api('/' + o.id, { method: 'PATCH', body: { items: items } });
      }
      req.then(function (r) {
        btn.disabled = false;
        if (!r.ok) { fail(S.apiError(r)); return; }
        d.close();
        var no = r.data.order;
        if (isNew) {
          S.toast(no.label + ' оформлен · ' + money(no.total), 'success');
          load().then(function () { openOrder(no.id); });
        } else {
          st.orders = st.orders.map(function (x) { return x.id === no.id ? no : x; });
          render(); drawOrder(no);
          S.toast('Состав заказа обновлён', 'success');
        }
      });
    });
  }

  // ── настройки (владелец) ──────────────────────────────────────────────────
  function zoneRow(z) {
    z = z || {};
    return '<div class="od-zone">' +
      '<input class="input" data-z="name" placeholder="Зона: Джал" value="' + esc(z.name || '') + '">' +
      '<input class="input" data-z="words" placeholder="Районы и улицы через запятую: Джал, Асанбай, 12 мкр" value="' + esc((z.words || []).join(', ')) + '">' +
      '<input class="input" data-z="fee" inputmode="decimal" placeholder="Цена, сом" value="' + esc(z.fee != null && z.name ? z.fee : '') + '">' +
      '<input class="input" data-z="eta" placeholder="Время: 40–60 мин" value="' + esc(z.eta || '') + '">' +
      '<button type="button" class="btn btn-ghost btn-icon btn-sm" data-zdel aria-label="Убрать зону">' + icon('x') + '</button></div>';
  }
  function settingsDialog() {
    var c = st.settings || {};
    var zones = (c.delivery_zones || []);
    var d = S.dialog({ title: 'Настройки заказов', size: 'lg',
      body: '<label class="st-switch-row" style="display:flex;gap:12px;align-items:flex-start;justify-content:space-between;margin-bottom:14px">' +
        '<span><b>Сообщать клиенту о заказе</b><br><span class="hint">Чек «заказ принят», «уже в пути», «готов — можно забирать», «приятного аппетита» — в мессенджер, где клиент писал</span></span>' +
        '<span class="switch"><input type="checkbox" id="os-notify"' + (c.notify_client !== false ? ' checked' : '') + '><span class="track"></span></span></label>' +
        '<div class="od-set-grid">' +
        '<div class="field"><label class="label" for="os-fee">Доставка, сом</label><input class="input" id="os-fee" inputmode="decimal" value="' + esc(c.delivery_fee || '') + '" placeholder="0 — бесплатно"></div>' +
        '<div class="field"><label class="label" for="os-free">Бесплатно от суммы, сом</label><input class="input" id="os-free" inputmode="decimal" value="' + esc(c.free_delivery_from || '') + '" placeholder="Не нужно — пусто"></div>' +
        '<div class="field"><label class="label" for="os-min">Минимальный заказ на доставку</label><input class="input" id="os-min" inputmode="decimal" value="' + esc(c.min_order || '') + '" placeholder="Нет — пусто"></div></div>' +
        '<div class="field"><label class="label">Зоны доставки — своя цена и время по району</label>' +
        '<div class="od-zones" id="os-zones">' + zones.map(zoneRow).join('') + '</div>' +
        '<button type="button" class="btn btn-sm" id="os-zadd">' + icon('plus') + '<span>Добавить зону</span></button>' +
        '<div class="hint">Агент узнаёт район по адресу клиента и сам называет цену и время доставки. Адрес не попал ни в одну зону — цена «Доставка, сом» выше.</div></div>' +
        '<div class="field"><label class="label" for="os-dnote">Условия доставки (если цену доставки считает не кафе)</label><input class="input" id="os-dnote" value="' + esc(c.delivery_note || '') + '" placeholder="Яндекс Доставка, оплачивается курьеру отдельно"><div class="hint">Агент назовёт это клиенту вместо «доставка бесплатно». Оставьте пустым, если доставка бесплатная или с ценой выше.</div></div>' +
        '<div class="field"><label class="label" for="os-pickup">Адрес самовывоза</label><input class="input" id="os-pickup" value="' + esc(c.pickup_address || '') + '" placeholder="Бишкек, ул. Киевская 95, ТЦ «Ала-Тоо», 2 этаж"></div>' +
        '<div class="od-qrset"><h4>' + icon('qr-code') + 'Оплата по QR — агент отправит QR и сам проверит чек</h4>' +
        '<div class="od-qr-row"><div class="od-qr-box" id="os-qr"><div class="hint">Загружаем…</div></div>' +
        '<div class="od-qr-side">' +
        '<div class="field"><label class="label" for="os-rname">Получатель перевода — как в банке</label><input class="input" id="os-rname" maxlength="120" value="' + esc(c.pay_recipient_name || '') + '" placeholder="Айгерим Т."></div>' +
        '<div class="field"><label class="label" for="os-rphone">Номер, на который приходят переводы</label><input class="input" id="os-rphone" inputmode="tel" maxlength="40" value="' + esc(c.pay_recipient_phone || '') + '" placeholder="+996 700 123 456"></div>' +
        '<div class="hint" id="os-rhint">По имени или номеру агент сверяет чек: получатель, сумма заказа, дата. Сошлось — заказ «оплачен», вам приходит сообщение в Telegram.</div>' +
        '</div></div>' +
        '<label class="st-switch-row" style="display:flex;gap:12px;align-items:flex-start;justify-content:space-between;margin-top:12px">' +
        '<span><b>Кухня готовит после оплаты</b><br><span class="hint">Заказ с оплатой по QR, пока чек не проверен, стоит на «Кухне» в «Ждут оплату» без кнопки «Принять»</span></span>' +
        '<span class="switch"><input type="checkbox" id="os-payfirst"' + (c.pay_first ? ' checked' : '') + '><span class="track"></span></span></label></div>' +
        '<div class="field"><label class="label" for="os-pay">Как оплатить (уйдёт клиенту в сообщении «заказ принят»)</label><textarea class="textarea" id="os-pay" rows="2" placeholder="Перевод на Mbank +996 700 …, получатель Айгерим Т.">' + esc(c.payment_note || '') + '</textarea></div>',
      foot: '<button class="btn" type="button" data-c>Отмена</button><button class="btn btn-primary" type="button" data-ok>Сохранить</button>' });
    var box = S.$('#os-zones', d.el);
    function bindDel() { S.$$('[data-zdel]', box).forEach(function (b) { b.onclick = function () { b.parentNode.remove(); }; }); }
    bindDel();
    S.$('#os-zadd', d.el).addEventListener('click', function () {
      box.insertAdjacentHTML('beforeend', zoneRow(null)); bindDel();
      var last = box.lastElementChild; if (last) last.querySelector('input').focus();
    });
    S.$('[data-c]', d.el).addEventListener('click', d.close);
    var qrBox = S.$('#os-qr', d.el);
    function drawQr(r) {
      var q = r && r.qr;
      var mine = q && q.where === 'orders';
      qrBox.innerHTML = (q ? (q.url && q.kind === 'image' ? '<img src="' + esc(q.url) + '" alt="QR для оплаты">' : '<div class="od-qr-file">' + icon('qr-code') + esc(q.title || 'QR') + '</div>') +
          (mine ? '' : '<div class="hint">Взят из «' + esc(q.title || 'файлов бота') + '». Загрузите QR для заказов, если счёт другой.</div>')
        : '<div class="od-qr-empty">' + icon('qr-code') + '<span>QR ещё не загружен</span></div>') +
        '<div class="od-qr-acts"><button type="button" class="btn btn-sm" id="os-qrup">' + icon('upload') + '<span>' + (mine ? 'Заменить' : 'Загрузить QR-код') + '</span></button>' +
        (mine ? '<button type="button" class="btn btn-sm btn-ghost" id="os-qrdel">' + icon('trash-2') + '<span>Убрать</span></button>' : '') + '</div>';
      var rf = r && r.recipient_from_booking;
      var rn = S.$('#os-rname', d.el), rp = S.$('#os-rphone', d.el);
      if (rf && !rn.value && !rp.value) {
        rn.placeholder = rf.name || rn.placeholder; rp.placeholder = rf.phone || rp.placeholder;
        S.$('#os-rhint', d.el).textContent = 'Сейчас берётся получатель из «Настроек записи»' + (rf.name ? ': ' + rf.name : '') + '. Заполните, если для заказов счёт другой.';
      }
      var up = S.$('#os-qrup', qrBox);
      if (up) up.addEventListener('click', function () {
        var inp = document.createElement('input');
        inp.type = 'file'; inp.accept = 'image/*,application/pdf';
        inp.onchange = function () {
          var f = inp.files && inp.files[0];
          if (!f) return;
          up.disabled = true;
          S.upload('/api/orders/settings/qr', f).then(function (res) {
            up.disabled = false;
            if (!res.ok) { S.toast(S.apiError(res), 'error'); return; }
            st.settings = Object.assign({}, st.settings, res.data); drawQr(res.data);
            S.toast('QR загружен — агент будет отправлять его клиентам', 'success');
          });
        };
        inp.click();
      });
      var del = S.$('#os-qrdel', qrBox);
      if (del) del.addEventListener('click', function () {
        del.disabled = true;
        api('/settings/qr', { method: 'DELETE' }).then(function (res) {
          if (!res.ok) { del.disabled = false; S.toast(S.apiError(res), 'error'); return; }
          st.settings = Object.assign({}, st.settings, res.data); drawQr(res.data);
        });
      });
    }
    api('/settings').then(function (r) { if (r.ok) drawQr(r.data); else qrBox.innerHTML = '<div class="hint">' + esc(S.apiError(r)) + '</div>'; });
    S.$('[data-ok]', d.el).addEventListener('click', function () {
      var num = function (id) { var v = parseFloat(String(S.$(id, d.el).value).replace(',', '.')); return isNaN(v) ? 0 : v; };
      var zs = S.$$('.od-zone', box).map(function (row) {
        var g = function (k) { return (row.querySelector('[data-z="' + k + '"]') || {}).value || ''; };
        var fee = parseFloat(g('fee').replace(',', '.'));
        return { name: g('name').trim(), words: g('words'), fee: isNaN(fee) ? 0 : fee, eta: g('eta').trim() };
      }).filter(function (z) { return z.name || z.words.trim(); });
      api('/settings', { method: 'PUT', body: { notify_client: S.$('#os-notify', d.el).checked, delivery_fee: num('#os-fee'), free_delivery_from: num('#os-free'),
        min_order: num('#os-min'), delivery_zones: zs,
        pickup_address: S.$('#os-pickup', d.el).value, payment_note: S.$('#os-pay', d.el).value,
        delivery_note: S.$('#os-dnote', d.el).value, pay_recipient_name: S.$('#os-rname', d.el).value,
        pay_recipient_phone: S.$('#os-rphone', d.el).value, pay_first: S.$('#os-payfirst', d.el).checked } }).then(function (r) {
        if (!r.ok) { S.toast(S.apiError(r), 'error'); return; }
        st.settings = r.data; d.close(); S.toast('Настройки заказов сохранены', 'success');
      });
    });
  }

  // ── запуск ──────────────────────────────────────────────────────────────
  function init() {
    S = window.StartApp; esc = S.esc; icon = S.icon;
    root = document.getElementById('od');
    S.initMobileMenu();
    try { var v = localStorage.getItem('vf_orders_view'); if (v === 'list' || v === 'board') st.view = v; } catch (e) { /* ignore */ }
    try {
      var m = localStorage.getItem('vf_orders_mode'), staff = S.staff();
      var role = staff ? String(staff.role_title || '') : '';
      if (m === 'kitchen' || m === 'courier') st.mode = m;
      else if (m !== 'none' && role) st.mode = KITCHEN_ROLE.test(role) ? 'kitchen' : COURIER_ROLE.test(role) ? 'courier' : '';
      var qm = new URLSearchParams(location.search).get('mode');
      if (qm === 'kitchen' || qm === 'courier') st.mode = qm;
      st.sound = localStorage.getItem('vf_orders_sound') !== '0';
    } catch (e) { /* ignore */ }
    document.body.classList.toggle('od-mode', !!st.mode);
    document.addEventListener('pointerdown', unlockAudio, { once: true });
    document.addEventListener('visibilitychange', function () { if (!document.hidden) document.title = 'Заказы | Voksy AI'; });
    var acts = document.getElementById('od-actions');
    acts.innerHTML = (S.staff() ? '' : '<button class="btn btn-sm btn-icon" type="button" id="od-set" title="Настройки заказов" aria-label="Настройки">' + icon('settings') + '</button>') +
      '<button class="btn btn-primary btn-sm" type="button" id="od-new">' + icon('plus') + '<span>Новый заказ</span></button>';
    document.getElementById('od-new').addEventListener('click', function () { editor(null); });
    var set = document.getElementById('od-set');
    if (set) set.addEventListener('click', settingsDialog);
    checkPush(acts);
    var fab = document.createElement('button');
    fab.className = 'od-fab'; fab.type = 'button'; fab.innerHTML = icon('plus') + 'Заказ';
    fab.addEventListener('click', function () { editor(null); });
    document.body.appendChild(fab);
    S.boot({ allowFull: true }).then(function (ok) {
      if (!ok) return;
      load().then(function () {
        var qs = new URLSearchParams(location.search);
        if (qs.get('order')) openOrder(qs.get('order'));
        // «Заказ» из карточки клиента в инбоксе / CRM: новый заказ сразу на этого клиента
        if (qs.get('new')) {
          editor(null, { contact_id: qs.get('contact'), client_name: qs.get('name') || '', client_phone: qs.get('phone') || '' });
          try { history.replaceState(null, '', location.pathname); } catch (e) { /* ignore */ }
        }
      });
      // новые заказы от бота появляются сами
      // новые заказы появляются сами: на «Кухне» и у «Курьера» — каждые 10 с, иначе раз в 20 с
      var tick = 0;
      timer = setInterval(function () {
        tick++;
        if (!st.mode && tick % 2) return;
        var typing = document.activeElement && document.activeElement.id === 'od-q';
        if (!document.hidden && !typing && !document.querySelector('.vf-backdrop') && !document.querySelector('.st-drawer-wrap.open')) load(true);
      }, 10000);
      remindTimer = setInterval(remind, 30000);
    });
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init); else init();
})();
